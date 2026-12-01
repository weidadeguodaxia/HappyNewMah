#!/bin/bash
set -euo pipefail
IFS= read -r APP_DB_PASSWORD < /run/secrets/postgresql_app_password
export APP_DB_PASSWORD
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv app_password APP_DB_PASSWORD
CREATE ROLE happynewmah WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD :'app_password';
CREATE DATABASE happynewmah OWNER happynewmah;
\connect happynewmah
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO happynewmah;
SQL
unset APP_DB_PASSWORD
