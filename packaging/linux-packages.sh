#!/bin/sh
# Linux packages of the desktop launcher: .deb (Debian, Ubuntu, Mint), .rpm (Fedora, openSUSE) and AppImage (any
# distribution). They contain the same launcher (dist/taxonero, made by PyInstaller), a menu entry and the icon.
#
#   sh packaging/linux-packages.sh dist/taxonero 0.1.0 out/
#
# Needs dpkg-deb, rpmbuild and file (Ubuntu: apt install rpm file). The architecture is that of the machine (x86_64 or aarch64).
# appimagetool and the AppImage runtime are downloaded at a pinned version, checksums verified.
set -eu
bin=$1; version=$2; out=$3
pkg_version=$(printf %s "$version" | tr - '~')   # pre-release (1.2.3-rc1): refused by rpm with "-", and "~" sorts before 1.2.3
here=$(cd "$(dirname "$0")" && pwd)
arch=$(uname -m)
case "$arch" in
  x86_64)  deb_arch=amd64 ;;
  aarch64) deb_arch=arm64 ;;
  *) echo "unsupported architecture: $arch" >&2; exit 1 ;;
esac
mkdir -p "$out"
out=$(cd "$out" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# Common tree: /usr/bin/taxonero, menu entry, icon.
root=$work/root
install -Dm755 "$bin" "$root/usr/bin/taxonero"
install -Dm644 "$here/icons/taxonero.png" "$root/usr/share/icons/hicolor/512x512/apps/taxonero.png"
install -Dm644 "$here/icons/taxonero.svg" "$root/usr/share/icons/hicolor/scalable/apps/taxonero.svg"
install -Dm644 "$here/taxonero.desktop" "$root/usr/share/applications/taxonero.desktop"

# System libraries used by the application window (Qt WebEngine, installed at first launch) and
# sometimes missing on a light desktop installation: recommended, not required. One missing, and the window does not open.
maintainer="Dan <245003188+adn-dan@users.noreply.github.com>"
summary="Self-hosted AI species identification for your photos"

# .deb
mkdir -p "$work/deb"
cp -a "$root/." "$work/deb/"
mkdir -p "$work/deb/DEBIAN"
cat > "$work/deb/DEBIAN/control" <<EOF
Package: taxonero
Version: $pkg_version
Architecture: $deb_arch
Maintainer: $maintainer
Section: graphics
Priority: optional
Homepage: https://github.com/adn-dan/taxonero
Recommends: libxcb-cursor0, libxkbcommon-x11-0, libnss3, libegl1, libgl1, libasound2t64 | libasound2, libbrotli1, libdbus-1-3, libfontconfig1, libfreetype6, libglib2.0-0t64 | libglib2.0-0, libgssapi-krb5-2, libwayland-cursor0, libxcb-glx0, libxcb-icccm4, libxcb-keysyms1, libxcb-shape0, libxcomposite1, libxdamage1, libxext6, libxfixes3, libxkbfile1, libxrandr2, libxtst6
Description: $summary
 Identifies the species in your photos (birds, mammals, insects, plants, fungi...)
 from Immich, a local folder or a photo application. On first launch, installs
 PyTorch for the GPU of the machine in the user folder.
EOF
dpkg-deb --root-owner-group --build "$work/deb" "$out/taxonero_${version}_${deb_arch}.deb" >/dev/null

# .rpm
mkdir -p "$work/rpm/SPECS"
cat > "$work/rpm/SPECS/taxonero.spec" <<EOF
Name: taxonero
Version: $pkg_version
Release: 1
Summary: $summary
License: AGPL-3.0-only
URL: https://github.com/adn-dan/taxonero
Recommends: xcb-util-cursor, libxkbcommon-x11, nss, mesa-libEGL
$(for lib in libGL.so.1 libasound.so.2 libdbus-1.so.3 libfontconfig.so.1 libfreetype.so.6 libwayland-cursor.so.0 libxcb-icccm.so.4 \
    libxcb-keysyms.so.1 libXcomposite.so.1 libXdamage.so.1 libXext.so.6 libXfixes.so.3 libxkbfile.so.1 libXrandr.so.2 libXtst.so.6; do
    echo "Recommends: $lib()(64bit)"; done)
AutoReqProv: no
%global debug_package %{nil}
%global __strip /bin/true

%description
Identifies the species in your photos (birds, mammals, insects, plants, fungi...)
from Immich, a local folder or a photo application. On first launch, installs
PyTorch for the GPU of the machine in the user folder.

%install
cp -a $root/. %{buildroot}/

%files
/usr/bin/taxonero
/usr/share/applications/taxonero.desktop
/usr/share/icons/hicolor/512x512/apps/taxonero.png
/usr/share/icons/hicolor/scalable/apps/taxonero.svg
EOF
# PyInstaller launcher: do not touch it (strip or build-id would break it).
rpmbuild -bb --quiet --define "_topdir $work/rpm" --define "_build_id_links none" \
  --define "__brp_strip /bin/true" --define "__os_install_post %{nil}" "$work/rpm/SPECS/taxonero.spec"
cp "$work/rpm/RPMS/$arch/taxonero-$pkg_version-1.$arch.rpm" "$out/taxonero-$version-1.$arch.rpm"

# AppImage
tool_sha=$(case "$arch" in x86_64) echo ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0 ;;
                           aarch64) echo f0837e7448a0c1e4e650a93bb3e85802546e60654ef287576f46c71c126a9158 ;; esac)
runtime_sha=$(case "$arch" in x86_64) echo 2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d ;;
                              aarch64) echo 00cbdfcf917cc6c0ff6d3347d59e0ca1f7f45a6df1a428a0d6d8a78664d87444 ;; esac)
curl -fsSL -o "$work/appimagetool" "https://github.com/AppImage/appimagetool/releases/download/1.9.1/appimagetool-$arch.AppImage"
curl -fsSL -o "$work/runtime" "https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-$arch"
echo "$tool_sha  $work/appimagetool" | sha256sum -c - >/dev/null
echo "$runtime_sha  $work/runtime" | sha256sum -c - >/dev/null
chmod +x "$work/appimagetool"
app=$work/Taxonero.AppDir
cp -a "$root/." "$app/"
cp "$here/taxonero.desktop" "$app/"
cp "$here/icons/taxonero.png" "$app/taxonero.png"
ln -s usr/bin/taxonero "$app/AppRun"
# --updateinformation: AppImageUpdate, Gear Lever... find the latest stable release by themselves, and download only what
# changed thanks to the .zsync file, which appimagetool (it contains zsyncmake) writes in the current folder.
# --appimage-extract-and-run: without FUSE (containers, build machines).
cd "$out"
ARCH=$arch "$work/appimagetool" --appimage-extract-and-run --no-appstream --runtime-file "$work/runtime" \
  --updateinformation "gh-releases-zsync|adn-dan|taxonero|latest|Taxonero-*-$arch.AppImage.zsync" \
  "$app" "Taxonero-$version-$arch.AppImage" >/dev/null 2>&1
test -s "Taxonero-$version-$arch.AppImage.zsync"
ls -la "$out"
