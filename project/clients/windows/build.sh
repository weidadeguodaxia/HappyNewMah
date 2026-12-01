#!/bin/sh
set -eu
# Set GO to a verified Go binary; no changes to the server's global toolchain.
GO="${GO:-/opt/happynewmah-build-tools/go/bin/go}"
cd "$(dirname "$0")"
"$GO" test -race -count=1 ./...
"$GO" vet ./...
DIST_DIR="${DIST_DIR:-dist}"
export DIST_DIR
mkdir -p "$DIST_DIR"
GOOS=windows GOARCH=amd64 CGO_ENABLED=0 "$GO" build -trimpath -ldflags='-s -w -H windowsgui' -o "$DIST_DIR/HappyNewMah-Windows-amd64.exe" ./cmd/happynewmah
GOOS=windows GOARCH=arm64 CGO_ENABLED=0 "$GO" build -trimpath -ldflags='-s -w -H windowsgui' -o "$DIST_DIR/HappyNewMah-Windows-arm64.exe" ./cmd/happynewmah
GOOS=linux GOARCH=amd64 CGO_ENABLED=0 "$GO" build -trimpath -ldflags='-s -w' -o "$DIST_DIR/protocol-check-linux-amd64" ./cmd/protocol-check
python3 - <<'PY'
import hashlib,json,pathlib,struct,datetime,os,re
root=pathlib.Path(os.environ['DIST_DIR'])
version=re.search(r'const Version = "([^"]+)"', pathlib.Path('internal/client/types.go').read_text()).group(1)
artifacts=[]
for name in ('HappyNewMah-Windows-amd64.exe','HappyNewMah-Windows-arm64.exe'):
 p=root/name;data=p.read_bytes();offset=struct.unpack_from('<I',data,0x3c)[0]
 assert data[:2]==b'MZ' and data[offset:offset+4]==b'PE\0\0'
 arch=struct.unpack_from('<H',data,offset+4)[0]
 assert arch==(0x8664 if 'amd64' in name else 0xaa64)
 artifacts.append({'name':name,'size':len(data),'sha256':hashlib.sha256(data).hexdigest(),'signed':False,'format':'PE32+ GUI','version':version})
(root/'manifest.json').write_text(json.dumps({'version':version,'builtAt':datetime.datetime.now(datetime.timezone.utc).isoformat(),'windowsRuntimeVerified':False,'artifacts':artifacts},ensure_ascii=False,indent=2)+'\n')
(root/'SHA256SUMS').write_text(''.join(a['sha256']+'  '+a['name']+'\n' for a in artifacts))
print(json.dumps(artifacts,indent=2))
PY
