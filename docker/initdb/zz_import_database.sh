#!/bin/bash
# Imports the live-database copies from database/ (made by scripts/dump_live_db.py)
# into the local MySQL. Mounted by docker-compose.dev.yml into
# /docker-entrypoint-initdb.d, so the MySQL entrypoint sources it only on the first
# start of an empty db_data volume, after init.sql has created the fbos_* databases
# ("zz_" sorts it after "init.sql"). To import again: docker compose down -v.
#
# database/fbos_<service>.sql is loaded into the database fbos_<service>.
# Sourced (not executed), so docker_process_sql from the entrypoint is available.

shopt -s nullglob
dumps=(/fbos-database/fbos_*.sql)
shopt -u nullglob

if [ "${#dumps[@]}" -eq 0 ]; then
	mysql_note "No live-database copies in database/, skipping import"
else
	for dump in "${dumps[@]}"; do
		db="$(basename "$dump" .sql)"
		mysql_note "Importing $dump into $db"
		docker_process_sql -e "CREATE DATABASE IF NOT EXISTS \`$db\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
		docker_process_sql --database="$db" < "$dump"
	done
	mysql_note "Imported ${#dumps[@]} live-database copies"
fi
