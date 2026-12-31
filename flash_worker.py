#!/usr/bin/python3 -I
"""Backend de Win11 USB Creator. Se ejecuta como root (pkexec) solo para grabar.

Uso: flash_worker.py <ruta_iso> <dispositivo>      p. ej. /dev/sdb

Salida, una línea por evento:
    PROGRESS:<0-100>:<mensaje>    ERROR:<mensaje>    DONE    [log] <texto>
Escribir "CANCEL" en stdin cancela la operación.

La GUI importa de aquí la detección de USB y las reglas de validación, de modo
que ambos procesos aplican exactamente los mismos criterios.
"""
import json
import os
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time

FAT32_MAX_FILE = 4 * 1024**3 - 1  # el máximo real es 4 GiB menos 1 byte
SWM_PART_MB = 3800
LABEL = "WIN11"
SBIN = "/usr/local/sbin:/usr/sbin:/sbin"
ENV = {**os.environ, "LC_ALL": "C",
       "PATH": os.environ.get("PATH", "/usr/bin:/bin") + ":" + SBIN}

# Si un disco tiene montado algo de esto, el sistema en ejecución depende de él
# (incluye los medios de arranque de sesiones live).
SYSTEM_MOUNTS = {
    "/", "/boot", "/boot/efi", "/efi", "/usr", "/var", "/home", "[SWAP]",
    "/cdrom", "/run/live/medium", "/lib/live/mount/medium",
    "/run/initramfs/live", "/run/archiso/bootmnt",
}


class FlashError(Exception):
    """Error con un mensaje apto para mostrarse al usuario."""


class Cancelled(FlashError):
    pass


# --------------------------------------------------------------------------
# Detección de dispositivos (sin root)
# --------------------------------------------------------------------------
def _lsblk(*args):
    # MOUNTPOINTS existe desde util-linux 2.37; antes solo MOUNTPOINT.
    for column in ("MOUNTPOINTS", "MOUNTPOINT"):
        res = subprocess.run(
            ["lsblk", "-J", "-b", "-o",
             "NAME,PATH,TYPE,SIZE,MODEL,TRAN,RM,RO," + column, *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=ENV)
        if res.returncode == 0:
            return json.loads(res.stdout)["blockdevices"]
    raise FlashError("lsblk falló: " + res.stderr.strip())


def _true(value):
    return value in (True, 1, "1")  # lsblk antiguo devuelve cadenas


def walk(node):
    yield node
    for child in node.get("children") or []:
        yield from walk(child)


def mountpoints(node):
    """Puntos de montaje del disco y de todo lo que cuelga de él (LUKS, LVM...)."""
    found = set()
    for n in walk(node):
        found.update(n.get("mountpoints") or [n.get("mountpoint")])
    return {m for m in found if m}


def is_safe_target(node):
    return (node.get("type") == "disk"
            and (node.get("tran") == "usb" or _true(node.get("rm")))
            and not _true(node.get("ro"))
            and int(node.get("size") or 0) > 0  # lectores de tarjetas vacíos
            and not mountpoints(node) & SYSTEM_MOUNTS)


def list_usb_devices():
    return [n for n in _lsblk() if is_safe_target(n)]


def get_target(dev):
    """Vuelve a comprobar el destino como root: no se confía en la GUI."""
    for node in list_usb_devices():
        if node["path"] == dev:
            return node
    raise FlashError(
        f"{dev} no es una unidad USB/removible válida, ya no está conectada "
        "o la está usando el sistema.")


def iso_is_on(iso_path, node):
    path = os.path.dirname(os.path.realpath(iso_path))
    while not os.path.ismount(path):
        path = os.path.dirname(path)
    return path in mountpoints(node)


def partition_path(dev):
    return f"{dev}p1" if dev[-1].isdigit() else f"{dev}1"


# --------------------------------------------------------------------------
# Validación del contenido de la ISO
# --------------------------------------------------------------------------
def analyze_files(files):
    """files: {ruta relativa: bytes}. Devuelve la ruta del WIM a dividir o None."""
    lower = {p.lower(): p for p in files}
    if "efi/boot/bootx64.efi" not in lower:
        raise FlashError("La ISO no contiene efi/boot/bootx64.efi "
                         "(no es arrancable por UEFI x64).")
    wim = lower.get("sources/install.wim")
    if not wim and "sources/install.esd" not in lower:
        raise FlashError("La ISO no contiene sources/install.wim ni "
                         "sources/install.esd (no es un instalador de Windows).")
    too_big = [p for p, size in files.items() if size > FAT32_MAX_FILE]
    for path in too_big:
        if path != wim:
            raise FlashError(f"{path} supera el límite de 4 GiB de FAT32 "
                             "y no se puede dividir.")
    return wim if too_big else None


def missing_bytes(path):
    """Bytes que le faltan a la ISO según el tamaño que declara su propio UDF.

    Devuelve 0 si está completa o si no se puede saber.
    """
    def sector(fh, number):
        fh.seek(number * 2048)
        return fh.read(2048).ljust(2048, b"\0")

    expected = 0
    with open(path, "rb") as fh:
        anchor = sector(fh, 256)
        if struct.unpack_from("<H", anchor)[0] == 2:
            length, start = struct.unpack_from("<II", anchor, 16)
            for number in range(start, start + min(length // 2048, 64)):
                descriptor = sector(fh, number)
                tag = struct.unpack_from("<H", descriptor)[0]
                if tag == 5:  # Partition Descriptor
                    first, blocks = struct.unpack_from("<II", descriptor, 188)
                    expected = max(expected, (first + blocks) * 2048)
                elif tag == 8:  # Terminating Descriptor
                    break
    return max(0, expected - os.path.getsize(path))


def check_readable(root, files):
    """Lee el final de cada archivo: si la ISO está cortada, falla aquí."""
    for path, size in files.items():
        try:
            with open(os.path.join(root, path), "rb") as fh:
                fh.seek(max(0, size - 4096))
                complete = len(fh.read(4096)) == min(size, 4096)
        except OSError:
            complete = False
        if not complete:
            raise FlashError(f"La ISO está incompleta o dañada: no se puede leer "
                             f"{path}. Descárgala de nuevo. No se modificó la memoria.")


def scan_tree(root):
    files = {}
    for base, _dirs, names in os.walk(root):
        for name in names:
            full = os.path.join(base, name)
            files[os.path.relpath(full, root)] = os.path.getsize(full)
    return files


# --------------------------------------------------------------------------
# Comunicación y ejecución de comandos
# --------------------------------------------------------------------------
_cancel = threading.Event()
_child = None


def emit(line):
    try:
        print(line, flush=True)
    except OSError:
        pass  # la GUI se cerró: se termina el trabajo igualmente


def progress(pct, msg):
    emit(f"PROGRESS:{int(pct)}:{msg}")


def check_cancel():
    if _cancel.is_set():
        raise Cancelled("Operación cancelada. Si el formateo ya había empezado, "
                        "la memoria quedó incompleta y hay que volver a crearla.")


def request_cancel(*_):
    _cancel.set()
    child = _child
    if child and child.poll() is None:
        child.terminate()


def _watch_stdin():
    for line in sys.stdin:
        if line.strip() == "CANCEL":
            request_cancel()


def run(cmd, ok=(0,)):
    global _child
    check_cancel()
    emit("[log] $ " + " ".join(cmd))
    _child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True,
                              errors="replace", env=ENV)
    if _cancel.is_set():
        _child.terminate()
    out = _child.communicate()[0]
    code, _child = _child.returncode, None
    check_cancel()
    if code not in ok:
        tail = out.replace("\r", "\n").strip().splitlines()[-5:]
        for line in tail:
            emit("[log] " + line)
        raise FlashError(f"Falló «{cmd[0]}» (código {code}): " + " ".join(tail))
    return out


# --------------------------------------------------------------------------
# Montaje
# --------------------------------------------------------------------------
def mount_iso(iso, target):
    run(["mount", "-o", "loop,ro,nosuid,nodev", iso, target])


def mount_usb(part, target, mode="rw"):
    run(["mount", "-t", "vfat", "-o", mode + ",nosuid,nodev,noexec,flush", part, target])


def unmount_all(dev):
    """Desmonta todo lo que cuelga del dispositivo.

    Sin `umount -l`: un desmontaje diferido oculta que el disco sigue en uso y
    permitiría formatearlo con escrituras pendientes.
    """
    for _ in range(10):
        nodes = _lsblk(dev)
        mounts = set().union(*(mountpoints(n) for n in nodes))
        if not mounts:
            return
        for mnt in sorted(mounts, key=len, reverse=True):
            subprocess.run(["umount", mnt], env=ENV, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
        time.sleep(0.5)
    raise FlashError(f"No se pudo desmontar {', '.join(sorted(mounts))}. Cierra "
                     "los programas que usen la memoria e inténtalo de nuevo.")


def is_mounted(path):
    # os.path.ismount no detecta los montajes bind del mismo sistema de archivos.
    with open("/proc/self/mounts") as fh:
        return any(line.split()[1] == path for line in fh)


def cleanup_mount(path):
    """Desmonta y borra solo el directorio vacío; nunca borra recursivamente."""
    for _ in range(10):
        if not is_mounted(path):
            break
        if subprocess.run(["umount", path], env=ENV, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode:
            time.sleep(0.5)
    try:
        os.rmdir(path)
    except OSError as exc:
        emit(f"[log] Quedó pendiente {path}: {exc}")


# --------------------------------------------------------------------------
# Progreso real: bytes que el kernel ya escribió o leyó en el dispositivo
# --------------------------------------------------------------------------
class DeviceMonitor:
    """Traduce los sectores escritos (o leídos) en el USB a un porcentaje entre lo y hi.

    Medir en el dispositivo evita el «100 %» falso de cuando los datos siguen
    en la caché y sync todavía tarda minutos.
    """

    def __init__(self, dev, total, lo, hi, reading=False):
        self.stat = f"/sys/class/block/{os.path.basename(dev)}/stat"
        self.total, self.lo, self.hi = max(total, 1), lo, hi
        self.field = 2 if reading else 6  # columnas de /sys/.../stat
        self.message = ""
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def _bytes(self):
        with open(self.stat) as fh:
            return int(fh.read().split()[self.field]) * 512

    def _loop(self):
        try:
            start = self._bytes()
            while not self.stop.wait(1):
                done = min(self._bytes() - start, self.total)
                pct = self.lo + (self.hi - self.lo) * done / self.total
                progress(pct, f"{self.message} ({done / 1e9:.1f} de "
                              f"{self.total / 1e9:.1f} GB)")
        except (OSError, ValueError, IndexError):
            pass  # USB desconectado: el comando en curso informará del error

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()


# --------------------------------------------------------------------------
# Proceso principal
# --------------------------------------------------------------------------
def flash(iso, dev):
    progress(1, "Comprobando la unidad de destino...")
    if not os.path.isfile(iso):
        raise FlashError(f"No existe el archivo ISO o root no puede leerlo: {iso}")
    node = get_target(dev)
    if iso_is_on(iso, node):
        raise FlashError("La ISO está guardada en la misma memoria que se va a "
                         "borrar. Cópiala antes a otro disco.")

    part = partition_path(dev)
    iso_mnt = tempfile.mkdtemp(prefix="win11_iso_")
    usb_mnt = tempfile.mkdtemp(prefix="win11_usb_")
    try:
        # Todo lo que puede fallar por culpa de la ISO se comprueba ANTES de borrar.
        progress(3, "Validando el contenido de la ISO...")
        mount_iso(iso, iso_mnt)
        files = scan_tree(iso_mnt)
        split_wim = analyze_files(files)
        check_readable(iso_mnt, files)
        total = sum(files.values())
        needed = int(total * 1.02) + 64 * 1024**2
        if int(node["size"]) < needed:
            raise FlashError(f"La memoria es demasiado pequeña: se necesitan "
                             f"{needed / 1e9:.1f} GB y tiene "
                             f"{int(node['size']) / 1e9:.1f} GB.")

        progress(6, "Desmontando particiones anteriores del USB...")
        unmount_all(dev)
        check_cancel()

        progress(8, "Creando tabla GPT y partición FAT32...")
        run(["wipefs", "--all", "--force", dev])
        # msftdata y no "boot": en GPT, "boot" marca la partición como ESP.
        run(["parted", "--script", dev, "mklabel", "gpt",
             "mkpart", LABEL, "fat32", "1MiB", "100%", "set", "1", "msftdata", "on"])
        run(["udevadm", "settle"])
        for _ in range(20):
            if os.path.exists(part):
                break
            time.sleep(0.25)
        else:
            raise FlashError(f"El sistema no creó la partición {part}.")
        unmount_all(dev)  # por si el escritorio la montó automáticamente
        run(["mkfs.vfat", "-F", "32", "-n", LABEL, part])
        run(["udevadm", "settle"])
        mount_usb(part, usb_mnt)

        with DeviceMonitor(dev, total, 12, 65) as mon:
            mon.message = "Copiando archivos"
            progress(12, "Copiando archivos...")
            cmd = ["rsync", "-r", "--times", "--modify-window=2"]
            if split_wim:
                cmd.append("--exclude=/" + split_wim)
            run(cmd + [iso_mnt + "/", usb_mnt + "/"])

            if split_wim:
                mon.message = "Dividiendo install.wim"
                swm = os.path.join(usb_mnt, os.path.dirname(split_wim), "install.swm")
                run(["wimlib-imagex", "split", os.path.join(iso_mnt, split_wim),
                     swm, str(SWM_PART_MB)])

            mon.message = "Vaciando la caché; no retires la memoria"
            run(["sync", "-f", usb_mnt])

        check_result(files, scan_tree(usb_mnt), split_wim)

        # Se desmonta y se vacía la caché para leer lo que de verdad quedó
        # grabado en la memoria y no la copia que Linux conserva en RAM.
        progress(66, "Preparando la verificación...")
        unmount_all(dev)
        drop_device_cache(dev)
        mount_usb(part, usb_mnt, "ro")
        with DeviceMonitor(dev, total, 66, 99, reading=True) as mon:
            mon.message = "Verificando la memoria"
            verify_copy(iso_mnt, usb_mnt, files, split_wim)
    finally:
        cleanup_mount(usb_mnt)
        cleanup_mount(iso_mnt)
    unmount_all(dev)
    progress(100, "USB listo y verificado. Ya puedes retirarlo.")


def check_result(src, dst, split_wim):
    dst = {p.lower(): size for p, size in dst.items()}
    for path, size in src.items():
        if path != split_wim and dst.get(path.lower()) != size:
            raise FlashError(f"Falta o está incompleto en el USB: {path}")
    if split_wim and "sources/install.swm" not in dst:
        raise FlashError("No se generó sources/install.swm.")


def drop_device_cache(dev):
    run(["blockdev", "--flushbufs", dev])
    with open("/proc/sys/vm/drop_caches", "w") as fh:
        fh.write("3")


def bad_usb(path):
    return FlashError(f"La memoria USB no guardó bien {path}. Puede estar defectuosa "
                      "o tener una capacidad falsa: no la uses y prueba con otra.")


def same_content(src, dst):
    """Compara byte a byte. Un fallo al leer dst cuenta como diferencia."""
    with open(src, "rb") as a:
        try:
            with open(dst, "rb") as b:
                while True:
                    check_cancel()
                    expected = a.read(1024 * 1024)
                    try:
                        actual = b.read(1024 * 1024)
                    except OSError:
                        return False
                    if expected != actual:
                        return False
                    if not expected:
                        return True
        except FileNotFoundError:
            return False


def verify_copy(iso_mnt, usb_mnt, files, split_wim):
    for path in files:
        if path != split_wim and not same_content(os.path.join(iso_mnt, path),
                                                  os.path.join(usb_mnt, path)):
            raise bad_usb(path)
    if split_wim:
        # Las partes no existen en la ISO: se comprueban con los SHA-1 del WIM.
        folder = os.path.join(usb_mnt, os.path.dirname(split_wim))
        try:
            run(["wimlib-imagex", "verify", os.path.join(folder, "install.swm"),
                 "--ref=" + os.path.join(folder, "install*.swm")])
        except Cancelled:
            raise
        except FlashError:
            raise bad_usb("install.swm") from None


def main():
    if len(sys.argv) != 3:
        emit("ERROR:Uso: flash_worker.py <ruta_iso> <dispositivo_usb>")
        return 2
    if os.geteuid() != 0:
        emit("ERROR:Este script necesita root; ábrelo desde la interfaz gráfica.")
        return 2
    os.umask(0o077)
    signal.signal(signal.SIGTERM, request_cancel)
    signal.signal(signal.SIGINT, request_cancel)
    threading.Thread(target=_watch_stdin, daemon=True).start()
    try:
        flash(sys.argv[1], os.path.realpath(sys.argv[2]))
    except (FlashError, OSError) as exc:
        emit("ERROR:" + " ".join(str(exc).split()))
        return 1
    emit("DONE")
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)  # el hilo que lee stdin puede seguir bloqueado
