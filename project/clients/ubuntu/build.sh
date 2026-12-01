#!/bin/sh
set -eu
cd "$(dirname "$0")"
go=${GO:-/opt/happynewmah-build-tools/go/bin/go}
dist=${DIST_DIR:-$PWD/dist}; mkdir -p "$dist"; dist=$(realpath "$dist")
stage=$(mktemp -d); trap 'rm -rf "$stage"' EXIT
root=$stage/pkg
mkdir -p "$root/DEBIAN" "$root/usr/bin" "$root/usr/lib/happynewmah-device" "$root/usr/share/applications"
ext="$root/usr/share/happynewmah/browser-extension"
mkdir -p "$ext" "$root/etc/opt/chrome/native-messaging-hosts" "$root/etc/chromium/native-messaging-hosts"
install -m644 browser-extension/manifest.json browser-extension/worker.js "$ext/"
for dir in etc/opt/chrome etc/chromium; do install -m644 xyz.hnm.tab.json "$root/$dir/native-messaging-hosts/"; done
install -m644 xyz.hnm.tab.json "$root/usr/lib/happynewmah-device/"
install -m755 tab_host.py "$root/usr/lib/happynewmah-device/tab-host"
install -m644 portal.py "$root/usr/lib/happynewmah-device/portal.py"
install -m755 desktop.py "$root/usr/bin/happynewmah-device"
cat >"$root/usr/share/applications/happynewmah-device.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=HappyNewMah Device Connector
Name[zh_CN]=HappyNewMah 电脑连接器
Exec=/usr/bin/happynewmah-device
Icon=computer
Terminal=false
Categories=Network;
DESKTOP
version=$(sed -n 's/^const UbuntuVersion = "\([^"]*\)"/\1/p' ../windows/internal/client/types.go)
for arch in amd64 arm64; do
 (cd ../windows && CGO_ENABLED=0 GOOS=linux GOARCH=$arch "$go" build -tags hnm_ubuntu -trimpath -ldflags='-s -w' -o "$root/usr/lib/happynewmah-device/connector" ./cmd/ubuntu)
 cat >"$root/DEBIAN/control" <<CONTROL
Package: happynewmah-device
Version: $version
Architecture: $arch
Maintainer: HappyNewMah <support@localhost>
Depends: python3, python3-tk, python3-dbus, gir1.2-gstreamer-1.0, gstreamer1.0-pipewire, gstreamer1.0-plugins-base, gstreamer1.0-plugins-good, xdg-desktop-portal, python3-gi, gir1.2-gtk-3.0, gir1.2-ayatanaappindicator3-0.1, libsecret-tools, gnome-keyring, ca-certificates
Description: HappyNewMah desktop device connector for Ubuntu 24.04
CONTROL
 dpkg-deb --root-owner-group -Zxz --build "$root" "$stage/HappyNewMah-Ubuntu-$arch.deb"
done
printf '{"version":"%s"}\n' "$version" > "$stage/manifest.json"
mv "$stage"/*.deb "$stage/manifest.json" "$dist/"
(cd "$dist" && sha256sum *.deb >SHA256SUMS)
