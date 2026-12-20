#!/bin/sh
# Produce all three outputs from a single PostgreSQL snapshot.
set -eu
umask 077
TS="${1:?timestamp required}"
case "$TS" in *[!a-zA-Z0-9_.-]*) exit 2;; esac
export PGDATABASE="${DB:-ipc}" PGUSER="${U:-ipc}"
work=$(mktemp -d /tmp/ipc-export.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
cd "$work"
mkdir legacy-export
psql -X -qAt -v ON_ERROR_STOP=1 <<'SQL'
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT pg_export_snapshot() AS snapshot \gset
\setenv IPC_BACKUP_SNAPSHOT :snapshot
\! pg_dump --snapshot="$IPC_BACKUP_SNAPSHOT" -Fc -f db.dump
\if :SHELL_ERROR
    SELECT 1/0;
\endif
\o export.sql
SELECT format('SELECT row_to_json(t) FROM public.%I AS t', tablename) || E'\n' || chr(92) || 'g legacy-export/' || tablename || '.jsonl'
FROM pg_tables WHERE schemaname='public' AND tablename ~ '^[A-Za-z_][A-Za-z0-9_]*$' ORDER BY tablename;
\o
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_tables WHERE schemaname='public' AND tablename !~ '^[A-Za-z_][A-Za-z0-9_]*$') THEN
        RAISE EXCEPTION 'Unsupported export filename';
    END IF;
END $$;
\i export.sql
\o legacy-export/_rowcounts.txt
SELECT format('SELECT %L || ''|'' || count(*) FROM public.%I', tablename, tablename) FROM pg_tables WHERE schemaname='public' ORDER BY tablename \gexec
\o
COMMIT;
SQL
pg_restore -f db.sql db.dump
tar -czf legacy-export.tar.gz legacy-export
ln db.dump "/tmp/ipc-$TS.dump"
ln db.sql "/tmp/ipc-$TS.sql"
ln legacy-export.tar.gz "/tmp/legacy-export-$TS.tar.gz"
ls -l "/tmp/ipc-$TS.dump" "/tmp/ipc-$TS.sql" "/tmp/legacy-export-$TS.tar.gz"
