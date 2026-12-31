"""python3 -m unittest tests.test_unit   (sin root ni USB)"""
import hashlib
import os
import struct
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import flash_worker as fw
import gui

GIB = 1024**3
BASE = {"efi/boot/bootx64.efi": 1, "sources/install.wim": GIB}


def disk(**kw):
    return {"path": "/dev/sdb", "type": "disk", "tran": "usb", "rm": True,
            "ro": False, "size": 16 * 10**9, "mountpoints": [None], **kw}


class Targets(unittest.TestCase):
    def test_accepts_usb(self):
        self.assertTrue(fw.is_safe_target(disk()))
        self.assertTrue(fw.is_safe_target(disk(rm=False)))
        self.assertTrue(fw.is_safe_target(disk(tran=None, rm="1")))

    def test_rejects(self):
        for bad in (dict(tran="sata", rm=False), dict(tran="nvme", rm="0"),
                    dict(type="rom"), dict(type="part"), dict(size=0),
                    dict(size=None), dict(ro=True)):
            self.assertFalse(fw.is_safe_target(disk(**bad)), bad)

    def test_rejects_system_running_from_usb(self):
        nested = [{"mountpoints": [None], "children": [{"mountpoints": ["/"]}]}]
        self.assertFalse(fw.is_safe_target(disk(children=nested)))
        self.assertFalse(fw.is_safe_target(disk(children=[{"mountpoint": "[SWAP]"}])))

    def test_worker_rechecks_device(self):
        with mock.patch.object(fw, "_lsblk", return_value=[
                disk(), disk(path="/dev/sda", tran="sata", rm=False)]):
            self.assertEqual(fw.get_target("/dev/sdb")["path"], "/dev/sdb")
            for dev in ("/dev/sda", "/dev/sdb1", "/dev/zero"):
                with self.assertRaises(fw.FlashError):
                    fw.get_target(dev)

    def test_partition_path(self):
        self.assertEqual(fw.partition_path("/dev/sdb"), "/dev/sdb1")
        self.assertEqual(fw.partition_path("/dev/mmcblk0"), "/dev/mmcblk0p1")

    def test_iso_on_target(self):
        with mock.patch("os.path.ismount", lambda p: p in ("/", "/media/x")):
            node = disk(children=[{"mountpoints": ["/media/x"]}])
            self.assertTrue(fw.iso_is_on("/media/x/dir/w.iso", node))
            self.assertFalse(fw.iso_is_on("/tmp/w.iso", node))


class Iso(unittest.TestCase):
    def test_fat32_boundary(self):
        self.assertIsNone(fw.analyze_files({**BASE, "sources/install.wim": 4 * GIB - 1}))
        self.assertEqual(fw.analyze_files({**BASE, "sources/install.wim": 4 * GIB}),
                         "sources/install.wim")

    def test_case_insensitive(self):
        self.assertEqual(fw.analyze_files({"EFI/BOOT/BOOTX64.EFI": 1,
                                           "Sources/Install.wim": 5 * GIB}),
                         "Sources/Install.wim")

    def test_invalid(self):
        for files in ({"sources/install.wim": 1}, {"efi/boot/bootx64.efi": 1},
                      {"efi/boot/bootx64.efi": 1, "sources/install.esd": 5 * GIB},
                      {**BASE, "otro.bin": 5 * GIB}):
            with self.assertRaises(fw.FlashError):
                fw.analyze_files(files)


class Truncated(unittest.TestCase):
    def make(self, sectors):
        data = bytearray(sectors * 2048)
        struct.pack_into("<H", data, 256 * 2048, 2)
        struct.pack_into("<II", data, 256 * 2048 + 16, 3 * 2048, 32)
        struct.pack_into("<H", data, 33 * 2048, 5)
        struct.pack_into("<II", data, 33 * 2048 + 188, 257, 743)  # acaba en 1000
        struct.pack_into("<H", data, 34 * 2048, 8)
        fh = tempfile.NamedTemporaryFile()
        self.addCleanup(fh.close)
        fh.write(data)
        fh.flush()
        return fh.name

    def test_missing_bytes(self):
        self.assertEqual(fw.missing_bytes(self.make(1000)), 0)
        self.assertEqual(fw.missing_bytes(self.make(1001)), 0)
        self.assertEqual(fw.missing_bytes(self.make(600)), 400 * 2048)
        with tempfile.NamedTemporaryFile() as empty:
            self.assertEqual(fw.missing_bytes(empty.name), 0)

    def test_check_readable(self):
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "a"), "wb") as fh:
                fh.write(b"x" * 5000)
            open(os.path.join(root, "vacio"), "w").close()
            fw.check_readable(root, {"a": 5000, "vacio": 0})
            with self.assertRaises(fw.FlashError):
                fw.check_readable(root, {"a": 9000})


class Verify(unittest.TestCase):
    def test_same_content(self):
        with tempfile.TemporaryDirectory() as root:
            data = bytearray(os.urandom(3 * 1024 * 1024 + 5))
            paths = [os.path.join(root, n) for n in "abcd"]
            for path in paths[:2]:
                with open(path, "wb") as fh:
                    fh.write(data)
            self.assertTrue(fw.same_content(paths[0], paths[1]))
            data[2_500_000] ^= 1
            with open(paths[2], "wb") as fh:
                fh.write(data)
            self.assertFalse(fw.same_content(paths[0], paths[2]))
            with open(paths[2], "wb") as fh:
                fh.write(data[:100])
            self.assertFalse(fw.same_content(paths[0], paths[2]))
            self.assertFalse(fw.same_content(paths[0], paths[3]))


class Hashes(unittest.TestCase):
    def test_official_list(self):
        known = gui.load_official_hashes()
        self.assertEqual(len(known), 114)  # 3 versiones x 38 idiomas
        self.assertEqual(
            known["83231bcd4c509cfa51eb9a79056c6f1ca40df09110267832e780a881b9ee8f9e"],
            "Windows 11 26H2 (26300.9457), Español (México)")

    def test_rejects_bad_line(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt") as fh:
            fh.write("abc Windows\n")
            fh.flush()
            with self.assertRaises(ValueError):
                gui.load_official_hashes(fh.name)

    def test_sha256(self):
        data = os.urandom(3 * 1024 * 1024 + 7)
        with tempfile.NamedTemporaryFile() as fh:
            fh.write(data)
            fh.flush()
            self.assertEqual(gui.sha256_file(fh.name), hashlib.sha256(data).hexdigest())


if __name__ == "__main__":
    unittest.main()
