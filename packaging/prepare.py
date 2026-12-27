"""Prepare packaging/build for the desktop executable (light launcher, see bootstrap.py):
- wheel/: the taxonero wheel; constraints.txt;
- uv/: uv (Astral), pinned version, for this system and processor;
- exiftool/: ExifTool (fetch_exiftool.py).

    python packaging/prepare.py && pyinstaller packaging/taxonero.spec --noconfirm
"""

import hashlib
import io
import platform
import shutil
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

import check_release

UV_VERSION = "0.14.0"
# .sha256 files of the version, published by Astral: to update with UV_VERSION.
UV_SHA256 = {
    "x86_64-pc-windows-msvc": "4599e5fcab7f4eb1c1524c2ead0a95f825971b5d32015cdc22477193b4b7e27f",
    "aarch64-pc-windows-msvc": "8499027486706f43a068b484e8ff22cc2eafe84d9207da46de848832544ff404",
    "x86_64-apple-darwin": "07fdb9ee2c47f75a690aa112499a47795d16f4d4c6003e1fb039d129a7f75f45",
    "aarch64-apple-darwin": "9f29a3f22aff771cb5695eb5e3f77e359177e6d09ea0278b0aa3928ec6b63fb1",
    "x86_64-unknown-linux-gnu": "5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9",
    "aarch64-unknown-linux-gnu": "8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef",
}
HERE = Path(__file__).parent
ROOT = HERE.parent
BUILD = HERE / "build"


def uv_target() -> str:
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}[platform.machine().lower()]
    return {"win32": f"{arch}-pc-windows-msvc", "darwin": f"{arch}-apple-darwin"}.get(sys.platform, f"{arch}-unknown-linux-gnu")


def fetch_uv() -> None:
    target = uv_target()
    ext = "zip" if sys.platform == "win32" else "tar.gz"
    url = f"https://github.com/astral-sh/uv/releases/download/{UV_VERSION}/uv-{target}.{ext}"
    data = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "taxonero"}), timeout=120).read()
    if hashlib.sha256(data).hexdigest() != UV_SHA256[target]:
        raise SystemExit(f"uv {UV_VERSION} ({target}): unexpected SHA-256 checksum")
    out = BUILD / "uv"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    name = "uv.exe" if sys.platform == "win32" else "uv"
    if ext == "zip":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            (out / name).write_bytes(z.read(next(n for n in z.namelist() if n.endswith("/" + name) or n == name)))
    else:
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            member = next(m for m in t.getmembers() if m.name.endswith("/" + name))
            (out / name).write_bytes(t.extractfile(member).read())
        (out / name).chmod(0o755)
    print(f"uv {UV_VERSION} ({target})")


def main() -> None:
    check_release.check()
    BUILD.mkdir(exist_ok=True)
    shutil.rmtree(BUILD / "wheel", ignore_errors=True)
    subprocess.run([sys.executable, "-m", "pip", "wheel", str(ROOT), "--no-deps", "-w", str(BUILD / "wheel")], check=True)
    shutil.copy(ROOT / "constraints.txt", BUILD / "constraints.txt")
    fetch_uv()
    subprocess.run([sys.executable, str(HERE / "fetch_exiftool.py")], check=True)


if __name__ == "__main__":
    main()
