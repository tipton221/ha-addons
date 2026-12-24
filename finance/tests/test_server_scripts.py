"""The server's shell scripts, run for real in a throwaway folder, with a stand-in for Docker."""
import fcntl
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

import test_app  # noqa: F401  (it puts the app on the path)

from app.db import Database

SERVER = Path(__file__).resolve().parents[2] / "server"

# The container is a file that says "running" or "stopped". CUT_OFF="stop TERM" sends the script that
# called it a signal once "docker stop" is done.
DOCKER = """#!/bin/bash
echo "$1" >> "$SANDBOX/calls"
state="$SANDBOX/container"
case "$1" in
  stop) [ -e "$SANDBOX/stuck" ] || echo stopped > "$state" ;;
  start|restart) echo running > "$state" ;;
  inspect) case "$3" in *Running*) [ "$(cat "$state")" = running ] && echo true || echo false ;; *) echo now ;; esac ;;
  logs) echo "Application startup complete" ;;
esac
set -- $1 $CUT_OFF
[ "$1" != "$2" ] || kill -s "$3" $PPID
"""
# The moment the new database is renamed into place: "before KILL" or "after KILL" cuts the script off there.
MV = """#!/bin/bash
set -- "$@"
case "$*" in *restoring*) swap=yes ;; esac
[ "$swap$CUT_OFF" != "yesbefore KILL" ] || { kill -KILL $PPID; exit; }
REAL_MV "$@"
[ "$swap$CUT_OFF" != "yesafter KILL" ] || kill -KILL $PPID
"""
# The app killed in the middle of a write that is already partly in the file.
HALF_WRITE = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.execute("PRAGMA cache_size=10")
conn.execute("BEGIN")
conn.execute("UPDATE transactions SET note='HALF WRITTEN', raw=raw || 'y'")
os.kill(os.getpid(), 9)
"""


class Sandbox:
    def __init__(self, tmp_path):
        self.base, self.bin = tmp_path / "server", tmp_path / "bin"
        self.data = self.base / "data"
        self.db = self.data / "finance.db"
        for d in (self.data, self.base / "run", self.base / "src" / "finance", self.bin):
            d.mkdir(parents=True)
        for f in SERVER.glob("*.sh"):  # the real scripts, on this folder instead of the server's
            text = f.read_text().replace("/opt/finance-server", str(self.base)).replace("/run/finance", f"{self.base}/run/finance")
            self.script(self.base / f.name, text)
        self.script(self.bin / "docker", DOCKER)
        self.script(self.bin / "mv", MV.replace("REAL_MV", shutil.which("mv")))
        self.script(self.bin / "id", "#!/bin/bash\necho 0\n")
        self.script(self.bin / "systemctl", "#!/bin/bash\necho active\n")
        (self.base / "src" / "finance" / "config.yaml").write_text('version: "1.2.3"\n')
        (self.base / "container").write_text("running\n")
        self.env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "SANDBOX": str(self.base)}

    @staticmethod
    def script(path, text):
        path.write_text(text)
        path.chmod(0o755)

    def run(self, name, *args, cut_off=""):
        if list(self.data.glob("*before-restore*")):
            time.sleep(1 - time.time() % 1)  # the copy it keeps is named after the time, to the second
        return subprocess.run([str(self.base / name), *map(str, args)], env={**self.env, "CUT_OFF": cut_off},
                              capture_output=True, text=True, timeout=60)

    @property
    def running(self):
        return (self.base / "container").read_text().strip() == "running"

    @property
    def calls(self):
        f = self.base / "calls"
        return f.read_text().split() if f.exists() else []


def make_db(path, who, n=3000):
    db = Database(path)
    with db.connect() as conn:
        conn.executemany("INSERT INTO transactions (id, source, account_id, date, name, amount, raw) "
                         "VALUES (?, 'plaid', 'card', '2026-11-16', ?, 5, ?)", [(f"{who}{i}", who, "x" * 900) for i in range(n)])
    return path


def contents(path):
    """{shop name: rows} and any half-written notes, from a copy, so looking changes nothing."""
    copy = path.with_name("look.db")
    for s in ("", "-journal"):
        if Path(f"{path}{s}").exists():
            shutil.copy(f"{path}{s}", f"{copy}{s}")
    conn = sqlite3.connect(copy)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    found = dict(conn.execute("SELECT name, COUNT(*) FROM transactions GROUP BY name").fetchall())
    half = conn.execute("SELECT COUNT(*) FROM transactions WHERE note IS NOT NULL").fetchone()[0]
    conn.close()
    for f in copy.parent.glob("look.db*"):
        f.unlink()
    return found, half


OLD, NEW = ({"Old Shop": 3000}, 0), ({"New Shop": 3000}, 0)


@pytest.fixture
def box(tmp_path):
    box = Sandbox(tmp_path)
    make_db(box.db, "Old Shop")
    box.backup = make_db(tmp_path / "backup.db", "New Shop")
    return box


def cut_off_the_app(box):
    subprocess.run([sys.executable, "-c", HALF_WRITE, str(box.db)], check=False)
    assert (box.data / "finance.db-journal").exists() and b"HALF WRITTEN" in box.db.read_bytes()


def test_restore_puts_back_exactly_the_backup_and_keeps_the_previous_database(box):
    """Also when the app was killed in the middle of a write: what it left goes with the old file."""
    cut_off_the_app(box)
    r = box.run("restore.sh", box.backup)
    assert r.returncode == 0 and "3000 transactions" in r.stdout and box.running, r.stdout + r.stderr
    assert box.db.read_bytes() == box.backup.read_bytes() and box.db.stat().st_mode & 0o777 == 0o600
    kept = [f for f in box.data.iterdir() if f.name.startswith("finance.db.before-restore-")]
    assert len(kept) == 1 and contents(kept[0]) == OLD       # whole, with the unfinished write undone
    assert {f.name for f in box.data.iterdir()} == {"finance.db", kept[0].name}
    assert box.run("restore.sh", kept[0]).returncode == 0    # and it can be undone
    assert contents(box.db) == OLD


@pytest.mark.parametrize("sig", ["TERM", "HUP", "INT"])
def test_restore_stopped_partway_leaves_the_app_running_as_it_was(box, sig):
    cut_off_the_app(box)
    r = box.run("restore.sh", box.backup, cut_off=f"stop {sig}")
    assert r.returncode != 0 and "previous database in place" in r.stdout and box.running
    assert contents(box.db) == OLD and not list(box.data.glob("*restoring*"))
    assert box.run("restore.sh", box.backup).returncode == 0 and contents(box.db) == NEW


@pytest.mark.parametrize("when, then", [("before", OLD), ("after", NEW)])
def test_restore_cut_off_at_the_swap_has_one_whole_database_and_can_run_again(box, when, then):
    """The machine goes down: nothing gets to clean up."""
    cut_off_the_app(box)
    r = box.run("restore.sh", box.backup, cut_off=f"{when} KILL")
    assert r.returncode == -signal.SIGKILL and contents(box.db) == then
    r = box.run("restore.sh", box.backup)
    assert r.returncode == 0 and contents(box.db) == NEW and box.running, r.stdout + r.stderr
    assert not list(box.data.glob("*restoring*")) and not list(box.data.glob("finance.db-*"))


def test_restore_refuses_a_bad_file_or_an_app_that_does_not_stop(box, tmp_path):
    text, other = tmp_path / "notes.txt", tmp_path / "other.db"
    text.write_text("not a database " * 100)
    sqlite3.connect(other).execute("CREATE TABLE t (x)")
    before = box.db.read_bytes()
    for f in (text, other):
        r = box.run("restore.sh", f)
        assert r.returncode == 1 and "Nothing was changed" in r.stderr and "stop" not in box.calls
    (box.base / "stuck").touch()
    r = box.run("restore.sh", box.backup)
    assert r.returncode == 1 and "Nothing was changed" in r.stdout
    assert box.db.read_bytes() == before and [f.name for f in box.data.iterdir()] == ["finance.db"] and box.running


def test_restore_waits_for_an_update_to_finish(box):
    with open(box.base / "run" / "finance-update.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        p = subprocess.Popen([str(box.base / "restore.sh"), str(box.backup)], env=box.env, stdout=subprocess.PIPE, text=True)
        assert "Waiting for an update" in p.stdout.readline() and box.calls == []
    out, _ = p.communicate(timeout=60)
    assert p.returncode == 0 and "stop" in box.calls and contents(box.db) == NEW, out
