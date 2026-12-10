"""
Copy the live (Hostinger) databases into database/ for the local Docker MySQL.

Run it by hand when you want a newer copy; builds never contact live, they only
read the saved files.

For every service whose .env carries the live connection as a commented line,

    # DATABASE_URL="mysql+aiomysql://user:pass@live-host:3306/live_db_name"

this dumps that database (read-only: one consistent snapshot, no locks) to
database/fbos_<service>.sql. The local name comes from the service folder
(src/v1/02_revenue -> fbos_revenue), the same names docker/init.sql creates.

On the first start of the dev stack (empty db_data volume) the MySQL container
imports every file in database/ (docker/initdb/zz_import_database.sh). To import a
fresh copy later, wipe the volume:  docker compose down -v

Live runs MariaDB, local runs MySQL 8.0, so each dump is cleaned on the way out:
- MariaDB 11+ writes a first line "/*M!999999\\- enable the sandbox mode */" that
  the MySQL client rejects; it is dropped.
- DEFINER=`live_user`@`host` clauses are removed (those users do not exist locally).
- MariaDB names unnamed foreign keys `1`, `2`, ... per table; MySQL needs FK names
  unique per database, so they become `<table>_ibfk_<n>` (what MySQL would name them).
- A TEXT/BLOB column with a literal default (MariaDB: DEFAULT '[]') gets the
  expression form MySQL 8.0.13+ accepts: DEFAULT ('[]').

The dumps hold real customer data and password hashes: database/ is gitignored.

Usage (from fbos_services/, needs mariadb-dump or mysqldump on PATH):

    python3 scripts/dump_live_db.py              # all services with a live URL
    python3 scripts/dump_live_db.py revenue      # only some (folder name suffix)
"""

import glob
import os
import re
import shutil
import subprocess
import sys
from urllib.parse import unquote, urlsplit

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
OUT_DIR = os.path.join(BASE_DIR, "database")

LIVE_URL = re.compile(
    r"""^\s*#\s*DATABASE_URL=["']?(mysql\+aiomysql://[^"'\s]+@[^"'\s]*hstgr\.io[^"'\s]*)"""
)
DEFINER = re.compile(rb"\s*DEFINER=`[^`]*`@`[^`]*`")
CREATE_TABLE = re.compile(rb"^CREATE TABLE `([^`]+)`")
NUMBERED_FK = re.compile(rb"CONSTRAINT `(\d+)` FOREIGN KEY")
TEXT_LITERAL_DEFAULT = re.compile(
    rb"^(\s+`[^`]+` (?:tiny|medium|long)?(?:text|blob)\b.*? DEFAULT )('(?:[^'\\]|\\.|'')*')"
)


class DumpCleaner:
    """Rewrites one MariaDB dump, line by line, so MySQL 8.0 accepts it."""

    def __init__(self) -> None:
        self.first_line = True
        self.table = b""

    def clean(self, line: bytes) -> bytes | None:
        if self.first_line:
            self.first_line = False
            if b"enable the sandbox mode" in line:
                return None
        table = CREATE_TABLE.match(line)
        if table:
            self.table = table.group(1)
        line = NUMBERED_FK.sub(
            lambda m: b"CONSTRAINT `" + self.table + b"_ibfk_" + m.group(1) + b"` FOREIGN KEY", line
        )
        line = TEXT_LITERAL_DEFAULT.sub(rb"\1(\2)", line)
        return DEFINER.sub(b"", line)


def find_dump_tool() -> str:
    for name in ("mariadb-dump", "mysqldump"):
        path = shutil.which(name)
        if path:
            return path
    raise SystemExit("Neither mariadb-dump nor mysqldump is on PATH.")


def live_targets(only: list[str]) -> list[tuple[str, str]]:
    """(local_db_name, live_url) for each service .env with a commented live URL."""
    targets = []
    for env_file in sorted(glob.glob(os.path.join(BASE_DIR, "src", "v1", "*", ".env"))):
        folder = os.path.basename(os.path.dirname(env_file))  # e.g. 02_revenue
        service = folder.split("_", 1)[1]
        if only and service not in only:
            continue
        with open(env_file, encoding="utf-8") as fh:
            urls = [m.group(1) for m in map(LIVE_URL.match, fh) if m]
        if urls:
            targets.append((f"fbos_{service}", urls[0]))
        else:
            print(f"  - {folder}: no live DATABASE_URL in .env, skipped")
    return targets


def dump(tool: str, local_db: str, url: str) -> None:
    u = urlsplit(url)
    live_db = u.path.lstrip("/")
    out_path = os.path.join(OUT_DIR, f"{local_db}.sql")
    tmp_path = out_path + ".part"
    cmd = [
        tool,
        "-h", u.hostname or "",
        "-P", str(u.port or 3306),
        "-u", unquote(u.username or ""),
        "--single-transaction",   # consistent InnoDB snapshot without locking live tables
        "--quick",
        "--skip-lock-tables",
        "--no-tablespaces",       # shared-host users lack the PROCESS privilege
        "--hex-blob",
        "--default-character-set=utf8mb4",
        "--skip-dump-date",
        live_db,                  # no --databases: no CREATE DATABASE / USE, so it loads into any name
    ]
    env = dict(os.environ, MYSQL_PWD=unquote(u.password or ""))
    print(f"  - {live_db} -> database/{local_db}.sql ...", end="", flush=True)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    assert proc.stdout is not None
    cleaner = DumpCleaner()
    with open(tmp_path, "wb") as out:
        for line in proc.stdout:
            cleaned = cleaner.clean(line)
            if cleaned is not None:
                out.write(cleaned)
    stderr = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
    if proc.wait() != 0:
        os.remove(tmp_path)
        print(" FAILED")
        raise SystemExit(f"{tool} failed for {live_db}:\n{stderr}")
    os.replace(tmp_path, out_path)
    print(f" {os.path.getsize(out_path) / 1048576:.1f} MB")


def main() -> None:
    only = sys.argv[1:]
    tool = find_dump_tool()
    os.makedirs(OUT_DIR, exist_ok=True)
    targets = live_targets(only)
    if not targets:
        raise SystemExit("No live DATABASE_URL found to dump.")
    print(f"Dumping {len(targets)} live database(s) with {os.path.basename(tool)}:")
    for local_db, url in targets:
        dump(tool, local_db, url)
    print("Done. Recreate the local DB to import them:  docker compose down -v && <dev up command>")


if __name__ == "__main__":
    main()
