#!/bin/zsh
# Throwaway local Postgres (port 5433) in ./.localdb. Never the shared DB.
set -e
PGBIN=/opt/homebrew/opt/postgresql@16/bin
D="$(cd "$(dirname "$0")/.." && pwd)"
[ -d "$D/.localdb/data" ] || { mkdir -p "$D/.localdb"; $PGBIN/initdb -D "$D/.localdb/data" -A trust -U postgres >/dev/null; }
$PGBIN/pg_isready -h localhost -p 5433 -q || $PGBIN/pg_ctl -D "$D/.localdb/data" -o "-p 5433 -k $D/.localdb" -l "$D/.localdb/pg.log" -w start >/dev/null
$PGBIN/psql -h localhost -p 5433 -U postgres -tc "SELECT 1 FROM pg_database WHERE datname='optracker_test'" | grep -q 1 \
  || $PGBIN/createdb -h localhost -p 5433 -U postgres optracker_test
# Rebuild schema fresh each time: tests own this DB.
$PGBIN/psql -q -h localhost -p 5433 -U postgres optracker_test -c "DROP SCHEMA IF EXISTS optracker CASCADE" >/dev/null
$PGBIN/psql -q -h localhost -p 5433 -U postgres optracker_test -f "$D/migrations/local_schema.sql" >/dev/null
echo "localdb ready: postgresql://postgres@localhost:5433/optracker_test"
