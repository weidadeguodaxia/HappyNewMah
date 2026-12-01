#!/bin/sh
set -eu
install -d -m 0755 /run/sshd
install -d -m 0700 /etc/ssh/host_keys
for type in ed25519 rsa; do
    key=/etc/ssh/host_keys/ssh_host_${type}_key
    if [ ! -s "$key" ]; then ssh-keygen -q -t "$type" -N '' -f "$key"; fi
done
# Seed only an empty home; never overwrite an administrator's existing keys.
install -d -o lion -g lion -m 0700 /home/lion/.ssh
if [ ! -e /home/lion/.ssh/authorized_keys ]; then
    install -o lion -g lion -m 0600 /usr/local/share/lion_authorized_keys /home/lion/.ssh/authorized_keys
fi
/usr/sbin/sshd -t
# Keep the app home writable but protect root-owned service-manager entries.
install -d -o root -g hermes -m 1770 /home/hermes
/usr/local/bin/hgw init
exec /usr/bin/supervisord -n -c /etc/supervisor/happynewmah.conf
