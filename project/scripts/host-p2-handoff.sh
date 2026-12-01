#!/usr/bin/env bash
# Run on the HOST in a root shell. Inspect this file before executing it.
# collect: export program source only; prepare-db: backup, migrate, preflight.
# Neither mode restarts services or creates/deletes user runtime containers.
set -euo pipefail
umask 077

hm_container=happynewmah-manager
hm_database_container=happynewmah-postgresql
hm_project=/workspace/HappyNewMah
hm_mode=${1:-collect}
case "$hm_mode" in collect|prepare-db) ;; *) printf 'Usage: %s collect|prepare-db\n' "$0" >&2; exit 2 ;; esac
if [[ $(id -u) != 0 ]]; then
  printf 'Run this script in a root shell on the Docker host.\n' >&2
  exit 1
fi
command -v docker >/dev/null
[[ $(docker inspect --format '{{.State.Running}}' "$hm_container") == true ]]

if [[ "$hm_mode" == collect ]]; then
  hm_stage=$(mktemp -d /tmp/happynewmah-p2-contract.XXXXXX)
  python3 - "$hm_stage" <<'PY'
from pathlib import Path
import hashlib
import json
import os
import shutil
import sys

stage = Path(sys.argv[1])
installed = Path('/usr/local/lib/happynewmah-runtime/host_controller.py')
if not installed.is_file() or installed.is_symlink():
    raise SystemExit('Installed host_controller.py missing or symlink: check the deployment path first.')
files = [(installed, Path('installed/host_controller.py'))]
for base, label in [
    (installed.parent, 'installed'),
    (Path('/opt/HappyNewMah/docker/runtime'), 'runtime-build'),
    (Path('/opt/HappyNewMah/docker/controller'), 'controller-build'),
]:
    if not base.is_dir():
        continue
    for source in sorted(base.rglob('*')):
        rel = source.relative_to(base)
        if len(rel.parts) > 3 or any(p in ('__pycache__', '.venv', 'node_modules', '.git') for p in rel.parts):
            continue
        if not source.is_file() or source.is_symlink() or source.stat().st_size > 2_000_000:
            continue
        if source.suffix == '.py' or source.name.startswith('Dockerfile'):
            files.append((source, Path(label) / rel))
manifest = []
seen = set()
for source, rel in files:
    if str(rel) in seen:
        continue
    seen.add(str(rel))
    if len(seen) > 100:
        raise SystemExit('Unexpected source tree size; inspect manually instead of collecting more files.')
    target = stage / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    target.chmod(0o644)
    manifest.append({'source': str(source), 'copy': str(rel), 'sha256': hashlib.sha256(target.read_bytes()).hexdigest()})
(stage / 'manifest.json').write_text(json.dumps({'files': manifest, 'note': 'Installed controller plus build sources; runtime build source still requires deployed-image matching.'}, indent=2) + '\n')
(stage / 'manifest.json').chmod(0o644)
for current, dirs, _ in os.walk(stage):
    Path(current).chmod(0o755)
print(f'Collected {len(manifest)} source files. No configuration, env, registry, or user data files were selected.')
PY
  hm_target="/tmp/$(basename "$hm_stage")"
  docker exec --user 3122:3122 "$hm_container" mkdir -- "$hm_target"
  docker cp "$hm_stage/." "$hm_container:$hm_target/"
  printf 'Manager reference directory: %s\nHost source snapshot: %s\n' "$hm_target" "$hm_stage"
  printf 'Send the Manager reference directory to the developer. No runtime operations were performed.\n'
  exit 0
fi

hm_backup_dir=/root/happynewmah-p2-backups
mkdir -p -- "$hm_backup_dir"
chmod 0700 -- "$hm_backup_dir"
hm_backup=$(mktemp "$hm_backup_dir/before-002-$(date -u +%Y%m%dT%H%M%SZ).XXXXXX.dump")
printf 'Backup destination: %s\n' "$hm_backup"
# Use the database image's own tools: the manager currently has PostgreSQL 17
# clients, which cannot dump the PostgreSQL 18 server. Local DB authentication
# must already be configured; failure stops here before any migration.
[[ $(docker inspect --format '{{.State.Running}}' "$hm_database_container") == true ]]
docker exec --user postgres "$hm_database_container" sh -ec '
  exec pg_dump --format=custom --no-owner --no-acl \
    --username="${POSTGRES_USER:-postgres}" --dbname=happynewmah
' > "$hm_backup"
test -s "$hm_backup"
docker exec -i --user postgres "$hm_database_container" pg_restore --list < "$hm_backup" > /dev/null
printf 'Backup archive readable; applying pending project migrations.\n'
docker exec --user 3122:3122 --workdir "$hm_project" "$hm_container" \
  node --env-file=/home/lion/.config/happynewmah/postgresql.env scripts/migrate.mjs
docker exec --user 3122:3122 "$hm_container" managerctl check
printf 'Database migrated and read-only startup preflight passed.\n'
printf 'Services were NOT restarted; runtime management was NOT enabled.\n'
