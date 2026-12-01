#!/bin/sh
set -eu
if [ "$(id -u)" != 3122 ]; then
    printf '%s\n' 'Platform must run as lion (UID 3122).' >&2
    exit 1
fi
case "${1:-}" in ''|--check) ;; *) printf '%s\n' 'Usage: run-platform.sh [--check]' >&2; exit 2 ;; esac
[ "$#" -le 1 ] || exit 2
export HOME=/home/lion USER=lion LOGNAME=lion
unset HERMES_HOME
credentials=/home/lion/.config/happynewmah/postgresql.env
if [ ! -r "$credentials" ]; then
    printf '%s\n' 'PostgreSQL environment file is missing or unreadable.' >&2
    exit 1
fi
# Verify metadata before loading the trusted manager-only credential file.
python3 -c 'import os,stat; p="/home/lion/.config/happynewmah/postgresql.env"; s=os.lstat(p); assert stat.S_ISREG(s.st_mode) and s.st_uid==3122 and stat.S_IMODE(s.st_mode)==0o600, "Database credential file must be lion-owned mode 0600, not a symlink"'
# This existing trusted shell-format credential file is never echoed or passed in argv.
set -a
. "$credentials"
set +a
# Fixed local origin is intentional. External HTTP and inherited demo settings are forbidden.
export HOST=127.0.0.1 PORT=4174 APP_ORIGIN=http://127.0.0.1:4174 COOKIE_SECURE=false
unset HERMES_HOME
cd "${HAPPYNEWMAH_PROJECT:-/workspace/HappyNewMah}"
node --check server/start.mjs >/dev/null 2>&1 || { printf '%s\n' 'Platform entrypoint syntax check failed.' >&2; exit 1; }
node /usr/local/lib/happynewmah/check-platform.mjs
[ "${1:-}" != --check ] || exit 0
exec node server/start.mjs
