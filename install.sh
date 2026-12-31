#!/bin/sh
# Instalador de Win11 USB Creator (Debian/Ubuntu/Mint, Fedora, Arch, openSUSE).
#
#   wget -qO- https://raw.githubusercontent.com/Angel-Rosaldo/win11-usb-creator/main/install.sh | sudo sh
#   sudo ./install.sh             desde una copia local
#   sudo ./install.sh --remove    desinstala
set -eu

REPO=Angel-Rosaldo/win11-usb-creator
BRANCH=main
FILES="gui.py flash_worker.py iso_hashes.txt packaging/win11-usb-creator.desktop
packaging/io.github.win11usbcreator.policy"
LIB=/usr/lib/win11-usb-creator
BIN=/usr/bin/win11-usb-creator
POLICY=/usr/share/polkit-1/actions/io.github.win11usbcreator.policy
DESKTOP=/usr/share/applications/win11-usb-creator.desktop
PATH=$PATH:/usr/local/sbin:/usr/sbin:/sbin
tmp=

say() { printf '==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
has() { command -v "$1" >/dev/null 2>&1; }
has_tk() { [ -x /usr/bin/python3 ] && /usr/bin/python3 -c 'import tkinter' 2>/dev/null; }

missing_tools() {
    for tool in lsblk wipefs blockdev parted mkfs.vfat rsync wimlib-imagex pkexec udevadm; do
        has "$tool" || printf '%s ' "$tool"
    done
    has_tk || printf 'python3-tkinter '
}

apt_has() { [ -n "$(apt-cache madison "$1" 2>/dev/null)" ]; }

install_deps() {
    if [ -z "$(missing_tools)" ] && { has 7z || has 7zz; }; then
        say "Las dependencias ya están instaladas."
        return
    fi
    say "Instalando dependencias..."
    # </dev/null: con «wget | sh», stdin es este mismo script.
    if has apt-get; then
        export DEBIAN_FRONTEND=noninteractive
        apt-get update </dev/null || say "Aviso: algún repositorio no se pudo actualizar."
        polkit=pkexec; apt_has pkexec || polkit=policykit-1
        zip=p7zip-full; apt_has p7zip-full || zip=7zip
        apt-get install -y python3 python3-tk parted dosfstools rsync wimtools \
            util-linux udev "$polkit" "$zip" </dev/null || true
    elif has dnf; then
        dnf install -y python3 python3-tkinter parted dosfstools rsync \
            wimlib-utils util-linux polkit </dev/null || true
        has 7z || has 7zz || dnf install -y 7zip </dev/null ||
            dnf install -y p7zip-plugins </dev/null || true
    elif has pacman; then
        pacman -S --needed --noconfirm python tk parted dosfstools rsync wimlib \
            util-linux polkit </dev/null || true
        has 7z || pacman -S --needed --noconfirm 7zip </dev/null || true
    elif has zypper; then
        zypper --non-interactive install python3 python3-tk parted dosfstools \
            rsync wimtools util-linux polkit </dev/null || true
        has 7z || has 7zz || zypper --non-interactive install 7zip </dev/null || true
    fi
    # Se juzga por el resultado, no por el gestor de paquetes.
    left=$(missing_tools)
    [ -z "$left" ] || die "Faltan herramientas: $left
Instálalas con el gestor de paquetes de tu distribución y repite el comando."
    has 7z || has 7zz || say "Aviso: sin 7-Zip la ISO se analizará al grabar, no al elegirla."
}

download() {
    if has wget; then wget -q --tries=3 --timeout=30 -O "$2" "$1"
    elif has curl; then curl -fsSL --retry 3 --connect-timeout 30 "$1" -o "$2"
    else die "Falta wget o curl."
    fi
}

# Los archivos se bajan del mismo servidor que este script y no de github.com,
# que algunas redes bloquean por separado.
fetch_source() {
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    src=$tmp
    mkdir "$src/packaging"
    base=https://raw.githubusercontent.com/$REPO/$BRANCH
    say "Descargando la aplicación de $base"
    for f in $FILES; do
        download "$base/$f" "$src/$f" && [ -s "$src/$f" ] ||
            die "No se pudo descargar $f. Revisa tu conexión y repite el comando."
    done
}

remove() {
    rm -f "$BIN" "$POLICY" "$DESKTOP" "$LIB/gui.py" "$LIB/flash_worker.py" "$LIB/iso_hashes.txt"
    rm -rf "$LIB/__pycache__"
    rmdir "$LIB" 2>/dev/null || true
    say "Desinstalado. Las dependencias se conservan."
}

# Todo va en una función: si la descarga se corta, no se ejecuta nada a medias.
main() {
    [ "$(id -u)" -eq 0 ] || die "Hacen falta permisos de administrador: usa sudo."
    case "${1:-}" in
        --remove) remove; return ;;
        "") ;;
        *) die "Opción desconocida: $1" ;;
    esac
    [ "$(uname -s)" = Linux ] || die "Solo funciona en Linux."
    install_deps
    src=
    if [ -f "$0" ]; then src=$(cd "$(dirname "$0")" && pwd); fi
    [ -n "$src" ] && [ -f "$src/gui.py" ] && [ -f "$src/flash_worker.py" ] || fetch_source
    for f in $FILES; do
        [ -f "$src/$f" ] || die "Falta el archivo $f."
    done
    say "Instalando la aplicación..."
    mkdir -p "$LIB" "$(dirname "$POLICY")" "$(dirname "$DESKTOP")"
    install -o root -g root -m 755 "$src/gui.py" "$src/flash_worker.py" "$LIB/"
    install -o root -g root -m 644 "$src/iso_hashes.txt" "$LIB/"
    install -o root -g root -m 644 "$src/packaging/io.github.win11usbcreator.policy" "$POLICY"
    install -o root -g root -m 644 "$src/packaging/win11-usb-creator.desktop" "$DESKTOP"
    ln -sf "$LIB/gui.py" "$BIN"
    say "Listo. Ábrela desde el menú («Win11 USB Creator») o ejecuta, sin sudo: win11-usb-creator"
}

main "$@"
