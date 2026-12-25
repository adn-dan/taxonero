"""Check that the Linux launcher starts on older distributions: fails if a file it contains asks for a glibc newer
than the maximum (2.35: Ubuntu 22.04; Debian 12 has 2.36).

    python packaging/check_glibc.py dist/taxonero 2.35

Needs PyInstaller (reads the executable) and readelf (binutils)."""

import re
import subprocess
import sys
import tempfile
from pathlib import Path


def needed(path: Path) -> tuple[int, ...]:
    """Newest glibc version asked for by an ELF file, (0,) if none."""
    out = subprocess.run(["readelf", "--version-info", "--wide", str(path)], capture_output=True, text=True, check=True,
                         env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"}).stdout
    # "needs" section only: a library also lists the versions it defines itself.
    needs = out.partition("Version needs section")[2]
    return max((tuple(map(int, v.split("."))) for v in re.findall(r"Name: GLIBC_(\d[\d.]*)", needs)), default=(0,))


def contents(launcher: Path) -> dict[str, bytes]:
    """ELF files of the single-file executable, itself included."""
    from PyInstaller.archive.readers import CArchiveReader
    archive = CArchiveReader(str(launcher))
    files = {launcher.name: launcher.read_bytes()}
    files |= {name: archive.extract(name) for name, entry in archive.toc.items() if entry[4] in "bx"}   # binaries and data
    return {name: data for name, data in files.items() if data and data[:4] == b"\x7fELF"}


def main() -> None:
    launcher, limit = Path(sys.argv[1]), tuple(map(int, sys.argv[2].split(".")))
    found = {}
    with tempfile.TemporaryDirectory() as tmp:
        for name, data in contents(launcher).items():
            path = Path(tmp) / "elf"
            path.write_bytes(data)
            found[name] = needed(path)
    if len(found) < 2:
        raise SystemExit(f"{launcher}: no library found inside, nothing checked")
    text = lambda v: ".".join(map(str, v))
    for name, version in sorted(found.items(), key=lambda x: x[1], reverse=True):
        print(f"{text(version):8} {name}{'   TOO NEW' if version > limit else ''}")
    if max(found.values()) > limit:
        raise SystemExit(f"needs glibc {text(max(found.values()))}, newer than {sys.argv[2]}")
    print(f"{len(found)} files, glibc {text(max(found.values()))} at most")


if __name__ == "__main__":
    main()
