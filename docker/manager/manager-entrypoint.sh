#!/bin/sh
set -eu
[ "$(id -u)" = 0 ] || { printf '%s\n' 'Manager entrypoint requires root for sshd and Supervisor.' >&2; exit 1; }
# Fail instead of silently importing an obsolete Compose environment or old runtime.
if [ "${HERMES_HOME+x}" = x ] || [ -e /opt/hermes ] || command -v hermes >/dev/null 2>&1 || command -v hgw >/dev/null 2>&1; then
    printf '%s\n' 'Remove old runtime mounts, binaries, and HERMES_HOME from the manager configuration.' >&2
    exit 1
fi
install -d -m 0755 /run/sshd
install -d -o root -g root -m 0700 /etc/ssh/host_keys
for type in ed25519 rsa; do
    key=/etc/ssh/host_keys/ssh_host_${type}_key
    if [ ! -e "$key" ]; then
        ssh-keygen -q -t "$type" -N '' -f "$key"
    fi
    [ -s "$key" ] || { printf '%s\n' 'An existing SSH host key is empty; refusing replacement.' >&2; exit 1; }
    chown root:root "$key"
    chmod 0600 "$key"
done
# Do not recursively chown or overwrite the persisted home/project.
install -d -o lion -g lion -m 0700 /home/lion/.ssh
if [ ! -e /home/lion/.ssh/authorized_keys ]; then
    install -o lion -g lion -m 0600 /usr/local/share/lion_authorized_keys /home/lion/.ssh/authorized_keys
fi
install -d -o lion -g lion /home/lion/.local/npm /home/lion/.cache/npm
if [ ! -e /home/lion/.npmrc ]; then
    printf 'prefix=/home/lion/.local/npm\ncache=/home/lion/.cache/npm\n' > /home/lion/.npmrc
    chown lion:lion /home/lion/.npmrc
fi
/usr/sbin/sshd -t
HM_PLATFORM_AUTOSTART=false
case "${PLATFORM_AUTOSTART:-auto}" in
    auto|true)
        if /usr/sbin/runuser -u lion -- /usr/local/bin/run-platform.sh --check; then
            HM_PLATFORM_AUTOSTART=true
        else
            printf '%s\n' 'Platform not ready; SSH remains available. Fix prerequisites, then managerctl start.' >&2
        fi
        ;;
    false) ;;
    *) printf '%s\n' 'PLATFORM_AUTOSTART must be auto, true, or false.' >&2; exit 2 ;;
esac
export HM_PLATFORM_AUTOSTART
exec /usr/bin/supervisord -n -c /etc/supervisor/happynewmah-manager.conf
