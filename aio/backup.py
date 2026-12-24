# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright © 2026 lucya.systems — https://lucya.systems
"""Backups: one folder per run under /backups, one tar.gz per container.

The copy is made inside each container, as its own user (only it may read
its keys): every SQLite file anywhere in /data, known by its header, not
its name (Aperture keeps one as console/lucent_outbox.sqlite), is copied
with VACUUM INTO, so a database in WAL mode comes out whole while the tool
runs, and the archive goes to stdout, which the helper writes to disk. The
archive holds /data as it should be restored: the copies under their own
names, everything else as it is, none of their -wal, -shm or -journal.

/backups is whatever was mounted there with `docker run` (a named volume
or a host folder). Without it there are no backups, and the state says so.

With LUCYA_BACKUP_PASSWORD the archives are encrypted on their way to the
disk (seal.py) and end in .tar.gz.enc. To restore one, the helper opens it
into the tool's own volume, never into /backups.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import threading
from datetime import datetime
from pathlib import Path

from . import seal
from .config import settings

log = logging.getLogger("aio")

# runs inside a tool's container: python -c SNAPSHOT /data
SNAPSHOT = r"""
import os, shutil, sqlite3, sys, tarfile
src = sys.argv[1]
tmp = os.path.join(src, ".lucya-backup")
shutil.rmtree(tmp, ignore_errors=True)
os.makedirs(tmp)
def is_sqlite(path):
    try:
        with open(path, "rb") as f:
            return f.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False
copies, beside = {}, set()
for root, dirs, files in os.walk(src):
    dirs[:] = [d for d in dirs if os.path.join(root, d) != tmp]
    for f in files:
        full = os.path.join(root, f)
        if not is_sqlite(full):
            continue
        rel = os.path.relpath(full, src)
        dst = os.path.join(tmp, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        c = sqlite3.connect(full)
        c.execute("VACUUM INTO ?", (dst,))
        c.close()
        copies[rel] = dst
        beside |= {rel + s for s in ("-wal", "-shm", "-journal")}
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as tar:
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if os.path.join(root, d) != tmp]
        for f in files:
            full = os.path.join(root, f)
            rel = os.path.relpath(full, src)
            if rel in copies or rel in beside or rel == ".lucya-restore.tar.gz":
                continue
            tar.add(full, arcname=rel)
    for rel, dst in copies.items():
        tar.add(dst, arcname=rel)
shutil.rmtree(tmp, ignore_errors=True)
print(" ".join(sorted(copies)) or "-", file=sys.stderr)
"""

# runs in a one-off container with the tool's image, as its user, with its
# data volume at /data and the backups read-only at /backups:
#   python -c RESTORE /backups/<run>/<kind>.tar.gz /data
# An encrypted archive was opened by the helper to /data/.lucya-restore.tar.gz;
# that one goes again, whatever happens.
OPENED = ".lucya-restore.tar.gz"
RESTORE = r"""
import os, shutil, sys, tarfile
archive, dst = sys.argv[1], sys.argv[2]
own = os.path.dirname(archive) == dst
try:
    with tarfile.open(archive) as tar:
        members = tar.getmembers()
        for m in members:                      # refuse anything that would leave /data
            if m.name.startswith("/") or ".." in m.name.split("/") or not (m.isfile() or m.isdir()):
                sys.exit(f"refused: {m.name}")
        for name in os.listdir(dst):           # what is there now goes, so nothing old stays beside it
            path = os.path.join(dst, name)
            if path == archive:
                continue
            shutil.rmtree(path) if os.path.isdir(path) and not os.path.islink(path) else os.remove(path)
        tar.extractall(dst, members=members, filter="data")
finally:
    if own:
        os.remove(archive)
print(len(members), file=sys.stderr)
"""

RUN_NAME = r"^\d{4}-\d{2}-\d{2}_\d{6}(-\d+)?$"


def snapshot_argv() -> list[str]:
    return ["python", "-c", SNAPSHOT, "/data"]


class Backups:
    def __init__(self, docker, root: Path | None = None):
        self.docker, self.root = docker, root or settings.backups
        self._lock = threading.Lock()
        self.running: str | None = None          # what is being backed up
        self.last_error: str | None = None

    # ---- where, and whether ----------------------------------------------------
    def available(self) -> bool:
        return self.root.is_dir()

    def _schedule_path(self) -> Path:
        return settings.data_dir / "schedule.json"

    def schedule(self) -> dict:
        try:
            return json.loads(self._schedule_path().read_text())
        except (OSError, ValueError):
            return {"enabled": False, "time": "03:30", "keep": 14, "last_day": None}

    def set_schedule(self, enabled: bool, at: str, keep: int) -> dict:
        s = self.schedule()
        s.update(enabled=enabled, time=at, keep=keep)
        self._schedule_path().write_text(json.dumps(s))
        return s

    def list(self) -> list[dict]:
        if not self.available():
            return []
        out = []
        for d in sorted((p for p in self.root.iterdir() if p.is_dir()), reverse=True):
            meta = {}
            try:
                meta = json.loads((d / "backup.json").read_text())
            except (OSError, ValueError):
                pass
            files = [f for f in d.iterdir() if f.name.endswith((".tar.gz", ".tar.gz.enc"))]
            out.append({"name": d.name, "at": meta.get("at", d.name), "ok": meta.get("ok", False),
                        "kinds": sorted(meta.get("done", [])), "failed": meta.get("failed", {}),
                        "size": sum(f.stat().st_size for f in files), "why": meta.get("why", ""),
                        "encrypted": any(f.suffix == ".enc" for f in files)})
        return out

    # ---- making one ------------------------------------------------------------------
    def run(self, containers: dict[str, str], why: str, *, full: bool = False) -> dict:
        """Back up {kind: container id}. One run at a time. full: every
        container that runs, not only the one about to be changed."""
        if not self.available():
            raise RuntimeError("Keine Ablage für Sicherungen: /backups ist nicht eingehängt.")
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("Es läuft schon eine Sicherung.")
        try:
            password = settings.backup_password
            base = stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
            n = 1
            while (self.root / stamp).exists():         # two runs in one second
                n += 1
                stamp = f"{base}-{n}"
            folder = self.root / stamp
            folder.mkdir(parents=True)
            meta = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), "why": why,
                    "full": full, "done": [], "failed": {}}
            for kind, cid in containers.items():
                self.running = kind
                target, wrap = folder / f"{kind}.tar.gz", None
                if password:
                    target = folder / f"{kind}.tar.gz.enc"
                    wrap = lambda f, kind=kind: seal.Sealer(f, password, kind)     # noqa: E731
                try:
                    code, err = self.docker.exec_to_file(cid, snapshot_argv(), target, wrap)
                    if code != 0:
                        raise RuntimeError(err.strip().splitlines()[-1] if err.strip() else f"Code {code}")
                    meta["done"].append(kind)
                except Exception as e:
                    target.unlink(missing_ok=True)
                    meta["failed"][kind] = str(e)
                    log.warning("Sicherung %s: %s", kind, e)
            meta["ok"] = not meta["failed"]
            (folder / "backup.json").write_text(json.dumps(meta))
            self.last_error = None if meta["ok"] else "; ".join(f"{k}: {v}" for k, v in meta["failed"].items())
            self.prune()
            return {"name": stamp, **meta}
        finally:
            self.running = None
            self._lock.release()

    def prune(self) -> None:
        """Keep the newest runs, and touch nothing else: the folder may be one
        the host uses for other things too. Runs that failed are counted on
        their own, and so are those of one tool before an update: neither
        ever pushes out a good backup of everything."""
        keep = max(1, int(self.schedule().get("keep", 14)))
        full, partial, failed = [], [], []
        for p in sorted(self.root.iterdir(), reverse=True):
            if re.fullmatch(RUN_NAME, p.name) and p.is_dir() and not p.is_symlink():
                meta = self._meta(p)
                (failed if meta.get("ok") is not True else full if self._full(meta) else partial).append(p)
        for old in full[keep:] + partial[keep:] + failed[keep:]:
            shutil.rmtree(old, ignore_errors=True)

    @staticmethod
    def _meta(run: Path) -> dict:
        try:
            meta = json.loads((run / "backup.json").read_text())
        except (OSError, ValueError):
            return {}               # broken off before it was written
        return meta if isinstance(meta, dict) else {}

    @staticmethod
    def _full(meta: dict) -> bool:
        # runs from before "full" was written: their reason tells
        return bool(meta.get("full", not str(meta.get("why", "")).startswith("vor dem ")))

    # ---- restoring ----------------------------------------------------------------------
    def archive(self, run: str, kind: str) -> Path | None:
        """The archive of `kind` in the run `run`, if there is one."""
        if not re.fullmatch(RUN_NAME, run or ""):
            return None
        for path in (self.root / run / f"{kind}.tar.gz", self.root / run / f"{kind}.tar.gz.enc"):
            if path.is_file():
                return path
        return None

    # ---- the daily run ------------------------------------------------------------------
    def due(self, now: datetime) -> bool:
        s = self.schedule()
        if not s.get("enabled") or not self.available():
            return False
        hh, mm = (int(x) for x in s.get("time", "03:30").split(":"))
        return now.strftime("%Y-%m-%d") != s.get("last_day") and (now.hour, now.minute) >= (hh, mm)

    def mark_done_today(self, now: datetime) -> None:
        s = self.schedule()
        s["last_day"] = now.strftime("%Y-%m-%d")
        self._schedule_path().write_text(json.dumps(s))
