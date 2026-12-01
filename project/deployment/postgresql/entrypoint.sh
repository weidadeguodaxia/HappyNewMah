#!/bin/sh
set -eu
export PATH=/usr/lib/postgresql/18/bin:/usr/bin:/bin
export PGDATA=/pgdata/cluster
umask 077
# The unmounted underlying directory is root:root 0700. Never initialize there.
test "$(cat /pgdata/.tenant-id)" = "$HM_DATABASE_OWNER"
if [ ! -f "$PGDATA/PG_VERSION" ]; then
    # A partial init must be recovered explicitly, never erased on retry.
    initdb -D "$PGDATA" --username=postgres --auth-local=peer --auth-host=reject >/dev/null
    printf 'local all postgres peer\nlocal all all scram-sha-256\nhost all all all reject\n' > "$PGDATA/pg_hba.conf"
fi
exec postgres -D "$PGDATA" \
    -c listen_addresses= \
    -c unix_socket_directories=/run/postgresql \
    -c unix_socket_group=10000 -c unix_socket_permissions=0770 \
    -c max_connections=20 -c superuser_reserved_connections=3 \
    -c shared_buffers=64MB -c work_mem=4MB -c maintenance_work_mem=32MB \
    -c max_parallel_workers=0 -c max_worker_processes=0 \
    -c temp_file_limit=131072 -c max_wal_size=128MB -c min_wal_size=32MB \
    -c statement_timeout=30000 -c lock_timeout=5000 \
    -c idle_in_transaction_session_timeout=30000 -c idle_session_timeout=300000 \
    -c logging_collector=off -c log_statement=none -c log_min_error_statement=panic \
    -c log_error_verbosity=terse
