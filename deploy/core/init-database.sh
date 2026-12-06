#!/bin/sh
set -eu
psql --set ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv app_user APP_DB_USER
\getenv app_password APP_DB_PASSWORD
\getenv executor_user EXECUTOR_DB_USER
\getenv executor_password EXECUTOR_DB_PASSWORD
CREATE ROLE :"app_user" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'app_password';
GRANT CONNECT ON DATABASE :DBNAME TO :"app_user";
-- Phase 5 executor login. The migrate job grants it only what claiming and recording needs.
CREATE ROLE :"executor_user" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'executor_password';
GRANT CONNECT ON DATABASE :DBNAME TO :"executor_user";
-- Data-only runtime login. The migrate job owns the schema and grants table privileges.
GRANT USAGE ON SCHEMA public TO :"app_user";
SQL
