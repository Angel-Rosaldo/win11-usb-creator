#!/usr/bin/python3
"""Interfaz de Win11 USB Creator. Se ejecuta SIEMPRE como usuario normal."""
import hashlib
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import flash_worker as fw

HERE = os.path.dirname(os.path.realpath(__file__))
WORKER = os.path.join(HERE, "flash_worker.py")
HASHES = os.path.join(HERE, "iso_hashes.txt")

# herramienta: paquete en (apt, dnf, pacman, zypper)
REQUIRED = {
    "lsblk": ("util-linux",) * 4,
    "wipefs": ("util-linux",) * 4,
    "parted": ("parted",) * 4,
    "mkfs.vfat": ("dosfstools",) * 4,
    "rsync": ("rsync",) * 4,
    "wimlib-imagex": ("wimtools", "wimlib-utils", "wimlib", "wimtools"),
    "pkexec": ("pkexec", "polkit", "polkit", "polkit"),
}
INSTALLERS = (("apt", "sudo apt install"), ("dnf", "sudo dnf install"),
              ("pacman", "sudo pacman -S"), ("zypper", "sudo zypper install"))
GREEN, RED, GRAY, AMBER = "#1a7f37", "#c62828", "#666666", "#9a6700"


def which(tool):
    # En Debian, /usr/sbin no está en el PATH de los usuarios normales.
    return shutil.which(tool, path=fw.ENV["PATH"])


def missing_dependencies():
    """Devuelve (herramientas que faltan, comando sugerido)."""
    missing = [t for t in REQUIRED if not which(t)]
    for i, (manager, command) in enumerate(INSTALLERS):
        if which(manager):
            pkgs = sorted({REQUIRED[t][i] for t in missing})
            return missing, f"{command} {' '.join(pkgs)}"
    return missing, ""


def sha256_file(path, on_progress=lambda pct: None, stop=None):
    digest, done, last = hashlib.sha256(), 0, -1
    size = os.path.getsize(path) or 1
    with open(path, "rb") as fh:
        while True:
            block = fh.read(1024 * 1024)
            if not block:
                return digest.hexdigest()
            if stop and stop.is_set():
                return None
            digest.update(block)
            done += len(block)
            pct = done * 100 // size
            if pct != last:
                last = pct
                on_progress(pct)


def load_official_hashes(path=HASHES):
    """{sha256: descripción} de las ISO publicadas por Microsoft."""
    known = {}
    with open(path, encoding="utf-8") as fh:
        for number, line in enumerate(fh, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            digest, _, name = line.partition(" ")
            if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
                raise ValueError(f"iso_hashes.txt, línea {number}: SHA-256 no válido")
            known[digest.lower()] = name.strip() or "Windows 11"
    return known


def inspect_iso(path):
    """Lista la ISO con 7-Zip, sin root ni montaje. None si no se puede leer."""
    tool = which("7z") or which("7zz")
    if not tool:
        return None
    res = subprocess.run([tool, "l", "-slt", "-ba", "--", path], env=fw.ENV,
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True, errors="replace")
    files, name = {}, None
    for line in res.stdout.splitlines():
        key, _, value = line.partition(" = ")
        if key == "Path":
            name = value
        elif key == "Size" and name and value.isdigit():
            files[name] = int(value)
    return files or None


class App(tk.Tk):
    def __init__(self):
        super().__init__(className="Win11-usb-creator")
        self.title("Win11 USB Creator")
        self.minsize(660, 620)
        self.iso_path = tk.StringVar()
        self.usb_choice = tk.StringVar()
        self.usb_map = {}
        self.busy = None            # None | "hash" | "flash"
        self.iso_error = ""         # la ISO no sirve: no se permite grabar
        self.verdict = None         # None: sin comprobar | True | False
        self.official = {}
        self.stop_hash = threading.Event()
        self.proc = None
        self.worker_error = ""
        self.events = queue.Queue()  # los hilos nunca tocan los widgets
        self.build_ui()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(50, self.pump)
        self.after(100, self.check_dependencies)
        try:
            self.official = load_official_hashes()
        except (OSError, ValueError) as exc:
            self.add_log(f"No se pudo cargar la lista de hashes: {exc}")
        self.refresh_usb()

    # ------------------------------------------------------------------ UI
    def build_ui(self):
        style = ttk.Style(self)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("Horizontal.TProgressbar", background="#0a5fb4")
        root = ttk.Frame(self, padding=14)
        root.pack(fill="both", expand=True)

        def section(title):
            frame = ttk.LabelFrame(root, text=title, padding=10)
            frame.pack(fill="x", pady=(0, 10))
            frame.columnconfigure(0, weight=1)
            return frame

        box = section("1. Imagen ISO de Windows 11")
        ttk.Entry(box, textvariable=self.iso_path, state="readonly").grid(sticky="ew")
        self.btn_iso = ttk.Button(box, text="Buscar ISO...", command=self.select_iso)
        self.btn_iso.grid(row=0, column=1, padx=(8, 0))
        self.lbl_iso = ttk.Label(box, text="Ninguna ISO seleccionada.",
                                 foreground=GRAY, wraplength=590)
        self.lbl_iso.grid(row=1, columnspan=2, sticky="w", pady=(6, 0))

        box = section("2. Comprobar que la ISO es original de Microsoft")
        self.lbl_hash = ttk.Label(box, wraplength=470, font="TkHeadingFont")
        self.lbl_hash.grid(sticky="w")
        self.btn_hash = ttk.Button(box, text="Comprobar", command=self.start_hash)
        self.btn_hash.grid(row=0, column=1, padx=(8, 0))
        self.show_verdict(None, "Sin comprobar.")

        box = section("3. Memoria USB de destino (mín. 8 GB, se borrará por completo)")
        self.cmb_usb = ttk.Combobox(box, textvariable=self.usb_choice, state="readonly")
        self.cmb_usb.grid(sticky="ew")
        self.btn_usb = ttk.Button(box, text="Actualizar", command=self.refresh_usb)
        self.btn_usb.grid(row=0, column=1, padx=(8, 0))

        self.bar = ttk.Progressbar(root, maximum=100)
        self.bar.pack(fill="x", pady=(4, 4))
        self.lbl_status = ttk.Label(root, text="Listo para comenzar.", wraplength=620)
        self.lbl_status.pack(anchor="w")

        row = ttk.Frame(root)
        row.pack(fill="x", pady=10)
        self.btn_flash = ttk.Button(row, text="Crear USB de Windows 11",
                                    command=self.start_flash)
        self.btn_flash.pack(side="left", ipadx=10, ipady=4)
        self.btn_cancel = ttk.Button(row, text="Cancelar", command=self.cancel,
                                     state="disabled")
        self.btn_cancel.pack(side="left", padx=8, ipady=4)

        self.log = tk.Text(root, height=7, state="disabled", wrap="word",
                           font="TkFixedFont", relief="solid", borderwidth=1)
        self.log.pack(fill="both", expand=True)

    def set_status(self, text, color=""):
        self.lbl_status.configure(text=text, foreground=color)

    def add_log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def set_busy(self, what):
        self.busy = what
        state = "disabled" if what else "normal"
        for widget in (self.btn_iso, self.btn_hash, self.btn_usb, self.btn_flash):
            widget.configure(state=state)
        self.cmb_usb.configure(state="disabled" if what else "readonly")
        self.btn_cancel.configure(state="normal" if what else "disabled")

    def pump(self):
        while True:
            try:
                func, args = self.events.get_nowait()
            except queue.Empty:
                break
            func(*args)
        self.after(100, self.pump)

    def post(self, func, *args):
        self.events.put((func, args))

    # ---------------------------------------------------------- Dependencias
    def check_dependencies(self):
        missing, command = missing_dependencies()
        if missing:
            self.add_log("Faltan herramientas: " + ", ".join(missing))
            if command:
                self.add_log("Instálalas con:  " + command)
            self.set_status("Faltan dependencias; consulta el registro.", RED)
        return not missing

    # ------------------------------------------------------------------ ISO
    def select_iso(self):
        path = filedialog.askopenfilename(
            title="Selecciona la ISO de Windows 11",
            filetypes=[("Imagen ISO", "*.iso *.ISO"), ("Todos los archivos", "*")])
        if path:
            self.set_iso(path)

    def set_iso(self, path):
        path = os.path.realpath(path)
        self.iso_path.set(path)
        self.iso_error = ""
        self.show_verdict(None, "Sin comprobar.")
        self.lbl_iso.configure(text="Analizando la estructura...", foreground=GRAY)

        def work():
            try:
                missing = fw.missing_bytes(path)
                if missing:
                    raise fw.FlashError(
                        f"ISO INCOMPLETA: faltan {missing / 1e9:.2f} GB. Descárgala de "
                        "nuevo en un disco con espacio que no sea FAT32 (máx. 4 GB "
                        "por archivo).")
                files = inspect_iso(path)
                if files is None:
                    result = ("", AMBER, "No se pudo analizar aquí (instala 7-Zip para "
                              "verlo). Se validará antes de borrar el USB.")
                elif fw.analyze_files(files):
                    result = ("", GREEN, "Estructura correcta (UEFI x64). install.wim supera "
                              "4 GiB y se dividirá automáticamente.")
                else:
                    result = ("", GREEN, "Estructura correcta (UEFI x64).")
            except (fw.FlashError, OSError) as exc:
                result = (str(exc), RED, str(exc))
            self.post(self.iso_analyzed, path, *result)

        threading.Thread(target=work, daemon=True).start()

    def iso_analyzed(self, path, error, color, text):
        if path == self.iso_path.get():  # el usuario pudo elegir otra entretanto
            self.iso_error = error
            self.lbl_iso.configure(text=text, foreground=color)

    # --------------------------------------------------------------- SHA-256
    def show_verdict(self, verdict, text):
        self.verdict = verdict
        self.lbl_hash.configure(
            text=text, foreground={None: GRAY, True: GREEN, False: RED}[verdict])

    def start_hash(self):
        path = self.iso_path.get()
        if not path:
            messagebox.showwarning("Falta la ISO", "Selecciona primero una ISO.")
            return
        if not self.official:
            messagebox.showerror("Falta la lista", "No se pudo leer iso_hashes.txt. "
                                 "Debe estar en la misma carpeta que la aplicación.")
            return
        self.set_busy("hash")
        self.stop_hash.clear()
        self.show_verdict(None, "Comprobando...")
        self.set_status("Comprobando la ISO...")

        def work():
            try:
                value = sha256_file(path, lambda p: self.post(self.set_bar, p),
                                    self.stop_hash)
                self.post(self.hash_done, value, "")
            except OSError as exc:
                self.post(self.hash_done, None, str(exc))

        threading.Thread(target=work, daemon=True).start()

    def set_bar(self, pct):
        self.bar["value"] = pct

    def hash_done(self, value, error):
        self.set_busy(None)
        self.set_bar(0)
        if not value:
            self.show_verdict(None, "Sin comprobar.")
            self.set_status("No se pudo leer la ISO: " + error if error
                            else "Comprobación cancelada.", RED if error else "")
            return
        self.add_log("SHA-256: " + value)
        name = self.official.get(value)
        if name:
            self.show_verdict(True, f"✔ ISO CORRECTA\n{name}")
        else:
            self.show_verdict(False, "✘ ISO NO VÁLIDA\nNo coincide con ninguna ISO "
                              "oficial de la lista.")
        self.set_status("Comprobación terminada.")

    # ------------------------------------------------------------------ USB
    def refresh_usb(self):
        previous = self.usb_choice.get()
        try:
            devices = fw.list_usb_devices()
        except (fw.FlashError, OSError, ValueError) as exc:
            devices = []
            self.add_log(str(exc))
        self.usb_map = {
            f"{d['path']} — {(d.get('model') or 'USB').strip()} "
            f"({int(d['size']) / 1e9:.1f} GB)": d for d in devices}
        names = list(self.usb_map)
        self.cmb_usb["values"] = names
        # Nunca se preselecciona un disco nuevo: elegirlo es decisión del usuario.
        self.usb_choice.set(previous if previous in names else "")
        if not names:
            self.usb_choice.set("No se detectó ninguna memoria USB")

    # -------------------------------------------------------------- Grabación
    def start_flash(self):
        iso, device = self.iso_path.get(), self.usb_map.get(self.usb_choice.get())
        problem = None
        if not self.check_dependencies():
            problem = "Faltan dependencias; consulta el registro."
        elif not iso:
            problem = "Selecciona una ISO de Windows 11."
        elif self.iso_error and not self.verdict:  # un hash oficial manda
            problem = self.iso_error
        elif not device:
            problem = "Selecciona la memoria USB de destino."
        if problem:
            messagebox.showwarning("No se puede continuar", problem)
            return

        size = int(device["size"]) / 1e9
        text = (f"Se borrará TODO el contenido de:\n\n{self.usb_choice.get()}\n\n"
                "Esta acción no se puede deshacer.")
        if size > 260:
            text += ("\n\nATENCIÓN: por su tamaño parece un disco externo, "
                     "no una memoria USB.")
        if self.verdict is False:
            text += ("\n\nATENCIÓN: esta ISO NO coincide con ninguna oficial. Puede "
                     "estar dañada o alterada, o ser una versión que no está en la lista.")
        elif self.verdict is None:
            text += "\n\nNo has comprobado si la ISO es original."
        if not messagebox.askyesno("Confirmar borrado", text + "\n\n¿Continuar?",
                                   icon="warning", default="no"):
            return

        # Instalado, pkexec ejecuta el script directamente y aplica su política.
        # Recién descomprimido puede faltarle el permiso de ejecución.
        worker = [WORKER] if os.access(WORKER, os.X_OK) else \
                 ["/usr/bin/python3", "-I", WORKER]
        self.worker_error = ""
        try:
            self.proc = subprocess.Popen(
                [which("pkexec"), *worker, iso, device["path"]],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1)
        except OSError as exc:
            self.set_status(f"No se pudo iniciar pkexec: {exc}", RED)
            return
        self.set_busy("flash")
        self.set_status("Esperando la contraseña de administrador...")
        threading.Thread(target=self.read_worker, args=(self.proc,), daemon=True).start()

    def read_worker(self, proc):
        for line in proc.stdout:
            self.post(self.worker_line, line.rstrip("\n"))
        self.post(self.flash_done, proc.wait())

    def worker_line(self, line):
        if line.startswith("PROGRESS:"):
            _, pct, msg = line.split(":", 2)
            self.set_bar(int(pct))
            self.set_status(msg)
        elif line.startswith("ERROR:"):
            self.worker_error = line[6:]
            self.add_log(line)
        elif line != "DONE":
            self.add_log(line[6:] if line.startswith("[log] ") else line)

    def flash_done(self, code):
        self.proc = None
        self.set_busy(None)
        self.refresh_usb()
        if code == 0:
            self.set_bar(100)
            self.set_status("USB listo y verificado. Ya puedes retirarlo.", GREEN)
            messagebox.showinfo("Terminado", "La memoria USB de Windows 11 está lista y verificada.")
            return
        self.set_bar(0)
        error = self.worker_error
        if not error and code in (126, 127):
            error = ("No se obtuvo autorización de administrador. No se modificó "
                     "la memoria.")
        error = error or f"El proceso terminó inesperadamente (código {code})."
        self.set_status(error, RED)
        messagebox.showerror("No se creó el USB", error)

    def cancel(self):
        if self.busy == "hash":
            self.stop_hash.set()
        elif self.busy == "flash" and self.proc and messagebox.askyesno(
                "Cancelar", "La memoria quedará incompleta. ¿Cancelar?", default="no"):
            self.send_cancel()

    def send_cancel(self):
        if not self.proc:  # terminó mientras se mostraba el diálogo
            return
        self.set_status("Cancelando...")
        self.btn_cancel.configure(state="disabled")
        try:
            self.proc.stdin.write("CANCEL\n")
            self.proc.stdin.flush()
        except OSError:
            pass

    def on_close(self):
        if self.busy == "flash":
            messagebox.showwarning("Grabación en curso",
                                   "Espera a que termine o pulsa «Cancelar».")
            return
        self.stop_hash.set()
        self.destroy()


def main():
    if os.geteuid() == 0:
        sys.exit("No ejecutes la interfaz como root ni con sudo: pedirá la "
                 "contraseña cuando la necesite.")
    App().mainloop()


if __name__ == "__main__":
    main()
