#!/usr/bin/env bash
# Run only on a disposable Linux worker with PostgreSQL 18 tools in PATH.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
python="${PYTHON:-python3}"
cpu="${H3_CPU:-0}"
[[ "$cpu" =~ ^[0-9]+$ && "$(id -u)" != 0 ]] || exit 64
[[ "$(pg_ctl --version)" == "pg_ctl (PostgreSQL) 18."* ]] || exit 64
[[ "$("$python" -c 'import sys; print(sys.version_info[:2])')" == "(3, 12)" ]] || exit 64
taskset -pc "$cpu" "$$" >/dev/null
ulimit -v 2097152
unset PGUSER PGHOST PGHOSTADDR PGPORT PGDATABASE PGSERVICE PGSERVICEFILE PGOPTIONS
unset PGPASSFILE PGPASSWORD PGSSLMODE PGDATA DATABASE_URL
work="$(mktemp -d /tmp/cluster-18-XXXXXXXX)"
export GATE_LAB_WORK="$work" PGDATA="$work/data"
cleanup(){
  if [[ -s "$PGDATA/postmaster.pid" ]]; then
    pg_ctl -D "$PGDATA" -m fast -w stop >/dev/null || return 1
  fi
  if [[ "$work" == /tmp/cluster-18-???????? && ! -s "$PGDATA/postmaster.pid" ]]; then
    rm -rf -- "$work"
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
git show 5fa411c2f1b825d2d9f575f1bc827e2ded0ed014:app/infrastructure/telegram_processing.py > "$work/before.py"
export PGHOST=127.0.0.1 PGUSER=postgres PGDATABASE=postgres PGSSLMODE=disable
PGPORT=$("$python" -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1])')
export PGPORT
"$python" -c 'import secrets; print(secrets.token_hex(24))' > "$work/pw"
initdb -D "$PGDATA" -U "$PGUSER" --pwfile="$work/pw" -A scram-sha-256 --encoding=UTF8 --locale=C --no-sync > "$work/init.log"
cat >> "$PGDATA/postgresql.conf" <<END
listen_addresses = '127.0.0.1'
port = $PGPORT
unix_socket_directories = ''
timezone = 'UTC'
jit = off
shared_buffers = '32MB'
END
pg_ctl -D "$PGDATA" -l "$work/log" -w start >/dev/null
export PGPASSWORD="$(< "$work/pw")"
rm -- "$work/pw"
createdb gate
export PGDATABASE=gate
export DATABASE_URL="postgresql+asyncpg://$PGUSER:$PGPASSWORD@$PGHOST:$PGPORT/$PGDATABASE"
export PYTHONHASHSEED=1008 PYTHONPATH="$PWD:$PWD/tests" GATE_ENV=ci GATE_DEFAULT_MODE=manual
"$python" -B scripts/benchmark_receipt_replay.py "$work/before.py" "${1:-1}"
