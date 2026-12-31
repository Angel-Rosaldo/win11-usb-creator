# Win11 USB Creator para Linux

Valida una ISO de Windows 11 (SHA-256 y estructura UEFI) y crea una memoria USB
arrancable GPT/FAT32, dividiendo `install.wim` si supera 4 GiB.

## Instalar

    wget -qO- https://raw.githubusercontent.com/Angel-Rosaldo/win11-usb-creator/main/install.sh | sudo sh

Instala las dependencias y añade la aplicación al menú. Compatible con las
familias Debian/Ubuntu/Mint, Fedora, Arch y openSUSE. El mismo comando actualiza
a la última versión. Después ábrela desde el menú o, sin sudo, con `win11-usb-creator`.

Desinstalar:

    wget -qO- https://raw.githubusercontent.com/Angel-Rosaldo/win11-usb-creator/main/install.sh | sudo sh -s -- --remove

Desde una copia local: `sudo ./install.sh`, o `python3 gui.py` para probar sin instalar.

En otras distribuciones, instala antes: Python 3.8+ con tkinter en
`/usr/bin/python3`, parted, dosfstools, rsync, wimlib, polkit (`pkexec`) y,
opcionalmente, 7-Zip.

## Archivos

- `gui.py`: interfaz Tkinter, siempre como usuario normal.
- `flash_worker.py`: único código que corre como root.
- `iso_hashes.txt`: SHA-256 oficiales de Microsoft (26H2, 25H2 y 24H2, 38 idiomas).
- `packaging/`: política de polkit y lanzador de escritorio.
- `tests/`: `python3 -m unittest tests.test_unit` (sin root ni USB).

## Comprobación de la ISO

«Comprobar» calcula el SHA-256 y lo busca en `iso_hashes.txt`. No usa internet.
Cuando Microsoft publique otra versión, añade sus hashes a ese archivo; mientras
tanto, una ISO nueva aparecerá como no válida aunque sea auténtica. También las
creadas con la Media Creation Tool y las ediciones Enterprise/LTSC.

## Verificación de la memoria

Al terminar de grabar, la aplicación vacía la caché, relee toda la memoria y la
compara con la ISO. Así detecta memorias defectuosas o de capacidad falsa.

## Límites

- Solo UEFI x64; no arranca en modo BIOS heredado ni en ARM64.
- Un `install.esd` de más de 4 GiB no se puede dividir y se rechaza.
- No omite los requisitos de Windows 11 (TPM, Secure Boot, CPU).
