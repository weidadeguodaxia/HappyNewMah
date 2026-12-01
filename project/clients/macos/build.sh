#!/bin/sh
set -eu
GO="${GO:-$(command -v go || echo /opt/happynewmah-build-tools/go/bin/go)}"
BASE="$(CDPATH= cd -- "$(dirname "$0")" && pwd)"
DIST_DIR="${DIST_DIR:-$BASE/staging}"
mode=${1:-release}
case "$mode" in
    release)
        if [ "$(uname -s)" != Darwin ]; then
            echo 'Release requires Apple codesign on macOS. Use --prepare for a signing handoff or --diagnostic for a local LAN test.' >&2
            exit 2
        fi
        : "${MACOS_SIGN_IDENTITY:?Developer ID Application identity required}" "${MACOS_TEAM_ID:?Apple Team ID required}" ;;
    --diagnostic|--prepare) ;;
    *) echo 'usage: build.sh [--diagnostic|--prepare]' >&2; exit 2 ;;
esac
mkdir -p "$DIST_DIR"
DIST_DIR="$(CDPATH= cd -- "$DIST_DIR" && pwd)"
if [ "$DIST_DIR" = "$BASE/dist" ] || [ -n "$(ls -A "$DIST_DIR")" ]; then
    echo 'Use an empty staging directory outside the live dist.' >&2; exit 2
fi
export DIST_DIR
cd "$BASE/../windows"
started=$(date +%s)
"$GO" test -race -count=1 ./...
"$GO" vet ./...
GOOS=darwin GOARCH=arm64 CGO_ENABLED=0 "$GO" vet ./...
APP="$DIST_DIR/HappyNewMah.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
GOOS=darwin GOARCH=arm64 CGO_ENABLED=0 "$GO" build -trimpath -ldflags='-s -w' -o "$APP/Contents/MacOS/HappyNewMah" ./cmd/happynewmah
python3 - <<'PY'
import os, pathlib, plistlib, re, struct
root = pathlib.Path(os.environ['DIST_DIR'])
app = root / 'HappyNewMah.app'
version = re.search(r'const MacVersion = "([^"]+)"', pathlib.Path('internal/client/types.go').read_text()).group(1)
binary = app / 'Contents/MacOS/HappyNewMah'
data = binary.read_bytes()
magic, cpu = struct.unpack_from('<II', data)
assert magic == 0xfeedfacf and cpu == 0x100000c, 'Expected Mach-O arm64'
# Read the linker's actual minimum OS instead of promising unsupported Macs.
minimum = '13.0'
offset = 32
for _ in range(struct.unpack_from('<I', data, 16)[0]):
    cmd, size = struct.unpack_from('<II', data, offset)
    if cmd == 0x32:  # LC_BUILD_VERSION
        value = struct.unpack_from('<I', data, offset + 12)[0]
        minimum = f'{value >> 16}.{(value >> 8) & 255}'
    elif cmd == 0x24:  # LC_VERSION_MIN_MACOSX
        value = struct.unpack_from('<I', data, offset + 8)[0]
        minimum = f'{value >> 16}.{(value >> 8) & 255}'
    offset += size
with (app / 'Contents/Info.plist').open('wb') as out:
    plistlib.dump({'CFBundleName': 'HappyNewMah', 'CFBundleDisplayName': 'HappyNewMah 电脑连接器',
        'CFBundleIdentifier': 'xyz.hnm.happynewmah.device-client', 'CFBundleExecutable': 'HappyNewMah',
        'CFBundlePackageType': 'APPL', 'CFBundleShortVersionString': version, 'CFBundleVersion': version,
        'LSMinimumSystemVersion': minimum, 'LSArchitecturePriority': ['arm64'], 'NSHighResolutionCapable': True,
        'NSLocalNetworkUsageDescription': '当移动或联通线路指向局域网地址时，连接 HappyNewMah 设备服务以检测线路并让这台 Mac 上线。',
        'NSAppleEventsUsageDescription': '仅在本机允许后，通过系统事件操作这台 Mac 的桌面。'}, out)
(app / 'Contents/PkgInfo').write_bytes(b'APPL????')
(app / 'Contents/Resources/README.txt').write_text(
    f'HappyNewMah {version} — Apple Silicon (M1 及以上)，macOS {minimum} 及以上。\n'
    '将 HappyNewMah.app 拖入“应用程序”后打开，在 Web 的“我的电脑”生成并输入绑定码。\n'
    '允许操作、完全控制、无人值守每次启动默认关闭；同步规则后，仅在关闭两项保护且不处于无人值守时允许网络代理。\n'
    '截屏需要屏幕录制权限，桌面操作需要辅助功能及自动化权限。\n'
    '启动自动检查系统权限；按引导开启后，回到客户端点击“重新检测”。\n'
    '连接局域网设备服务时，请在系统提示中允许本地网络访问。\n'
    '支持客户端和 Web 在线更新，需开启允许自动更新；旧版首次手动安装，保留钥匙串及应用数据。\n', encoding='utf-8')
PY
if [ "$mode" != --prepare ]; then
    python3 "$BASE/package.py" "$DIST_DIR" "$mode"
fi
printf 'macOS checks and %s: %ss\n' "$mode" "$(( $(date +%s) - started ))"
