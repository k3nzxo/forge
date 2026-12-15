#!/bin/sh
# Restores the newest backup into a throwaway database (no network) and prints what is in it.
set -e
f=$(ls -1 /b/*.dump 2>/dev/null | tail -1)
[ -n "$f" ] || { echo "NO_BACKUP"; exit 2; }
echo "FILE $(basename "$f") $(stat -c %s "$f")"
mkdir -p /tmp/pg && chown postgres /tmp/pg
su postgres -c "initdb -D /tmp/pg -A trust >/dev/null && pg_ctl -D /tmp/pg -o '-k /tmp -c listen_addresses=' -w start >/dev/null"
su postgres -c "createdb -h /tmp restore && pg_restore -h /tmp --no-owner --no-acl --exit-on-error -d restore '$f'"
su postgres -c "psql -h /tmp -d restore -qAt -c 'analyze'"
echo "TABLES $(su postgres -c "psql -h /tmp -d restore -At -c \"select count(*) from pg_stat_user_tables\"")"
su postgres -c "psql -h /tmp -d restore -At -F ' ' -c \"select 'ROWS', relname, n_live_tup from pg_stat_user_tables order by n_live_tup desc limit 6\""
echo "RESTORE_OK"
