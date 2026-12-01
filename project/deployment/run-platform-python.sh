#!/bin/sh
# Reproducible direct Python entrypoint for a future manager image refresh.
# The currently installed supervisor reaches the same Python process via the
# project's compatibility server/start.mjs entrypoint.
set -eu
[ "$(id -u)" = 3122 ] || { printf '%s\n' 'Platform must run as lion (UID 3122).' >&2; exit 1; }
cd /workspace/HappyNewMah
export HM_ENV_FILE=/home/lion/.config/happynewmah/postgresql.env
exec /workspace/HappyNewMah/.venv/bin/python -m backend
