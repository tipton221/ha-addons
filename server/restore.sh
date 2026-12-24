#!/bin/bash
# Replace the server's database with a full backup downloaded from the app (Settings > Download a
# Full Backup). Run as root: /opt/finance-server/restore.sh /root/finance-backup-YYYY-MM-DD.db
# The current database is kept next to it as finance.db.before-restore-<time>, so this can be undone.
# The backup is copied and checked while the app still runs, then renamed into place, so finance.db
# is one whole database at every moment. If this is cut off, run it again.
set -euo pipefail

BASE=/opt/finance-server
DATA="$BASE/data"
DB="$DATA/finance.db"
NEW="$DB.restoring"
FILE="${1:-}"
[ "$(id -u)" = 0 ] || { echo "Run this as root."; exit 1; }
[ -f "$FILE" ] || { echo "Usage: $0 /path/to/finance-backup.db"; exit 1; }

# Not during an update: it would start the app in the middle of this.
exec 9>/run/finance-update.lock
flock -n 9 || { echo "==> Waiting for an update to finish"; flock 9; }

IN_PLACE=""  # once the app is stopped: which database is in place, "previous" or "restored"
finish() {   # however this ends, no copy is left behind and the app is running again
  local code=$?
  set +e
  trap '' INT TERM HUP
  rm -f "$NEW" "$NEW-journal" "$NEW-wal"
  if [ -n "$IN_PLACE" ]; then
    echo "This stopped partway, with the $IN_PLACE database in place. Starting the app again."
    docker restart finance >/dev/null || echo "The app didn't start. Try $BASE/update.sh force"
  fi
  exit "$code"
}
trap finish EXIT
trap 'exit 1' INT TERM HUP

echo "==> Checking the backup"
install -m 600 "$FILE" "$NEW"
# What an unfinished write left next to a database goes with it: SQLite undoes that write on opening it.
for s in -journal -wal; do
  [ ! -e "$FILE$s" ] || install -m 600 "$FILE$s" "$NEW$s"
done
python3 - "$NEW" <<'PY'
import sqlite3, sys
try:
    conn = sqlite3.connect(f"file:{sys.argv[1]}?mode=rw", uri=True)
    ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
except sqlite3.DatabaseError as e:
    sys.exit(f"Not a Finance backup ({e}). Nothing was changed.")
missing = {"transactions", "accounts", "passkeys", "plaid_items"} - tables
if ok != "ok" or missing:
    sys.exit(f"Not a usable Finance backup (integrity: {ok}; missing tables: {', '.join(sorted(missing)) or 'none'}). Nothing was changed.")
n = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
p = conn.execute("SELECT COUNT(*) FROM passkeys").fetchone()[0]
conn.close()
print(f"OK: {n} transactions, {p} passkey(s).")
PY
sync "$NEW"

echo "==> Swapping it in"
IN_PLACE=previous
docker stop finance >/dev/null 2>&1 || true
if [ "$(docker inspect -f '{{.State.Running}}' finance 2>/dev/null)" = true ]; then
  IN_PLACE=""
  echo "The app didn't stop. Nothing was changed."
  exit 1
fi
KEEP="$DB.before-restore-$(date +%Y%m%d-%H%M%S)"
if [ -f "$DB" ]; then
  python3 -c 'import sqlite3, sys
conn = sqlite3.connect(f"file:{sys.argv[1]}?mode=rw", uri=True)
conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
conn.close()' "$DB" 2>/dev/null || echo "The previous database can't be opened. It's kept as it is."
  ln "$DB" "$KEEP"
  echo "Previous database kept as $KEEP"
fi
# Anything still here belongs to the previous database. Next to the new one, SQLite would write it in.
for s in -journal -wal -shm; do
  [ ! -e "$DB$s" ] || mv "$DB$s" "$KEEP$s"
done
mv -f "$NEW" "$DB"
IN_PLACE=restored
docker start finance >/dev/null
IN_PLACE=""
for _ in $(seq 1 30); do
  docker logs --since "$(docker inspect -f '{{.State.StartedAt}}' finance)" finance 2>&1 | grep "Application startup complete" >/dev/null && break
  sleep 2
done
echo
"$BASE/status.sh"
echo "Delete the backup file once everything works: rm $FILE"
