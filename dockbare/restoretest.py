"""Restore tests: prove on a schedule that what lies on the remotes can really be restored.

Each run takes the volumes whose last test is the longest ago, downloads their newest backup from a
remote into a scratch folder and reads it completely (decryption, checksums, every file). With depth
``restore`` it is also unpacked into a throwaway volume and the files are counted. Live volumes and
containers are never involved.
"""
from __future__ import annotations

import hashlib
import logging
import shutil
import time
import uuid
from pathlib import Path

from apscheduler.triggers.cron import CronTrigger

from . import archive
from .db import rows_to_dicts
from .manager import SAFETY, Manager, ManagerError, fmt_bytes
from .tasks import Task

log = logging.getLogger("dockbare.restoretest")
DEFAULTS = {"enabled": False, "frequency": "weekly", "weekday": 6, "time": "05:00", "depth": "verify", "per_run": 3}
SCRATCH = "_restore-test"


class RestoreTests:
    def __init__(self, manager: Manager):
        self.m = manager

    # ---------------------------------------------------------------- settings
    def settings(self) -> dict:
        return {**DEFAULTS, **(self.m.db.get_setting("restore_tests", {}) or {})}

    def save_settings(self, data: dict) -> dict:
        s = self.settings()
        s.update({k: data[k] for k in DEFAULTS if k in data})
        s["enabled"] = bool(s["enabled"])
        s["frequency"] = s["frequency"] if s["frequency"] in ("daily", "weekly", "monthly") else "weekly"
        s["depth"] = s["depth"] if s["depth"] in ("verify", "restore") else "verify"
        s["weekday"] = min(6, max(0, int(s["weekday"] or 0)))
        s["per_run"] = min(50, max(1, int(s["per_run"] or 1)))
        try:
            hh, mm = (int(x) for x in str(s["time"]).split(":"))
            if not (0 <= hh < 24 and 0 <= mm < 60):
                raise ValueError
        except ValueError as e:
            raise ManagerError("Time must be HH:MM.") from e
        s["time"] = f"{hh:02d}:{mm:02d}"
        self.m.db.set_setting("restore_tests", s)
        self.install_job()
        self.m.event("info", "settings.saved", f"Restore tests {'on, ' + s['frequency'] if s['enabled'] else 'off'}")
        return s

    def install_job(self) -> None:
        sch, s = self.m.scheduler, self.settings()
        try:
            sch.remove_job("restore-test")
        except Exception:  # noqa: BLE001
            pass
        if not s["enabled"]:
            return
        hh, mm = s["time"].split(":")
        when = {"weekly": {"day_of_week": str(s["weekday"])}, "monthly": {"day": 1}}.get(s["frequency"], {})
        sch.add_job(self.scheduled, CronTrigger(hour=int(hh), minute=int(mm), timezone=self.m.settings.timezone, **when), id="restore-test", replace_existing=True)

    def clean_scratch(self) -> None:
        shutil.rmtree(self.m.settings.backup_dir / SCRATCH, ignore_errors=True)
        try:
            self.m.docker.cleanup_test_volumes()
        except Exception as e:  # noqa: BLE001
            log.debug("Test volume cleanup: %s", e)

    # ----------------------------------------------------------------- results
    def results(self, limit: int = 50) -> list[dict]:
        names = {r["id"]: r["name"] for r in self.m.list_remotes()}
        rows = rows_to_dicts(self.m.db.query("SELECT * FROM restore_tests ORDER BY ts DESC, id DESC LIMIT ?", (limit,)))
        for r in rows:
            r["ok"] = bool(r["ok"])
            r["remote"] = names.get(r["remote_id"])
        return rows

    def summary(self) -> dict:
        """Newest result per volume that still has backups, and the state of the schedule."""
        have = {b["volume"] for b in self.m.list_backups() if b["source"] != SAFETY}
        newest: dict[str, dict] = {}
        proven: dict[str, float] = {}
        for r in self.results(2000):
            if r["volume"] in have:
                newest.setdefault(r["volume"], r)
                if r["ok"]:
                    proven.setdefault(r["volume"], r["ts"])
        sch = self.m.scheduler
        job = sch.get_job("restore-test") if sch.running else None
        return {
            **self.settings(), "next_run": job.next_run_time.timestamp() if job and job.next_run_time else None,
            "running": any(t.kind == "restore-test" for t in self.m.tasks.list(active_only=True)),
            "volumes": len(have), "proven": proven, "never": sorted(have - set(proven)),
            "failing": [{k: r[k] for k in ("volume", "filename", "ts", "error", "remote")} for r in newest.values() if not r["ok"]],
            "last": max(newest.values(), key=lambda r: r["ts"], default=None),
        }

    # --------------------------------------------------------------------- run
    def scheduled(self) -> None:
        if not self.summary()["running"]:
            self.start()

    def start(self, volumes: list[str] | None = None) -> Task:
        if any(t.kind == "restore-test" for t in self.m.tasks.list(active_only=True)):
            raise ManagerError("A restore test is already running.")
        picks = self.pick(volumes)
        if not picks:
            raise ManagerError("There is no backup to test yet.")
        return self.m.tasks.submit("restore-test", f"Restore test of {len(picks)} volume(s)", lambda t: self._run(t, picks))

    def pick(self, volumes: list[str] | None = None) -> list[dict]:
        """Newest backup of the volumes that were not tested for the longest time."""
        newest: dict[str, dict] = {}
        for b in self.m.list_backups():  # newest first
            if b["source"] != SAFETY and (volumes is None or b["volume"] in volumes):
                newest.setdefault(b["volume"], b)
        last = {r["volume"]: r["ts"] for r in self.m.db.query("SELECT volume, MAX(ts) AS ts FROM restore_tests GROUP BY volume")}
        order = sorted(newest.values(), key=lambda b: (last.get(b["volume"], 0), b["volume"]))
        return order if volumes else order[:self.settings()["per_run"]]

    def _remote_for(self, b: dict) -> str | None:
        """Take turns between the remotes that have this backup."""
        ids = {r["id"] for r in self.m.list_remotes() if r["enabled"]}
        have = [rid for rid, u in b["uploads"].items() if u["status"] == "synced" and rid in ids]
        used = {r["remote_id"]: r["ts"] for r in self.m.db.query("SELECT remote_id, MAX(ts) AS ts FROM restore_tests WHERE volume=? GROUP BY remote_id", (b["volume"],))}
        return min(have, key=lambda rid: (used.get(rid, 0), rid), default=None)

    def _run(self, task: Task, picks: list[dict]) -> dict:
        depth = self.settings()["depth"]
        results = []
        for i, b in enumerate(picks, 1):
            task.check_cancel()
            task.set_progress(phase="testing", item=i, items=len(picks), volume=b["volume"], bytes=0, total=None)
            results.append(self._test(task, b, depth))
        bad = [r for r in results if not r["ok"]]
        if bad:
            self.m.notifier.notify("restore_test", f"Restore test failed: {', '.join(r['volume'] for r in bad)}",
                                   "\n".join(f"{r['volume']} ({r['where']}): {r['error']}" for r in bad), "error")
            raise ManagerError(f"{len(bad)} of {len(results)} restore tests failed: " + "; ".join(f"{r['volume']}: {r['error']}" for r in bad))
        return {"results": results}

    def _test(self, task: Task, b: dict, depth: str) -> dict:
        m, started = self.m, time.time()
        rid = self._remote_for(b)
        where = (m.get_remote(rid) or {}).get("name") if rid else "local copy"
        out = {"volume": b["volume"], "filename": b["filename"], "where": where, "ok": False, "files": None, "bytes": None, "error": None}
        folder = m.settings.backup_dir / SCRATCH / uuid.uuid4().hex
        task.add_log(f"{b['volume']}: testing {b['filename']} from {where}")
        try:
            path = Path(b["path"])
            if rid:
                need, free = m.backup_footprint(b), m.disk_usage().get("free")
                if free is not None and free < need + 64 * 1024 ** 2:
                    raise ManagerError(f"Not enough free disk space for the download ({fmt_bytes(need)}).")
                path = m.fetch_backup(m.build_remote(rid), b["volume"], b["filename"], folder, progress=lambda n: task.set_progress(bytes=n), log=task.add_log)
                if b["sha256"] and _sha256(path) != b["sha256"]:
                    raise ManagerError("The file on the remote differs from the original (checksum mismatch).")
            res = archive.verify_backup(path, m.keyring)
            if not res["ok"]:
                raise ManagerError(res["error"])
            out.update(files=res["files"], bytes=res["bytes"])
            task.add_log(f"{b['volume']}: read completely, {res['files']} files, {fmt_bytes(res['bytes'])}")
            if depth == "restore" and res["kind"] == "files":
                self._unpack(task, b["volume"], path, res)
            out["ok"] = True
        except Exception as e:  # noqa: BLE001
            out["error"] = str(e) or e.__class__.__name__
            task.add_log(f"{b['volume']}: FAILED: {out['error']}")
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        m.db.execute(
            "INSERT INTO restore_tests(ts, volume, filename, backup_created_at, remote_id, source, depth, ok, files, bytes, duration, error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), b["volume"], b["filename"], b["created_at"], rid, "remote" if rid else "local", depth, int(out["ok"]), out["files"], out["bytes"], time.time() - started, out["error"]))
        m.db.execute("DELETE FROM restore_tests WHERE id NOT IN (SELECT id FROM restore_tests ORDER BY id DESC LIMIT 5000)")
        if out["ok"]:
            m.event("success", "restore_test.passed", f"Restore test passed: {b['volume']} from {where}, {out['files']} files", volume=b["volume"], remote_id=rid, backup=b["filename"])
        else:
            m.event("error", "restore_test.failed", f"Restore test failed: {b['volume']} from {where}: {out['error']}", volume=b["volume"], remote_id=rid, backup=b["filename"])
            if archive.is_incremental(b["filename"]):
                m.distrust_chunks(b["volume"])
        return out

    def _unpack(self, task: Task, volume: str, path: Path, res: dict) -> None:
        d = self.m.docker
        tmp = d.create_test_volume()
        try:
            archive.restore_backup(d, self.m.keyring, tmp, path, clear=False)
            found, want = d.count_volume_files(tmp), res["files"] + res["links"]
            if found != want:
                raise ManagerError(f"Unpacked {found} files, expected {want}.")
            task.add_log(f"{volume}: unpacked into a test volume, all {found} files present")
        finally:
            d.remove_test_volume(tmp)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()
