"""Orchestration: backups, uploads, sync, schedules, pruning, restore, remotes."""
from __future__ import annotations

import io
import json
import logging
import os
import re
import secrets
import shutil
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from . import __version__, archive, chunks, crypto, dumps, retention
from .config import Settings
from .db import Database, row_to_dict, rows_to_dicts
from .dockerctl import ANON_VOLUME, DockerCtl, DockerError, valid_volume_name
from .notify import Notifier, DEFAULT_SETTINGS as NOTIFY_DEFAULTS
from .remotes.base import OWN
from .remotes import Remote, RemoteError, RemoteInfo, SECRET_FIELDS, REMOTE_TYPES, build_remote
from .tasks import Task, TaskManager

log = logging.getLogger("dockbare.manager")

HEALTH_RETRIES = 2            # extra attempts before a remote counts as unreachable
HEALTH_RETRY_DELAY = 5.0      # seconds between attempts
HEALTH_RECHECK_SECONDS = 120  # re-check a failed remote this soon instead of waiting a full interval

GENERAL_DEFAULTS = {
    "compression_level": 6,
    "encrypt_default": True,
    "stop_containers_default": True,
    "max_parallel_backups": 2,
    "events_keep_days": 365,
    "remote_health_interval_minutes": 15,
    "sync_enabled": False,
    "sync_interval_minutes": 60,
    "display_timezone": "",
    "config_autopush": True,
    "retry_attempts": 3,          # extra tries for scheduled backups and uploads
    "retry_delay_minutes": 10,    # before the first one; the wait grows with every try
    "safety_keep_days": 7,        # how long the copy made before a restore is kept
}

SAFETY = "safety"  # ``source`` of the automatic copy made before a restore


NOTIFY_SECRET_PATHS = (("ntfy", "token"), ("email", "password"), ("webhook", "secret"))


class ManagerError(Exception):
    pass


def policy_of(sched: dict) -> dict:
    """Local retention policy of a schedule row."""
    return {"mode": sched.get("retention") or "simple", **{k: int(sched.get(k) or 0) for k in retention.FIELDS}}


class Manager:
    def __init__(self, settings: Settings, db: Database, dockerctl: DockerCtl, keyring: crypto.Keyring,
                 tasks: TaskManager, secretbox: crypto.SecretBox):
        self.settings = settings
        self.db = db
        self.docker = dockerctl
        self.keyring = keyring
        self.tasks = tasks
        self.secretbox = secretbox
        self.notifier = Notifier(self._notify_settings_plain)
        self.scheduler = BackgroundScheduler(timezone=settings.timezone, job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 3600})
        self._volume_locks: dict[str, threading.Lock] = {}
        self._remote_locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()
        self._remote_meta_cache: dict[tuple, dict] = {}
        self._pack_bytes = 0   # size of the shared data files of incremental backups
        self._backup_slots = threading.BoundedSemaphore(max(1, int(self.general().get("max_parallel_backups", 2))))
        self.remote_health: dict[str, dict] = {}
        self._remote_health_locks: dict[str, threading.Lock] = {}
        self._last_scan = 0.0
        self._scan_lock = threading.Lock()
        self._usage_cache: dict[str, tuple[float, int | None]] = {}
        self.hostname = socket.gethostname()
        self.started_at = time.time()
        self.peers = None  # set by app wiring
        self.uptime = None  # set by app wiring
        self.metrics = None  # set by app wiring
        self.alerts = None  # set by app wiring
        self.cleanup = None  # set by app wiring
        self.utilities = None  # set by app wiring
        self.configsync = None  # set by app wiring
        self.reports = None  # set by app wiring
        self.stacks = None  # set by app wiring
        self.restore_tests = None  # set by app wiring

    # ------------------------------------------------------------------ start
    def start(self) -> None:
        if self.db.get_setting("first_start_at") is None:
            self.db.set_setting("first_start_at", time.time())
            self.event("warning", "app.fresh_database", f"Fresh database created in {self.settings.data_dir}")
        self.migrate_legacy()
        self.sync_env_remotes()
        self.docker.cleanup_helpers()
        self._clean_partial_files()
        try:
            self._recover_interrupted()
        except Exception:  # noqa: BLE001
            log.exception("Could not clean up after an interrupted run")
        self.scan_backups()
        self.scheduler.start()
        for s in self.list_schedules():
            self._install_schedule_job(s["volume"], s)
        self._install_sync_job()
        self._install_health_job()
        self.scheduler.add_job(self.process_retries, IntervalTrigger(seconds=30), id="retries", replace_existing=True)
        self.scheduler.add_job(self.housekeeping, IntervalTrigger(hours=6), id="housekeeping", replace_existing=True)
        self.scheduler.add_job(self.check_all_remotes, "date", id="health-initial", replace_existing=True)
        self.event("info", "app.start", f"Dockbare {__version__} started on {self.hostname}")

    def stop(self) -> None:
        try:
            self.scheduler.shutdown(wait=False)
        except Exception:  # noqa: BLE001
            pass

    # --------------------------------------------------------------- settings
    INSTANCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

    def instance_name(self) -> str:
        """Stable name of this installation, used for per-instance folders on remotes."""
        if self.settings.instance_name:
            return self.settings.instance_name
        name = self.db.get_setting("instance_name")
        if not name:
            name = "dockbare-" + secrets.token_hex(2)
            self.db.set_setting("instance_name", name)
        return name

    def set_instance_name(self, name: str) -> str:
        if self.settings.instance_name:
            raise ManagerError("The instance name comes from DOCKBARE_INSTANCE_NAME in .env; change it there.")
        name = (name or "").strip()
        if not self.INSTANCE_RE.match(name):
            raise ManagerError("Instance name may contain letters, digits, '.', '_' and '-' (max 64).")
        old = self.instance_name()
        self.db.set_setting("instance_name", name)
        if old != name:
            self.event("warning", "settings.instance_renamed", f"Instance renamed from '{old}' to '{name}'; remotes now use the new folder")
        return name

    def general(self) -> dict:
        g = dict(GENERAL_DEFAULTS)
        g.update(self.db.get_setting("general", {}) or {})
        return g

    def save_general(self, data: dict) -> dict:
        g = self.general()
        for k in GENERAL_DEFAULTS:
            if k in data:
                g[k] = data[k]
        g["compression_level"] = min(9, max(1, int(g.get("compression_level", 6))))
        g["max_parallel_backups"] = min(8, max(1, int(g.get("max_parallel_backups", 2))))
        g["events_keep_days"] = min(3650, max(7, int(g.get("events_keep_days", 365))))
        g["sync_interval_minutes"] = min(100000, max(5, int(g.get("sync_interval_minutes", 60))))
        g["remote_health_interval_minutes"] = min(100000, max(1, int(g.get("remote_health_interval_minutes", 15))))
        g["retry_attempts"] = min(10, max(0, int(g.get("retry_attempts") or 0)))
        g["retry_delay_minutes"] = min(1440, max(1, int(g.get("retry_delay_minutes") or 10)))
        g["safety_keep_days"] = min(365, max(1, int(g.get("safety_keep_days") or 7)))
        g["encrypt_default"] = bool(g.get("encrypt_default"))
        g["stop_containers_default"] = bool(g.get("stop_containers_default"))
        g["sync_enabled"] = bool(g.get("sync_enabled"))
        g["config_autopush"] = bool(g.get("config_autopush", True))
        self.db.set_setting("general", g)
        self._backup_slots = threading.BoundedSemaphore(g["max_parallel_backups"])
        self._install_sync_job()
        self._install_health_job()
        self.event("info", "settings.saved", "General settings saved")
        return g

    def _notify_settings_plain(self) -> dict:
        stored = self.db.get_setting("notifications", {}) or {}
        out = json.loads(json.dumps(stored))
        for section, key in NOTIFY_SECRET_PATHS:
            if isinstance(out.get(section), dict) and out[section].get(key):
                try:
                    out[section][key] = self.secretbox.decrypt(out[section][key])
                except crypto.CryptoError as e:
                    log.error("Cannot decrypt notification secret %s.%s: %s", section, key, e)
                    out[section][key] = ""
        # values from .env / environment take precedence
        for section, vals in self.settings.notify_env.items():
            out.setdefault(section, {}).update(vals)
        return out

    def notify_settings_public(self) -> dict:
        s = self.notifier.settings
        for section, key in NOTIFY_SECRET_PATHS:
            s[section][key + "_set"] = bool(s[section].get(key))
            s[section][key] = ""
        s["env_locked"] = {section: sorted(vals.keys()) for section, vals in self.settings.notify_env.items()}
        return s

    def save_notify_settings(self, data: dict) -> dict:
        current = self._notify_settings_plain()
        merged = json.loads(json.dumps(NOTIFY_DEFAULTS))
        for section in ("ntfy", "email", "webhook", "events"):
            if isinstance(current.get(section), dict):
                merged[section].update(current[section])
            if isinstance(data.get(section), dict):
                incoming = dict(data[section])
                for sec_section, key in NOTIFY_SECRET_PATHS:
                    if sec_section == section and key in incoming and incoming[key] in ("", None):
                        incoming.pop(key)  # blank → keep existing secret
                for key in self.settings.notify_env.get(section, {}):
                    incoming.pop(key, None)  # locked by .env; never persisted from the UI
                merged[section].update(incoming)
        for section, key in NOTIFY_SECRET_PATHS:
            if merged[section].get(key):
                merged[section][key] = self.secretbox.encrypt(merged[section][key])
        self.db.set_setting("notifications", merged)
        self.event("info", "settings.saved", "Notification settings saved")
        return self.notify_settings_public()

    # ----------------------------------------------------------------- events
    def event(self, level: str, kind: str, message: str, **kw) -> None:
        try:
            self.db.add_event(level, kind, message, **kw)
        except Exception:  # noqa: BLE001
            log.exception("Failed to store event")
        getattr(log, "warning" if level in ("warning", "error") else "info")("%s %s", kind, message)
        cs = self.configsync
        if cs is not None and kind in cs.TRIGGER_KINDS and self.scheduler.running:
            cs.schedule_push()

    def list_events(self, *, limit: int = 200, level: str | None = None, kind: str | None = None,
                    volume: str | None = None, q: str | None = None, since: float | None = None,
                    before_id: int | None = None) -> list[dict]:
        sql = "SELECT * FROM events WHERE 1=1"
        params: list[Any] = []
        if level:
            sql += " AND level=?"
            params.append(level)
        if kind:
            sql += " AND kind LIKE ?"
            params.append(kind + "%")
        if volume:
            sql += " AND volume=?"
            params.append(volume)
        if q:
            sql += " AND (message LIKE ? OR volume LIKE ? OR backup LIKE ?)"
            params += [f"%{q}%"] * 3
        if since:
            sql += " AND ts >= ?"
            params.append(since)
        if before_id:
            sql += " AND id < ?"
            params.append(before_id)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(min(1000, max(1, limit)))
        rows = rows_to_dicts(self.db.query(sql, tuple(params)))
        for r in rows:
            if r.get("data"):
                try:
                    r["data"] = json.loads(r["data"])
                except json.JSONDecodeError:
                    pass
        return rows

    # ---------------------------------------------------------------- remotes
    def list_remotes(self, with_secrets: bool = False) -> list[dict]:
        out = []
        for row in self.db.query("SELECT * FROM remotes ORDER BY name COLLATE NOCASE"):
            out.append(self._remote_row(row, with_secrets))
        return out

    def _remote_row(self, row, with_secrets: bool) -> dict:
        d = row_to_dict(row)
        cfg = json.loads(d.pop("config") or "{}")
        if with_secrets:
            for k in SECRET_FIELDS:
                if cfg.get(k):
                    cfg[k] = self.secretbox.decrypt(cfg[k])
        else:
            for k in SECRET_FIELDS:
                cfg[k + "_set"] = bool(cfg.get(k))
                cfg.pop(k, None)
        d["config"] = cfg
        d["enabled"] = bool(d["enabled"])
        d["health"] = self.remote_health.get(d["id"])
        d["source"] = "env" if d["id"].startswith("env-") else "ui"
        d["instance"] = self.instance_name() if cfg.get("instance_dir") else None
        return d

    def get_remote(self, remote_id: str, with_secrets: bool = False) -> dict | None:
        row = self.db.one("SELECT * FROM remotes WHERE id=?", (remote_id,))
        return self._remote_row(row, with_secrets) if row else None

    def build_remote(self, remote_id: str) -> Remote:
        r = self.get_remote(remote_id, with_secrets=True)
        if not r:
            raise ManagerError(f"Remote {remote_id} not found.")
        return build_remote(RemoteInfo(r["id"], r["name"], r["type"], r["enabled"], r["config"], instance=self.instance_name()))

    def _remote_from_payload(self, data: dict, existing_id: str | None = None) -> RemoteInfo:
        rtype = (data.get("type") or "ftp").lower()
        if rtype not in REMOTE_TYPES:
            raise ManagerError("Unsupported remote type.")
        name = (data.get("name") or "").strip()
        if not name:
            raise ManagerError("Remote name is required.")
        cfg = dict(data.get("config") or {})
        if existing_id:
            current = self.get_remote(existing_id, with_secrets=True)
            if current:
                for k in SECRET_FIELDS:
                    if cfg.get(k) in ("", None) and current["config"].get(k):
                        cfg[k] = current["config"][k]
        cfg = {k: v for k, v in cfg.items() if not k.endswith("_set")}
        cfg["host"] = (cfg.get("host") or "").strip()
        if not cfg["host"]:
            raise ManagerError("Host is required.")
        if rtype == "s3":
            cfg["bucket"] = (cfg.get("bucket") or "").strip()
            cfg["region"] = (cfg.get("region") or "").strip()
            cfg["lock_days"] = min(3650, max(0, int(cfg.get("lock_days") or 0)))
        cfg["port"] = int(cfg.get("port") or {"ftp": 21, "s3": 443}.get(rtype, 22))
        if not (0 < cfg["port"] < 65536):
            raise ManagerError("Port is out of range.")
        cfg["base_path"] = (cfg.get("base_path") or "").strip()
        if not cfg["base_path"] or cfg["base_path"].strip("/") == "":
            raise ManagerError("Base path is required and must not be the root directory.")
        cfg["instance_dir"] = bool(cfg.get("instance_dir", True))
        if rtype == "s3":
            try:
                build_remote(RemoteInfo("check", name, rtype, True, cfg))
            except RemoteError as e:
                raise ManagerError(str(e)) from e
        return RemoteInfo(existing_id or uuid.uuid4().hex[:12], name, rtype, bool(data.get("enabled", True)), cfg, instance=self.instance_name())

    def save_remote(self, data: dict, remote_id: str | None = None, *, allow_env: bool = False) -> dict:
        if remote_id and remote_id.startswith("env-") and not allow_env:
            raise ManagerError("This remote is configured in .env (DOCKBARE_REMOTE_*); change it there and restart.")
        info = self._remote_from_payload(data, remote_id)
        cfg = dict(info.config)
        for k in SECRET_FIELDS:
            if cfg.get(k):
                cfg[k] = self.secretbox.encrypt(cfg[k])
        now = time.time()
        if remote_id and self.get_remote(remote_id):
            self.db.execute("UPDATE remotes SET name=?, type=?, enabled=?, config=?, updated_at=? WHERE id=?",
                            (info.name, info.type, int(info.enabled), json.dumps(cfg), now, remote_id))
            if not allow_env:
                self.event("info", "remote.updated", f"Remote '{info.name}' updated", remote_id=remote_id)
        elif remote_id and not allow_env:
            raise ManagerError("Remote not found.")
        else:
            self.db.execute("INSERT INTO remotes(id, name, type, enabled, config, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
                            (info.id, info.name, info.type, int(info.enabled), json.dumps(cfg), now, now))
            self.event("info", "remote.created", f"Remote '{info.name}' added ({info.type}{', from .env' if allow_env else ''})", remote_id=info.id)
        self.remote_health.pop(info.id, None)
        threading.Thread(target=self.check_remote_health, args=(info.id,), daemon=True).start()
        return self.get_remote(info.id)

    def delete_remote(self, remote_id: str, *, allow_env: bool = False) -> None:
        r = self.get_remote(remote_id)
        if not r:
            raise ManagerError("Remote not found.")
        if r["source"] == "env" and not allow_env:
            raise ManagerError("This remote is configured in .env (DOCKBARE_REMOTE_*); remove it there and restart.")
        self.db.execute("DELETE FROM remotes WHERE id=?", (remote_id,))
        self.db.execute("DELETE FROM uploads WHERE remote_id=?", (remote_id,))
        for s in self.list_schedules():
            if remote_id in s.get("remotes", []):
                s["remotes"] = [x for x in s["remotes"] if x != remote_id]
                self._store_schedule(s["volume"], s)
        if self.stacks:
            self.stacks.forget_remote(remote_id)
        self.db.execute("DELETE FROM retries WHERE kind='upload' AND key LIKE ?", (f"%|{remote_id}",))
        self.remote_health.pop(remote_id, None)
        self.event("warning", "remote.deleted", f"Remote '{r['name']}' deleted", remote_id=remote_id)

    def sync_env_remotes(self) -> None:
        """Mirror DOCKBARE_REMOTE_<n>_* blocks into the remotes table (ids ``env-<n>``)."""
        wanted = {f"env-{r['index']}": r for r in self.settings.env_remotes}
        for rid, r in wanted.items():
            try:
                self.save_remote({"name": r["name"], "type": r["type"], "enabled": r["enabled"], "config": r["config"]}, rid, allow_env=True)
            except ManagerError as e:
                log.error("Invalid env remote %s: %s", rid, e)
        for row in self.db.query("SELECT id, name FROM remotes WHERE id LIKE 'env-%'"):
            if row["id"] not in wanted:
                self.delete_remote(row["id"], allow_env=True)
                log.info("Removed env remote %s (no longer in environment)", row["name"])

    def test_remote(self, data: dict | None = None, remote_id: str | None = None, *, write: bool = False) -> tuple[bool, str]:
        if data is not None:
            info = self._remote_from_payload(data, remote_id)
            remote = build_remote(info)
        elif remote_id:
            remote = self.build_remote(remote_id)
        else:
            raise ManagerError("Nothing to test.")
        remote.test_write = write
        ok, msg = remote.test()
        learned = getattr(remote, "learned_fingerprint", None)
        if ok and learned and remote_id and not remote.config.get("host_key_fingerprint"):
            # pin the host key (TOFU) on the stored remote
            r = self.get_remote(remote_id, with_secrets=True)
            if r:
                r["config"]["host_key_fingerprint"] = learned
                self.save_remote({"name": r["name"], "type": r["type"], "enabled": r["enabled"], "config": r["config"]}, remote_id, allow_env=True)
        return ok, msg

    def _health_lock(self, remote_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._remote_health_locks.setdefault(remote_id, threading.Lock())

    def _probe_remote(self, remote_id: str) -> tuple[bool, str]:
        try:
            return self.test_remote(remote_id=remote_id)
        except Exception as e:  # noqa: BLE001
            return False, str(e)

    def check_remote_health(self, remote_id: str) -> dict:
        # Serialized per remote: overlapping checks (startup, save, test button, schedule) must not
        # overwrite a fresh result with an older one.
        with self._health_lock(remote_id):
            r = self.get_remote(remote_id)
            if not r:
                return {"ok": False, "message": "not found", "checked_at": time.time()}
            if not r["enabled"]:
                h = {"ok": None, "message": "disabled", "checked_at": time.time()}
            else:
                ok, msg = self._probe_remote(remote_id)
                for _ in range(HEALTH_RETRIES):
                    if ok:
                        break
                    # one failed connect (timeout, connection limit, network blip) is not an outage
                    time.sleep(HEALTH_RETRY_DELAY)
                    ok, msg = self._probe_remote(remote_id)
                h = {"ok": ok, "message": msg, "checked_at": time.time()}
                prev = self.remote_health.get(remote_id)
                if prev and prev.get("ok") and not ok:
                    self.event("warning", "remote.unreachable", f"Remote '{r['name']}' became unreachable: {msg}", remote_id=remote_id)
                elif prev and prev.get("ok") is False and ok:
                    self.event("info", "remote.reachable", f"Remote '{r['name']}' is reachable again", remote_id=remote_id)
                    self._retry_uploads_now(remote_id)
                if not ok:
                    # don't leave a remote marked down for a whole health interval
                    try:
                        self.scheduler.add_job(self.check_remote_health, "date", args=[remote_id], id=f"health-recheck-{remote_id}",
                                               run_date=datetime.now(timezone.utc) + timedelta(seconds=HEALTH_RECHECK_SECONDS),
                                               replace_existing=True)
                    except Exception:  # noqa: BLE001  (scheduler not running, e.g. in tests)
                        pass
            self.remote_health[remote_id] = h
            return h

    def check_all_remotes(self) -> None:
        for r in self.list_remotes():
            self.check_remote_health(r["id"])

    def _install_health_job(self) -> None:
        minutes = int(self.general().get("remote_health_interval_minutes", 15))
        self.scheduler.add_job(self.check_all_remotes, IntervalTrigger(minutes=minutes), id="remote-health", replace_existing=True)

    # ---------------------------------------------------------------- backups
    def resolve_backup_path(self, user_path: str, must_exist: bool = True) -> Path:
        """Confine a user-supplied path to the backup directory."""
        if not user_path or "\x00" in user_path:
            raise ManagerError("Invalid path.")
        root = self.settings.backup_dir.resolve()
        p = Path(user_path)
        if not p.is_absolute():
            p = root / p
        try:
            resolved = p.resolve()
        except OSError as e:
            raise ManagerError(f"Invalid path: {e}") from e
        if resolved != root and root not in resolved.parents:
            raise ManagerError("Path is outside the backup directory.")
        if not archive.is_backup_filename(resolved.name):
            raise ManagerError("Not a backup file.")
        if resolved.parent.parent != root:
            raise ManagerError("Unexpected backup location.")
        if must_exist and not resolved.is_file():
            raise ManagerError("Backup file not found.")
        return resolved

    def scan_backups_if_stale(self, max_age: float = 5.0) -> None:
        """Re-scan the backup directory unless it was scanned within ``max_age`` seconds."""
        if time.time() - self._last_scan > max_age:
            self.scan_backups()

    def scan_backups(self) -> int:
        """Synchronise the backups table with the filesystem (files may be added/removed externally)."""
        with self._scan_lock:
            self._last_scan = time.time()
            return self._scan_backups()

    def _scan_backups(self) -> int:
        root = self.settings.backup_dir
        known = {r["path"]: row_to_dict(r) for r in self.db.query("SELECT * FROM backups")}
        seen: set[str] = set()
        added = packs = 0
        for vdir in sorted(p for p in root.iterdir() if p.is_dir()):
            volume = vdir.name
            for f in sorted(vdir.iterdir()):
                if chunks.is_pack_name(f.name):
                    try:
                        packs += f.stat().st_size
                    except OSError:
                        pass
                    continue
                if not f.is_file() or not archive.is_backup_filename(f.name):
                    continue
                path = str(f)
                seen.add(path)
                try:
                    st = f.stat()
                except OSError:
                    continue
                row = known.get(path)
                if row and row["size"] == st.st_size:
                    continue
                ts, encrypted = archive.parse_backup_filename(f.name)
                meta = archive.read_meta(f) or {}
                created = meta.get("created_at") or (ts.timestamp() if ts else st.st_mtime)
                enc = bool(meta.get("encrypted", encrypted)) or archive.is_encrypted_file(f)
                self.db.execute(
                    "INSERT INTO backups(path, volume, filename, size, sha256, encrypted, created_at, source, meta) VALUES(?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(path) DO UPDATE SET size=excluded.size, encrypted=excluded.encrypted, meta=excluded.meta",
                    (path, volume, f.name, st.st_size, meta.get("sha256"), int(enc), created,
                     meta.get("source", "backup" if meta else "found"), json.dumps(meta) if meta else None))
                added += 1
        for path in set(known) - seen:
            self.db.execute("DELETE FROM backups WHERE path=?", (path,))
            self.db.execute("DELETE FROM uploads WHERE path=?", (path,))
        self._pack_bytes = packs
        return added

    def _clean_partial_files(self) -> None:
        """Leftovers of a run that was killed: unfinished archives, packs and restore test downloads."""
        for f in self.settings.backup_dir.glob("*/*.part"):
            if archive.is_backup_filename(f.name[:-5]) or chunks.is_pack_name(f.name[:-5]):
                f.unlink(missing_ok=True)

    def stored_bytes(self) -> int:
        """Everything the backups occupy locally, including the shared packs of incremental ones."""
        row = self.db.one("SELECT COALESCE(SUM(size),0) AS total FROM backups")
        return int(row["total"]) + self._pack_bytes

    def list_backups(self, volume: str | None = None) -> list[dict]:
        self.scan_backups_if_stale()
        sql = "SELECT * FROM backups" + (" WHERE volume=?" if volume else "") + " ORDER BY volume, created_at DESC"
        rows = rows_to_dicts(self.db.query(sql, (volume,) if volume else ()))
        uploads: dict[str, dict] = {}
        for u in self.db.query("SELECT * FROM uploads"):
            uploads.setdefault(u["path"], {})[u["remote_id"]] = {"status": u["status"], "updated_at": u["updated_at"], "error": u["error"]}
        for r in rows:
            r["encrypted"] = bool(r["encrypted"])
            r["meta"] = json.loads(r["meta"]) if r.get("meta") else {}
            r["uploads"] = uploads.get(r["path"], {})
            r["stored"] = r["size"] + int(r["meta"].get("added_bytes") or 0)   # what this backup added on disk
            r["format"] = "incremental" if archive.is_incremental(r["filename"]) else "full"
            r["meta"].pop("packs", None)
            r["rel_path"] = os.path.relpath(r["path"], self.settings.backup_dir)
        return rows

    def get_backup(self, path: str) -> dict | None:
        p = str(self.resolve_backup_path(path, must_exist=False))
        rows = [b for b in self.list_backups() if b["path"] == p]
        return rows[0] if rows else None

    # -------------------------------------------------------------- volume locks
    def _volume_lock(self, volume: str) -> threading.Lock:
        with self._locks_guard:
            return self._volume_locks.setdefault(volume, threading.Lock())

    def _remote_lock(self, volume: str) -> threading.RLock:
        """Serialises uploads and remote deletions of incremental backups of one volume (they share pack files)."""
        with self._locks_guard:
            return self._remote_locks.setdefault(volume, threading.RLock())

    @contextmanager
    def _locked(self, volumes: list[str], timeout: float = 0):
        """Hold the locks of several volumes (sorted, so two stacks can never deadlock)."""
        held = []
        try:
            for v in sorted(set(volumes)):
                lock = self._volume_lock(v)
                if not (lock.acquire(timeout=timeout) if timeout else lock.acquire(blocking=False)):
                    raise ManagerError(f"Volume '{v}' is busy.")
                held.append(lock)
            yield
        finally:
            for lock in held:
                lock.release()

    # ------------------------------------------------------------------- backup
    METHODS = ("files", "sqlite", "dump")

    def _resolve_backup_options(self, volume: str | None, *, remotes: list[str] | None, encrypt: bool | None,
                                stop_containers: bool | None, notify: bool | None = None, incremental: bool | None = None,
                                method: str | None = None, sched: dict | None = None) -> dict:
        g = self.general()
        if sched is None:
            sched = (self.get_schedule(volume) if volume else None) or {}
        if remotes is None:
            remotes = sched.get("remotes") if sched else [r["id"] for r in self.list_remotes() if r["enabled"]]
        valid_ids = {r["id"] for r in self.list_remotes() if r["enabled"]}
        remotes = [r for r in (remotes or []) if r in valid_ids]
        if encrypt is None:
            encrypt = sched.get("encrypt") if sched.get("encrypt") is not None else g["encrypt_default"]
        encrypt = bool(encrypt) and self.keyring.available
        if stop_containers is None:
            stop_containers = sched.get("stop_containers", g["stop_containers_default"])
        if incremental is None:
            incremental = sched.get("incremental", False)
        if method is None:
            method = sched.get("method") or "files"
        if method not in self.METHODS:
            raise ManagerError("Unknown backup method.")
        return {"remotes": remotes, "encrypt": encrypt, "stop_containers": bool(stop_containers), "incremental": bool(incremental),
                "method": method, "methods": dict(sched.get("methods") or {}),
                "notify": True if notify is None else bool(notify), "compression_level": int(g["compression_level"])}

    def start_backup(self, volumes: list[str], *, remotes: list[str] | None = None, encrypt: bool | None = None,
                     stop_containers: bool | None = None, source: str = "manual", incremental: bool | None = None,
                     method: str | None = None) -> list[Task]:
        names = self.docker.volume_names()
        tasks = []
        for volume in volumes:
            if not valid_volume_name(volume) or volume not in names:
                raise ManagerError(f"Unknown volume: {volume}")
            if self.tasks.active_for_volume(volume):
                raise ManagerError(f"A task for volume '{volume}' is already running.")
        for volume in volumes:
            opts = self._resolve_backup_options(volume, remotes=remotes, encrypt=encrypt, stop_containers=stop_containers,
                                                incremental=incremental, method=method)
            tasks.append(self.tasks.submit("backup", f"Backup {volume}", lambda t, v=volume, o=opts: self._do_backup(t, v, o, source),
                                           volume=volume, meta={"source": source}))
        return tasks

    def _own_id(self) -> str:
        try:
            return self.docker.own_container_id() or ""
        except Exception:  # noqa: BLE001
            return ""

    def _stop_order(self, containers: list[dict]) -> list[dict]:
        """Containers sorted so that whatever depends on another one stops first (compose ``depends_on``)."""
        by_service = {c.get("service"): c for c in containers if c.get("service")}
        done: list[dict] = []
        state: dict[str, int] = {}

        def visit(c: dict) -> None:
            if state.get(c["id"]):
                return
            state[c["id"]] = 1
            for dep in c.get("depends_on") or []:
                if dep in by_service:
                    visit(by_service[dep])
            done.append(c)   # dependencies come first in ``done``

        for c in containers:
            visit(c)
        return done[::-1]

    def _stop_all(self, task: Task, containers: list[dict], stopped: list[dict], what: str) -> None:
        own = self._own_id()
        for c in self._stop_order([c for c in containers if c["status"] == "running" and c["id"] != own]):
            task.add_log(f"Stopping container {c['name']}")
            stopped.append(c)   # before stopping: a stop that timed out may still have gone through
            self._remember_stopped(c, True)
            if not self.docker.stop_container(c["id"]):
                raise ManagerError(f"Could not stop container {c['name']}; {what} aborted.")

    def _start_all(self, task: Task, stopped: list[dict], what: str) -> None:
        """Start again in reverse order. Never raises: every container gets its chance."""
        order, needed = stopped[::-1], {d for c in stopped for d in c.get("depends_on") or []}
        stopped.clear()
        for c in order:
            task.add_log(f"Starting container {c['name']}")
            if not self.docker.start_container(c["id"]):
                self.event("error", "container.start_failed", f"Container {c['name']} did not start after {what}")
                self.notifier.notify("backup_failure", f"Container {c['name']} did not restart",
                                     f"After the {what}, container {c['name']} could not be started. Check it manually.", "error")
                continue
            self._remember_stopped(c, False)
            if c.get("service") in needed and hasattr(self.docker, "wait_healthy"):
                self.docker.wait_healthy(c["id"])

    def _remember_stopped(self, c: dict, stopped: bool) -> None:
        """Written down, so that a crash during a backup does not leave an app switched off."""
        with self._locks_guard:
            cur = {k: v for k, v in (self.db.get_setting("stopped_containers", {}) or {}).items() if k != c["id"]}
            if stopped:
                cur[c["id"]] = c["name"]
            self.db.set_setting("stopped_containers", cur)

    def _journal_restore(self, entries: dict[str, str | None]) -> None:
        """Volumes being overwritten right now and the copy of their previous content."""
        if entries:
            with self._locks_guard:
                cur = {**(self.db.get_setting("restore_journal", {}) or {}), **entries}
                self.db.set_setting("restore_journal", {v: p for v, p in cur.items() if p})

    def _recover_interrupted(self) -> None:
        """Called once at start, after a crash or a restart in the middle of something."""
        items = [(p, v) for v, p in (self.db.get_setting("restore_journal", {}) or {}).items() if os.path.isfile(p)]
        self.db.set_setting("restore_journal", {})
        if not items:
            self._start_left_stopped()
            return
        names = ", ".join(v for _, v in items)
        self.event("error", "restore.interrupted", f"A restore into {names} was interrupted; putting the previous content back")

        def run(task: Task) -> dict:
            try:   # the apps stay off until their data is whole again
                return self._run_restore(task, items, safety=False)
            finally:
                self._start_left_stopped()

        self.tasks.submit("restore", f"Undo interrupted restore of {names}", run, volume=items[0][1] if len(items) == 1 else None)

    def _start_left_stopped(self) -> None:
        """After a crash or restart: start what an interrupted backup or restore had stopped (last stopped first)."""
        for cid, name in reversed(list((self.db.get_setting("stopped_containers", {}) or {}).items())):
            ok = self.docker.start_container(cid)
            self.event("warning" if ok else "error", "container.restarted" if ok else "container.start_failed",
                       f"Container {name} was still stopped by an interrupted backup or restore" + ("; started again" if ok else " and could not be started"))
            if not ok:
                self.notifier.notify("backup_failure", f"Container {name} did not restart", "It was stopped for a backup or restore that was interrupted. Check it manually.", "error")
        self.db.set_setting("stopped_containers", {})

    def _dump_container(self, volume: str, containers: list[dict]) -> dict:
        dbs = [c for c in containers if c.get("engine")]
        if not dbs:
            raise ManagerError(f"No PostgreSQL or MySQL/MariaDB container uses volume '{volume}', so there is nothing to dump.")
        up = [c for c in dbs if c["status"] == "running"]
        if not up:
            raise ManagerError(f"The database container {dbs[0]['name']} must be running for a database dump.")
        return up[0]

    def _write_archive(self, task: Task, volume: str, method: str, containers: list[dict], opts: dict, ts: datetime, folder: Path | None = None):
        kind, stream = "files", None
        if method == "dump":
            c = self._dump_container(volume, containers)
            kind, stream = "dump", dumps.dump_stream(self.docker, c, c["engine"], task.add_log)
        elif method == "sqlite":
            stream = self.docker.sqlite_archive_stream(volume, task.add_log)
        distrust = self.db.get_setting("chunks_distrust", []) or []
        res = archive.write_backup(
            self.docker, self.keyring, volume, folder or self.settings.backup_dir / volume, encrypt=opts["encrypt"],
            compression_level=opts["compression_level"], progress=lambda n: task.set_progress(bytes=n), ts=ts, stream=stream, kind=kind,
            incremental=bool(opts.get("incremental")) and kind == "files", full=volume in distrust)
        if volume in distrust:
            if res.format == "incremental":
                self.db.set_setting("chunks_distrust", [v for v in distrust if v != volume])
        return res

    def _free_ts(self, volumes: list[str]) -> datetime:
        """A timestamp (whole seconds, used as file name) that none of the volumes has a backup for."""
        ts = datetime.now(timezone.utc).replace(microsecond=0)
        while any(next((self.settings.backup_dir / v).glob(ts.strftime(archive.TS_FORMAT) + ".*"), None) for v in volumes):
            ts += timedelta(seconds=1)
        return ts

    def _register(self, res, containers: list[dict], opts: dict, source: str, **extra) -> None:
        """Write the sidecar and the database row of a finished archive."""
        meta_extra = {
            "hostname": self.hostname, "instance": self.instance_name(), "app_version": __version__, "source": source,
            "containers": [{k: c.get(k) for k in ("name", "image", "project", "service", "destination")} for c in containers],
            "key_fingerprint": self.keyring.fingerprint() if opts["encrypt"] else None,
            "kdf_salt": self.keyring.app_salt.hex() if opts["encrypt"] else None,
            "compression": "gzip", **extra,
        }
        archive.write_meta(res, meta_extra)
        self.db.execute(
            "INSERT OR REPLACE INTO backups(path, volume, filename, size, sha256, encrypted, created_at, source, meta) VALUES(?,?,?,?,?,?,?,?,?)",
            (res.path, res.volume, res.filename, res.size, res.sha256, int(res.encrypted), res.created_at, source,
             json.dumps({**res.__dict__, **meta_extra})))

    def _do_backup(self, task: Task, volume: str, opts: dict, source: str) -> dict:
        return self._run_backup(task, [volume], opts, source)[volume]

    def _run_backup(self, task: Task, volumes: list[str], opts: dict, source: str, stack: dict | None = None) -> dict[str, dict]:
        """Back up one volume, or all volumes of a stack at one point in time (all of them or none).

        ``opts["retry"]`` = ``(kind, key, attempt)`` makes a failure queue another try instead of alerting.
        """
        label = f"stack {stack['name']}" if stack else volumes[0]
        ev_volume = None if stack else volumes[0]
        started = time.time()
        stopped: list[dict] = []
        written: list = []
        with self._locked(volumes):
            try:
                with self._backup_slots:
                    mode = ", incremental" if opts.get("incremental") else ""
                    task.add_log(f"Backup of '{label}' started ({source}); encrypt={opts['encrypt']}, remotes={len(opts['remotes'])}{mode}")
                    for v in volumes:
                        self.event("info", "backup.started", f"Backup started for {v}", volume=v, data={"source": source})
                    users = {v: self.docker.containers_using(v) for v in volumes}
                    method = {v: (opts.get("methods") or {}).get(v) or opts.get("method") or "files" for v in volumes}
                    dump_ids = {self._dump_container(v, users[v])["id"] for v in volumes if method[v] == "dump"}
                    if opts["stop_containers"]:
                        want = {c["id"]: c for v in volumes if stack or method[v] == "files" for c in users[v]}
                        if stack and stack.get("project"):
                            want.update({c["id"]: c for c in self.docker.project_containers(stack["project"])})
                        self._stop_all(task, [c for i, c in want.items() if i not in dump_ids], stopped, "backup")
                    ts = self._free_ts(volumes)
                    # dumps first: the database has to be up, everything else is already quiet
                    for v in sorted(volumes, key=lambda v: (method[v] != "dump", v)):
                        task.set_progress(phase="archiving", bytes=0, volume=v)
                        if stack:
                            task.add_log(f"Archiving {v}")
                        written.append(self._write_archive(task, v, method[v], users[v], opts, ts))
                    self._start_all(task, stopped, "backup")
                    extra = {"stack": stack["name"], "set": f"{stack['name']}@{ts.strftime(archive.TS_FORMAT)}", "set_volumes": sorted(volumes)} if stack else {}
                    for res in written:
                        self._register(res, users[res.volume], opts, source, method=method[res.volume], **extra)
                        stored = res.size + res.added_bytes
                        msg = f"Backup for {res.volume} completed: {_fmt_bytes(stored)} ({_fmt_bytes(res.raw_bytes)} raw) in {res.duration:.1f}s"
                        if res.format == "incremental":
                            msg += f", {_fmt_bytes(res.reused_bytes)} unchanged"
                        task.add_log(msg)
                        self.event("success", "backup.completed", msg, volume=res.volume, backup=res.filename,
                                   data={"size": stored, "raw": res.raw_bytes, "encrypted": res.encrypted, "duration": res.duration, "source": source,
                                         **({"stack": stack["name"]} if stack else {})})
                    total = sum(r.size + r.added_bytes for r in written)
                    task.set_progress(phase="done", bytes=total, volume=ev_volume)
                    if opts["notify"]:
                        text = msg if not stack else f"{len(written)} volumes, {_fmt_bytes(total)} in {time.time() - started:.1f}s"
                        self.notifier.notify("backup_success", f"Backup completed: {label}", text, "success")
                    if opts.get("retry"):
                        self._clear_retry(*opts["retry"][:2])
                    self.storage_sample()
            except Exception as e:
                self._start_all(task, stopped, "backup")
                for res in written:   # half a set is worse than none: it would look restorable
                    self._delete_files(Path(res.path))
                msg = f"Backup for {label} failed: {e}"
                if opts.get("retry") and self._queue_retry(*opts["retry"], error=str(e)):
                    due = self._retry_delay(opts["retry"][2] + 1)
                    task.add_log(f"Will try again in {due // 60} min")
                    self.event("warning", "backup.retry", f"{msg}. Trying again in {due // 60} min (attempt {opts['retry'][2] + 2})", volume=ev_volume)
                else:
                    if opts.get("retry"):
                        self._clear_retry(*opts["retry"][:2])
                        if opts["retry"][2]:
                            msg += f" (after {opts['retry'][2] + 1} attempts)"
                    self.event("error", "backup.failed", msg, volume=ev_volume, data={"source": source, "duration": time.time() - started,
                                                                                    **({"stack": stack["name"]} if stack else {})})
                    if opts.get("notify", True):
                        self.notifier.notify("backup_failure", f"Backup failed: {label}", msg, "error")
                raise

        out = {}
        for res in written:
            uploads = {}
            if opts["remotes"]:
                task.set_progress(phase="uploading", volume=res.volume)
                uploads = self._upload_backup(res.path, res.volume, res.filename, opts["remotes"], task)
            out[res.volume] = {"path": res.path, "filename": res.filename, "size": res.size + res.added_bytes, "sha256": res.sha256,
                               "encrypted": res.encrypted, "uploads": uploads}
        return out

    # ------------------------------------------------------------------ retries
    def _retry_delay(self, attempt: int) -> int:
        """Seconds before the given retry (1 = first); waits longer every time, at most 6 hours."""
        return min(6 * 3600, max(1, int(self.general()["retry_delay_minutes"])) * 60 * attempt)

    def _queue_retry(self, kind: str, key: str, attempt: int, *, error: str = "", data: dict | None = None) -> bool:
        """Plan another try after failed attempt number ``attempt`` (0 = the first one). False when used up."""
        if attempt >= int(self.general()["retry_attempts"]):
            return False
        self.db.execute("INSERT OR REPLACE INTO retries(kind, key, attempt, due, error, data) VALUES(?,?,?,?,?,?)",
                        (kind, key, attempt + 1, time.time() + self._retry_delay(attempt + 1), error[:500], json.dumps(data) if data else None))
        return True

    def _clear_retry(self, kind: str, key: str) -> None:
        self.db.execute("DELETE FROM retries WHERE kind=? AND key=?", (kind, key))

    def list_retries(self) -> list[dict]:
        out = rows_to_dicts(self.db.query("SELECT kind, key, attempt, due, error, data FROM retries ORDER BY due"))
        for r in out:
            r["data"] = json.loads(r["data"]) if r["data"] else {}
        return out

    def process_retries(self, now: float | None = None) -> int:
        """Start everything that is due. Kept in the database, so a restart does not lose a retry."""
        n = 0
        for r in self.list_retries():
            if r["due"] > (now or time.time()):
                continue
            kind, key = r["kind"], r["key"]
            if kind == "upload":
                self._clear_retry(kind, key)
                d = r["data"]
                if not os.path.isfile(d["path"]) or not self.get_remote(d["remote_id"]):
                    continue
                self.tasks.submit("upload", f"Retry upload of {os.path.basename(d['path'])} ({d['volume']})",
                                  lambda t, d=d, a=r["attempt"]: self._upload_backup(d["path"], d["volume"], os.path.basename(d["path"]), [d["remote_id"]], t, attempt=a))
            elif kind == "backup":
                if self.tasks.active_for_volume(key):
                    continue
                self._clear_retry(kind, key)
                self._scheduled_backup(key, attempt=r["attempt"])
            elif kind == "stack" and self.stacks:
                if self.stacks.busy(key):
                    continue
                self._clear_retry(kind, key)
                self.stacks.scheduled(key, attempt=r["attempt"])
            n += 1
        return n

    def _retry_uploads_now(self, remote_id: str) -> None:
        """A remote is back: do not wait for the next retry, and give uploads that had given up one more chance."""
        for r in self.list_retries():
            if r["kind"] == "upload" and r["data"].get("remote_id") == remote_id:
                self.db.execute("UPDATE retries SET due=? WHERE kind='upload' AND key=?", (time.time(), r["key"]))
        last = int(self.general()["retry_attempts"])
        for u in self.db.query("SELECT u.path, b.volume FROM uploads u JOIN backups b ON b.path = u.path WHERE u.remote_id=? AND u.status='failed'", (remote_id,)):
            self.db.execute("INSERT OR IGNORE INTO retries(kind, key, attempt, due, error, data) VALUES('upload',?,?,?,'',?)",
                            (f"{u['path']}|{remote_id}", last, time.time(), json.dumps({"path": u["path"], "volume": u["volume"], "remote_id": remote_id})))

    # ------------------------------------------------------------------ uploads
    def _set_upload_status(self, path: str, remote_id: str, status: str, error: str | None = None) -> None:
        self.db.execute(
            "INSERT INTO uploads(path, remote_id, status, updated_at, error) VALUES(?,?,?,?,?) "
            "ON CONFLICT(path, remote_id) DO UPDATE SET status=excluded.status, updated_at=excluded.updated_at, error=excluded.error",
            (path, remote_id, status, time.time(), error))

    def _send(self, remote: Remote, path: str, volume: str, filename: str, progress=None) -> None:
        """Copy one backup to a remote. Incremental: missing packs, then the sidecar, the index last, so a
        backup that is visible on the remote is always complete."""
        meta_path = archive.meta_path_for(path)
        with remote.session():
            if archive.is_incremental(path):
                with self._remote_lock(volume):
                    folder = Path(path).parent
                    packs = archive.required_packs(path, self.keyring)
                    there = {f.name: f.size for f in remote.list_volume(volume)}
                    for name in packs:
                        if there.get(name) != (folder / name).stat().st_size:
                            remote.upload(str(folder / name), volume, name, progress=progress)
                    remote.upload(meta_path, volume, os.path.basename(meta_path))
                    remote.upload(path, volume, filename)
            else:
                remote.upload(path, volume, filename, progress=progress)
                if os.path.isfile(meta_path):
                    remote.upload(meta_path, volume, os.path.basename(meta_path))

    def _upload_backup(self, path: str, volume: str, filename: str, remote_ids: list[str], task: Task | None = None,
                       remote_objs: dict[str, Remote] | None = None, attempt: int = 0) -> dict[str, str]:
        results: dict[str, str] = {}
        for rid in remote_ids:
            r = self.get_remote(rid)
            if not r or not r["enabled"]:
                results[rid] = "skipped"
                continue
            key = f"{path}|{rid}"
            try:
                remote = remote_objs[rid] if remote_objs and rid in remote_objs else self.build_remote(rid)
                if task:
                    task.add_log(f"Uploading {filename} to {r['name']} ({r['type']})")
                    task.set_progress(remote=r["name"], upload_bytes=0, upload_total=None if archive.is_incremental(path) else os.path.getsize(path))
                self._send(remote, path, volume, filename, (lambda n: task.set_progress(upload_bytes=n)) if task else None)
                self._set_upload_status(path, rid, "synced")
                self._clear_retry("upload", key)
                self.event("success", "upload.completed", f"Uploaded {filename} to {r['name']}", volume=volume, remote_id=rid, backup=filename,
                           data={"size": os.path.getsize(path)})
                results[rid] = "synced"
            except Exception as e:  # noqa: BLE001
                results[rid] = "failed"
                if task:
                    task.add_log(f"Upload to {r['name']} failed: {e}")
                if self._queue_retry("upload", key, attempt, error=str(e), data={"path": path, "volume": volume, "remote_id": rid}):
                    mins = self._retry_delay(attempt + 1) // 60
                    self._set_upload_status(path, rid, "retrying", str(e))
                    self.event("warning", "upload.retry", f"Upload of {filename} to {r['name']} failed: {e}. Trying again in {mins} min", volume=volume, remote_id=rid, backup=filename)
                else:
                    self._clear_retry("upload", key)
                    self._set_upload_status(path, rid, "failed", str(e))
                    self.event("error", "upload.failed", f"Upload of {filename} to {r['name']} failed: {e}", volume=volume, remote_id=rid, backup=filename)
                    self.notifier.notify("upload_failure", f"Upload failed: {volume} → {r['name']}", str(e), "error")
        return results

    def start_push(self, path: str, remote_ids: list[str]) -> Task:
        p = self.resolve_backup_path(path)
        volume = p.parent.name
        return self.tasks.submit("upload", f"Upload {p.name} ({volume})",
                                 lambda t: self._upload_backup(str(p), volume, p.name, remote_ids, t), volume=volume)

    def fetch_backup(self, remote: Remote, volume: str, filename: str, folder: Path, *, instance=OWN, progress=None, log=None) -> Path:
        """Download a backup with its sidecar and, for incremental ones, every pack that is not there yet."""
        folder.mkdir(parents=True, exist_ok=True)
        local, meta_name = folder / filename, filename + archive.META_EXT
        with remote.session():
            rsize = remote.size(volume, filename, instance=instance)
            if rsize is None:
                raise ManagerError("File no longer exists on the remote.")
            try:
                if remote.exists(volume, meta_name, instance=instance):
                    remote.download(volume, meta_name, str(folder / meta_name), instance=instance)
            except Exception as e:  # noqa: BLE001
                if log:
                    log(f"Metadata not downloaded: {e}")
            if local.is_file() and local.stat().st_size == rsize:
                if log:
                    log("Local copy already present, skipping download")
            else:
                remote.download(volume, filename, str(local), progress=progress, instance=instance)
                if log:
                    log(f"Downloaded {_fmt_bytes(rsize)}")
            packs = archive.required_packs(local, self.keyring)
            if packs:
                there = {f.name: f.size for f in remote.list_volume(volume, instance=instance)}
                todo = [n for n in packs if not (folder / n).is_file() or (folder / n).stat().st_size != there.get(n)]
                for i, name in enumerate(todo, 1):
                    if name not in there:
                        raise ManagerError(f"Data file {name} of this incremental backup is missing on the remote.")
                    remote.download(volume, name, str(folder / name), progress=progress, instance=instance)
                if log:
                    log(f"Downloaded {len(todo)} of {len(packs)} data file(s)")
        return local

    # ------------------------------------------------------------------ restore
    def start_restore(self, path: str, volume: str, *, safety: bool = True) -> Task:
        p = self.resolve_backup_path(path)
        if not valid_volume_name(volume) or not self.docker.volume_exists(volume):
            raise ManagerError(f"Target volume '{volume}' does not exist.")
        if self.tasks.active_for_volume(volume):
            raise ManagerError(f"A task for volume '{volume}' is already running.")
        return self.tasks.submit("restore", f"Restore {p.name} → {volume}", lambda t: self._do_restore(t, str(p), volume, safety=safety), volume=volume)

    def _do_restore(self, task: Task, path: str, volume: str, *, notify: bool = True, safety: bool = True, verified: bool = False) -> dict:
        res = self._run_restore(task, [(path, volume)], notify=notify, safety=safety, verified=verified)
        return {"volume": volume, "filename": os.path.basename(path), "safety": res["safety"].get(volume)}

    def _run_restore(self, task: Task, items: list[tuple[str, str]], *, notify: bool = True, safety: bool = True, verified: bool = False,
                     stack: dict | None = None) -> dict:
        """Restore one or more backups into volumes.

        Nothing is touched before every backup has been read completely. Then the current content of all
        targets is saved, and if anything goes wrong from there on, that copy is put back.
        """
        volumes = [v for _, v in items]
        label = f"stack {stack['name']}" if stack else f"{os.path.basename(items[0][0])} into {volumes[0]}"
        ev = {"volume": None if stack else volumes[0], "backup": None if stack else os.path.basename(items[0][0])}
        started = time.time()
        stopped: list[dict] = []
        saved: dict[str, Any] = {}
        touched: list[str] = []
        with self._locked(volumes):
            try:
                self.event("warning", "restore.started", f"Restore of {label} started", **ev)
                if notify:
                    self.notifier.notify("restore", f"Restore started: {label}", f"Restoring {label}", "warning")
                kinds: dict[str, str] = {}
                for path, volume in items:
                    if archive.is_encrypted_file(path) and not self.keyring.available:
                        raise ManagerError("This backup is encrypted but no encryption key is configured.")
                    if verified:
                        kinds[volume] = "dump" if self._is_dump(path) else "files"
                        continue
                    task.add_log(f"Checking {os.path.basename(path)} before touching {volume}")
                    task.set_progress(phase="checking backup", bytes=0, total=archive.progress_total(path), volume=volume)
                    check = archive.verify_backup(path, self.keyring, progress=lambda n: task.set_progress(bytes=n))
                    if not check["ok"]:
                        raise ManagerError(f"The backup is not usable: {check['error']}. Nothing was changed.")
                    kinds[volume] = check["kind"]
                users = {v: self.docker.containers_using(v) for v in volumes}
                db = {v: self._dump_container(v, users[v]) for v in volumes if kinds[v] == "dump"}
                want = {c["id"]: c for v in volumes for c in users[v]}
                projects = {c["project"] for c in db.values() if c.get("project")} | ({stack["project"]} if stack and stack.get("project") else set())
                for proj in projects:   # apps of the same stack must not write while their database is replaced
                    want.update({c["id"]: c for c in self.docker.project_containers(proj)})
                keep_up = {c["id"] for c in db.values()}
                self._stop_all(task, [c for i, c in want.items() if i not in keep_up], stopped, "restore")
                if safety:
                    for v in volumes:
                        saved[v] = self._safety_backup(task, v, "dump" if v in db else "files", users[v])
                self._journal_restore({v: str(p) for v, p in saved.items()})
                for path, volume in items:
                    total = archive.progress_total(path)
                    task.set_progress(phase="restoring", bytes=0, total=total, volume=volume)
                    task.add_log(f"Restoring {os.path.basename(path)} into {volume}")
                    touched.append(volume)
                    self._put_back(path, volume, db.get(volume), task, lambda n: task.set_progress(bytes=n))
                msg = f"Restore of {label} completed in {time.time() - started:.1f}s"
                task.add_log(msg)
                self.event("success", "restore.completed", msg, data={"duration": time.time() - started, "safety": {v: p.name for v, p in saved.items()}}, **ev)
                if notify:
                    self.notifier.notify("restore", f"Restore completed: {label}", msg, "success")
                return {"volumes": volumes, "safety": {v: str(p) for v, p in saved.items()}}
            except Exception as e:
                msg = f"Restore of {label} failed: {e}"
                for v in touched:
                    if v not in saved:
                        msg += f" Volume {v} may be incomplete (no safety copy was made)."
                        continue
                    try:
                        task.add_log(f"Putting the previous content of {v} back")
                        self._put_back(str(saved[v]), v, db.get(v), task)
                        msg += f" The previous content of {v} was put back."
                        self.event("warning", "restore.rolled_back", f"Previous content of {v} put back after a failed restore", volume=v)
                    except Exception as e2:  # noqa: BLE001
                        msg += f" Putting the previous content of {v} back failed too ({e2}); it is saved as {saved[v].name}."
                self.event("error", "restore.failed", msg, **ev)
                if notify:
                    self.notifier.notify("restore", f"Restore failed: {label}", msg, "error")
                raise ManagerError(msg) from e
            finally:
                self._journal_restore({v: None for v in saved})
                self._start_all(task, stopped, "restore")

    def _put_back(self, path: str, volume: str, db_container: dict | None, task: Task, progress=None) -> None:
        if db_container is None:
            archive.restore_backup(self.docker, self.keyring, volume, path, clear=True, progress=progress)
        else:
            reader = io.BufferedReader(archive._StreamReader(archive.open_backup_stream(path, self.keyring, progress)), archive.CHUNK)
            dumps.restore_stream(self.docker, db_container, reader, task.add_log)

    def backup_footprint(self, b: dict) -> int:
        """Bytes needed to download a backup completely, shared data files included."""
        folder = Path(b["path"]).parent
        packs = archive.required_packs(b["path"], self.keyring) if os.path.isfile(b["path"]) else []
        return b["size"] + sum((folder / n).stat().st_size for n in packs if (folder / n).is_file())

    def _is_dump(self, path: str) -> bool:
        return (archive.read_meta(path) or {}).get("kind") == "dump" or archive.is_dump(path, self.keyring)

    def _safety_backup(self, task: Task, volume: str, method: str, containers: list[dict]) -> Path:
        """Copy of what is about to be overwritten. Stays local and expires after ``safety_keep_days``."""
        try:
            usage = self.volume_usage(volume, max_age=60)
        except Exception as e:  # noqa: BLE001
            log.warning("Size of %s unknown, saving it without a space check: %s", volume, e)
            usage = None
        free = self.disk_usage().get("free")
        need = int((usage or 0) * self.compression_ratios().get(volume, 1.0)) + 64 * 1024 ** 2
        if usage and free is not None and free < need:
            raise ManagerError(f"Not enough disk space to save the current content of {volume} first ({_fmt_bytes(free)} free, up to {_fmt_bytes(need)} needed). "
                               "Free some space, or restore without a safety copy. Nothing was changed.")
        task.set_progress(phase="saving current content", bytes=0, total=None, volume=volume)
        task.add_log(f"Saving the current content of {volume}")
        opts = {"encrypt": self.keyring.available, "compression_level": 3, "incremental": False}
        res = self._write_archive(task, volume, method, containers, opts, self._free_ts([volume]))
        self._register(res, containers, opts, SAFETY)
        return Path(res.path)

    def expire_safety_copies(self) -> int:
        cutoff = time.time() - int(self.general()["safety_keep_days"]) * 86400
        n = 0
        for b in self.list_backups():
            if b["source"] == SAFETY and b["created_at"] < cutoff:
                self.delete_backup(b["path"])
                n += 1
        return n

    def start_verify(self, path: str) -> Task:
        p = self.resolve_backup_path(path)
        volume = p.parent.name

        def run(task: Task) -> dict:
            task.set_progress(phase="verifying", bytes=0, total=archive.progress_total(p))
            res = archive.verify_backup(p, self.keyring, progress=lambda n: task.set_progress(bytes=n))
            self.record_verify(p, res)
            if not res["ok"]:
                raise ManagerError(res.get("error") or "verification failed")
            return res

        return self.tasks.submit("verify", f"Verify {p.name} ({volume})", run, volume=volume)

    def record_verify(self, p: Path, res: dict) -> None:
        volume = p.parent.name
        row = self.db.one("SELECT meta FROM backups WHERE path=?", (str(p),))
        stored = json.loads(row["meta"]) if row and row["meta"] else {}
        stored.update({"verified_at": time.time(), "verify": res, "files": res.get("files")})
        self.db.execute("UPDATE backups SET meta=? WHERE path=?", (json.dumps(stored), str(p)))
        if res["ok"]:
            self.event("success", "backup.verified", f"Verified {p.name}: {res['files']} files, {_fmt_bytes(res['bytes'])}", volume=volume, backup=p.name, data=res)
            return
        self.event("error", "backup.verify_failed", f"Verification of {p.name} failed: {res.get('error')}", volume=volume, backup=p.name, data=res)
        if archive.is_incremental(p):
            self.distrust_chunks(volume)

    def distrust_chunks(self, volume: str) -> None:
        """Stored chunks of this volume may be damaged: the next incremental backup stores everything anew."""
        cur = self.db.get_setting("chunks_distrust", []) or []
        if volume not in cur:
            self.db.set_setting("chunks_distrust", cur + [volume])

    # ------------------------------------------------------------------- delete
    def _delete_files(self, p: Path) -> int:
        """Remove a local backup, its sidecar and the packs nothing else needs. Caller holds the volume lock
        for incremental backups. Returns the bytes freed."""
        packs: list[str] = []
        try:
            packs = archive.required_packs(p, self.keyring)
        except Exception as e:  # noqa: BLE001
            log.warning("Packs of %s unknown, leaving them in place: %s", p, e)
        freed = p.stat().st_size if p.is_file() else 0
        p.unlink(missing_ok=True)
        Path(archive.meta_path_for(p)).unlink(missing_ok=True)
        self.db.execute("DELETE FROM backups WHERE path=?", (str(p),))
        self.db.execute("DELETE FROM uploads WHERE path=?", (str(p),))
        self.db.execute("DELETE FROM retries WHERE kind='upload' AND substr(key, 1, ?) = ?", (len(str(p)) + 1, f"{p}|"))
        if packs:
            needed: set[str] = set()
            try:
                for other in p.parent.iterdir():
                    if archive.is_incremental(other):
                        needed.update(archive.required_packs(other, self.keyring))
            except Exception as e:  # noqa: BLE001
                log.warning("Not removing data files of %s: another index is unreadable (%s)", p.name, e)
                return freed
            for name in set(packs) - needed:
                f = p.parent / name
                if f.is_file():
                    freed += f.stat().st_size
                    f.unlink()
        return freed

    def _delete_on_remote(self, remote: Remote, volume: str, filename: str) -> None:
        """Remove a backup from a remote, including the packs no other backup there needs."""
        with remote.session():
            if not archive.is_incremental(filename):
                remote.delete(volume, filename)
                remote.delete(volume, filename + archive.META_EXT)
                return

            def packs_of(name: str) -> list[str] | None:
                try:
                    raw = remote.read_small_file(volume, name + archive.META_EXT, limit=32 * 1024 * 1024)
                    packs = json.loads(raw).get("packs") if raw else None
                    return packs if isinstance(packs, list) and all(chunks.is_pack_name(str(n)) for n in packs) else None
                except ValueError:
                    return None

            with self._remote_lock(volume):
                mine = packs_of(filename)
                remote.delete(volume, filename)
                remote.delete(volume, filename + archive.META_EXT)
                if not mine:
                    return
                needed: set[str] = set()
                for f in remote.list_volume(volume):
                    if archive.is_incremental(f.name):
                        other = packs_of(f.name)
                        if other is None:
                            log.warning("Not removing remote data files of %s: sidecar of %s is unreadable", filename, f.name)
                            return
                        needed.update(other)
                for name in set(mine) - needed:
                    remote.delete(volume, name)

    def delete_backup(self, path: str, delete_remote: bool = False) -> dict:
        p = self.resolve_backup_path(path)
        volume = p.parent.name
        remote_results: dict[str, str] = {}
        if archive.is_incremental(p):   # a running backup may be about to reference the same packs
            with self._locked([volume], timeout=5):
                remotes = self._synced_remotes(p) if delete_remote else []
                size = self._delete_files(p)
        else:
            remotes = self._synced_remotes(p) if delete_remote else []
            size = self._delete_files(p)
        for rid in remotes:
            try:
                self._delete_on_remote(self.build_remote(rid), volume, p.name)
                remote_results[rid] = "deleted"
            except Exception as e:  # noqa: BLE001
                remote_results[rid] = f"failed: {e}"
                self.event("warning", "remote.delete_failed", f"Could not delete {p.name} on remote {rid}: {e}", volume=volume, remote_id=rid, backup=p.name)
        self.event("info", "backup.deleted", f"Deleted {p.name} ({_fmt_bytes(size)})", volume=volume, backup=p.name, data={"size": size, "remote": remote_results})
        return {"deleted": str(p), "size": size, "remote": remote_results}

    def _synced_remotes(self, p: Path) -> list[str]:
        return [u["remote_id"] for u in self.db.query("SELECT remote_id FROM uploads WHERE path=? AND status='synced'", (str(p),))]

    # ---------------------------------------------------------------- retention
    def _select(self, stamps: list[float], policy: dict, min_keep: int = 1) -> set[int]:
        return retention.select(stamps, policy, tz=self.settings.timezone, min_keep=min_keep)

    def prune(self, volume: str, *, keep_seconds: int = 0, keep_max: int = 0, dry_run: bool = False,
              delete_remote: bool = False, min_keep: int = 1, policy: dict | None = None) -> dict:
        policy = policy or retention.normalize({"keep_seconds": keep_seconds, "keep_max": keep_max})
        if not retention.is_active(policy):
            return {"deleted": [], "kept": 0, "bytes": 0}
        # members of a stack backup only go together with their set (Stacks.prune)
        backups = [b for b in self.list_backups(volume) if b["source"] != SAFETY and not b["meta"].get("set")]  # newest first
        gone = self._select([b["created_at"] for b in backups], policy, min_keep)
        return self._prune_files([b for i, b in enumerate(backups) if i in gone], len(backups), volume, dry_run=dry_run, delete_remote=delete_remote)

    def _prune_files(self, victims: list[dict], total: int, label: str, *, dry_run: bool, delete_remote: bool, volume: str | None = None) -> dict:
        freed = 0
        deleted = []
        for b in victims:
            size = b["stored"]
            if not dry_run:
                try:
                    size = self.delete_backup(b["path"], delete_remote=delete_remote)["size"]
                except Exception as e:  # noqa: BLE001
                    self.event("error", "prune.failed", f"Could not delete {b['filename']}: {e}", volume=b["volume"], backup=b["filename"])
                    continue
            deleted.append({"path": b["path"], "filename": b["filename"], "volume": b["volume"], "size": size, "created_at": b["created_at"]})
            freed += size
        if deleted and not dry_run:
            msg = f"Pruned {len(deleted)} backup(s) of {label}, freed {_fmt_bytes(freed)}"
            self.event("info", "prune.completed", msg, volume=victims[0]["volume"], data={"count": len(deleted), "bytes": freed, "remote": delete_remote})
            self.notifier.notify("prune", f"Pruned {label}", msg, "info")
            self.storage_sample()
        return {"deleted": deleted, "kept": total - len(deleted), "bytes": freed}

    def _remote_meta(self, remote: Remote, volume: str, filename: str) -> dict:
        """Set, stack and origin of a file on a remote: from the local record, else from its sidecar there."""
        key = (remote.info.id, volume, filename)
        if key not in self._remote_meta_cache:
            row = self.db.one("SELECT meta FROM backups WHERE path=?", (str(self.settings.backup_dir / volume / filename),))
            meta = json.loads(row["meta"]) if row and row["meta"] else None
            if not meta:
                try:
                    raw = remote.read_small_file(volume, filename + archive.META_EXT, limit=32 * 1024 * 1024)
                    meta = json.loads(raw) if raw else {}
                except ValueError:
                    meta = {}
            if len(self._remote_meta_cache) > 20000:
                self._remote_meta_cache.clear()
            self._remote_meta_cache[key] = {k: meta.get(k) for k in ("set", "stack", "set_volumes", "instance")}
        return self._remote_meta_cache[key]

    def prune_remotes(self, volumes: list[str], policy: dict, remote_ids: list[str], *, stack: str | None = None, log=None) -> int:
        """Apply a retention policy to what is stored on the remotes, whether or not it still exists locally.

        With ``stack`` only that stack's sets are looked at, and they go as a whole; without it only backups
        that belong to no set."""
        count = 0
        if not retention.is_active(policy):
            return 0
        own = self.instance_name()
        for rid in remote_ids:
            r = self.get_remote(rid)
            if not r or not r["enabled"]:
                continue
            try:
                remote = self.build_remote(rid)
                with remote.session():
                    groups: dict[str, dict] = {}
                    for v in volumes:
                        for f in remote.list_volume(v):
                            ts = archive.parse_backup_filename(f.name)[0] if archive.is_backup_filename(f.name) else None
                            if ts is None:
                                continue
                            meta = self._remote_meta(remote, v, f.name)
                            if meta["stack"] != stack or (remote.instance is None and meta["instance"] not in (None, own)):
                                continue   # another schedule's backup, or another server sharing this folder
                            g = groups.setdefault(meta["set"] or f.name, {"ts": ts.timestamp(), "files": [], "want": set(meta["set_volumes"] or [v])})
                            g["files"].append((v, f.name))
                    items = sorted(groups.values(), key=lambda g: g["ts"], reverse=True)
                    full = next((i for i, g in enumerate(items) if g["want"] <= {v for v, _ in g["files"]}), None)
                    for i in sorted(self._select([g["ts"] for g in items], policy) - {full}):
                        for v, name in items[i]["files"]:
                            self._delete_on_remote(remote, v, name)
                            path = self.settings.backup_dir / v / name
                            if path.is_file():
                                self._set_upload_status(str(path), rid, "pruned")   # sync must not bring it back
                            count += 1
            except Exception as e:  # noqa: BLE001
                self.event("warning", "remote.prune_failed", f"Could not apply retention on {r['name']}: {e}", remote_id=rid)
                if log:
                    log(f"Retention on {r['name']} failed: {e}")
        if count:
            self.event("info", "prune.remote", f"Removed {count} old backup file(s) of {', '.join(volumes)} from remotes", data={"count": count})
        return count

    def apply_retention(self, task: Task, sched: dict, volumes: list[str], prune_local, *, stack: str | None = None) -> int:
        """Retention after a scheduled run. ``prune_local(policy, delete_remote)`` handles the local side."""
        own_remote = sched.get("remote_retention")
        n = 0
        local = policy_of(sched)
        if retention.is_active(local):
            task.add_log(f"Applying retention: {retention.describe(local)}")
            n = len(prune_local(local, bool(sched["prune_remote"]) and not own_remote)["deleted"])
        if own_remote:
            task.add_log(f"Applying retention on remotes: {retention.describe(own_remote)}")
            self.prune_remotes(volumes, own_remote, sched["remotes"], stack=stack, log=task.add_log)
        return n

    def preview_retention(self, volume: str, policy: dict) -> dict:
        """Which of today's backups a policy would keep (for the schedule dialog)."""
        try:
            pol = retention.normalize(policy)
        except ValueError as e:
            raise ManagerError(str(e)) from e
        backups = [b for b in self.list_backups(volume) if b["source"] != SAFETY and not b["meta"].get("set")]
        gone = self._select([b["created_at"] for b in backups], pol)
        return {"describe": retention.describe(pol), "total": len(backups), "delete": len(gone),
                "bytes": sum(b["stored"] for i, b in enumerate(backups) if i in gone)}

    def save_uploaded_backup(self, volume: str, file_storage) -> dict:
        if not valid_volume_name(volume):
            raise ManagerError("Invalid volume name.")
        filename = os.path.basename(file_storage.filename or "")
        if not archive.is_backup_filename(filename) or "/" in filename or filename.startswith("."):
            raise ManagerError("Only .tar.gz or .tar.gz.enc backup files are accepted.")
        if archive.is_incremental(filename):
            raise ManagerError("This is only the index of an incremental backup. Download the backup in Dockbare instead: that gives a complete .tar.gz.")
        ts, _ = archive.parse_backup_filename(filename)
        if ts is None:
            filename = archive.make_filename(encrypted=filename.endswith(archive.ENC_EXT))
        vdir = self.settings.backup_dir / volume
        vdir.mkdir(parents=True, exist_ok=True)
        dest = vdir / filename
        if dest.exists():
            raise ManagerError(f"'{filename}' already exists for {volume}.")
        tmp = str(dest) + ".part"
        file_storage.save(tmp)
        os.replace(tmp, dest)
        self.scan_backups()
        self.event("info", "backup.uploaded", f"Uploaded {filename} for {volume} via UI", volume=volume, backup=filename)
        return {"path": str(dest), "filename": filename}

    # ------------------------------------------------------------------- sync
    def start_sync(self, remote_ids: list[str] | None = None) -> Task:
        return self.tasks.submit("sync", "Sync backups to remotes", lambda t: self._do_sync(t, remote_ids))

    def _do_sync(self, task: Task | None, remote_ids: list[str] | None = None, notify: bool = True) -> dict:
        self.scan_backups()
        remotes = [r for r in self.list_remotes() if r["enabled"] and (remote_ids is None or r["id"] in remote_ids)]
        backups = self.list_backups()
        summary = {"uploaded": 0, "failed": 0, "already": 0, "remotes": {}}
        for r in remotes:
            rid = r["id"]
            pending = [b for b in backups if b["source"] != SAFETY and b["uploads"].get(rid, {}).get("status") not in ("synced", "pruned")]
            if task:
                task.add_log(f"{r['name']}: {len(pending)} backup(s) to check")
            if not pending:
                summary["remotes"][rid] = {"uploaded": 0, "failed": 0}
                continue
            up = fail = 0
            try:
                remote = self.build_remote(rid)
                with remote.session():
                    for b in pending:
                        if task:
                            task.check_cancel()
                        try:
                            rsize = remote.size(b["volume"], b["filename"])
                        except RemoteError:
                            rsize = None
                        if rsize is not None and rsize == b["size"]:
                            self._set_upload_status(b["path"], rid, "synced")
                            self._clear_retry("upload", f"{b['path']}|{rid}")
                            summary["already"] += 1
                            continue
                        res = self._upload_backup(b["path"], b["volume"], b["filename"], [rid], task, {rid: remote})
                        if res.get(rid) == "synced":
                            up += 1
                        else:
                            fail += 1
            except Exception as e:  # noqa: BLE001
                fail += len(pending)
                self.event("error", "sync.failed", f"Sync to {r['name']} failed: {e}", remote_id=rid)
            summary["uploaded"] += up
            summary["failed"] += fail
            summary["remotes"][rid] = {"uploaded": up, "failed": fail}
        msg = f"Sync finished: {summary['uploaded']} uploaded, {summary['failed']} failed, {summary['already']} already present"
        self.event("warning" if summary["failed"] else "info", "sync.completed", msg, data=summary)
        if notify:
            self.notifier.notify("sync", "Remote sync finished", msg, "warning" if summary["failed"] else "info")
        return summary

    def _install_sync_job(self) -> None:
        g = self.general()
        if g.get("sync_enabled") and int(g.get("sync_interval_minutes", 0)) > 0:
            self.scheduler.add_job(lambda: self._do_sync(None), IntervalTrigger(minutes=int(g["sync_interval_minutes"])),
                                   id="sync", replace_existing=True)
        else:
            try:
                self.scheduler.remove_job("sync")
            except Exception:  # noqa: BLE001
                pass

    # -------------------------------------------------------------- schedules
    SCHEDULE_DEFAULTS = {
        "mode": "interval",  # interval | daily
        "interval_seconds": 86400,
        "time": "03:00",
        "weekdays": [0, 1, 2, 3, 4, 5, 6],
        "keep_seconds": 30 * 86400,
        "keep_max": 0,
        "remotes": [],
        "encrypt": None,
        "stop_containers": True,
        "notify": True,
        "prune_remote": True,
        "enabled": True,
        "method": "files",           # files | sqlite | dump
        "incremental": False,
        "retention": "simple",       # simple (keep_seconds, keep_max) | tiered (the five below)
        "keep_last": 0, "keep_daily": 0, "keep_weekly": 0, "keep_monthly": 0, "keep_yearly": 0,
        "remote_retention": None,    # own policy for the remotes; None = follow the local one (prune_remote)
    }

    def _normalize_schedule(self, volume: str, cfg: dict, existing: dict | None = None) -> dict:
        s = dict(self.SCHEDULE_DEFAULTS)
        if existing:
            s.update(existing)
        for k in self.SCHEDULE_DEFAULTS:
            if k in cfg:
                s[k] = cfg[k]
        s["mode"] = "daily" if s.get("mode") == "daily" else "interval"
        s["interval_seconds"] = int(s.get("interval_seconds") or 0)
        if s["mode"] == "interval" and s["interval_seconds"] < 60:
            raise ManagerError("Interval must be at least 60 seconds.")
        t = str(s.get("time") or "03:00")
        try:
            hh, mm = [int(x) for x in t.split(":")]
            assert 0 <= hh < 24 and 0 <= mm < 60
        except Exception as e:
            raise ManagerError("Time must be HH:MM.") from e
        s["time"] = f"{hh:02d}:{mm:02d}"
        wd = [int(d) for d in (s.get("weekdays") or []) if 0 <= int(d) <= 6]
        s["weekdays"] = sorted(set(wd)) or list(range(7))
        s["keep_seconds"] = max(0, int(s.get("keep_seconds") or 0))
        s["keep_max"] = max(0, int(s.get("keep_max") or 0))
        valid = {r["id"] for r in self.list_remotes()}
        s["remotes"] = [r for r in (s.get("remotes") or []) if r in valid]
        s["encrypt"] = None if s.get("encrypt") is None else bool(s["encrypt"])
        for b in ("stop_containers", "notify", "prune_remote", "enabled", "incremental"):
            s[b] = bool(s.get(b))
        if s.get("method") not in self.METHODS:
            raise ManagerError("Unknown backup method.")
        s["retention"] = "tiered" if s.get("retention") == "tiered" else "simple"
        try:
            pol = retention.normalize(policy_of(s))
            s.update({k: pol[k] for k in retention.FIELDS})
            s["remote_retention"] = retention.normalize(s["remote_retention"]) if isinstance(s.get("remote_retention"), dict) else None
        except (ValueError, TypeError) as e:
            raise ManagerError(str(e)) from e
        return s

    def list_schedules(self) -> list[dict]:
        out = []
        for row in self.db.query("SELECT * FROM schedules ORDER BY volume COLLATE NOCASE"):
            out.append(self._schedule_row(row))
        return out

    def _schedule_row(self, row) -> dict:
        cfg = {**self.SCHEDULE_DEFAULTS, **json.loads(row["config"])}
        cfg["retention_str"] = retention.describe(policy_of(cfg))
        cfg["remote_retention_str"] = retention.describe(cfg["remote_retention"]) if cfg["remote_retention"] else None
        cfg["volume"] = row["volume"]
        cfg["enabled"] = bool(row["enabled"])
        cfg["created_at"] = row["created_at"]
        cfg["updated_at"] = row["updated_at"]
        job = self.scheduler.get_job(f"backup:{row['volume']}") if self.scheduler.running else None
        cfg["next_run"] = job.next_run_time.timestamp() if job and job.next_run_time else None
        cfg["interval_str"] = describe_schedule(cfg)
        return cfg

    def get_schedule(self, volume: str) -> dict | None:
        row = self.db.one("SELECT * FROM schedules WHERE volume=?", (volume,))
        return self._schedule_row(row) if row else None

    def _store_schedule(self, volume: str, cfg: dict) -> None:
        stored = {k: cfg.get(k, v) for k, v in self.SCHEDULE_DEFAULTS.items()}
        now = time.time()
        self.db.execute(
            "INSERT INTO schedules(volume, enabled, config, created_at, updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(volume) DO UPDATE SET enabled=excluded.enabled, config=excluded.config, updated_at=excluded.updated_at",
            (volume, int(stored["enabled"]), json.dumps(stored), now, now))
        self._install_schedule_job(volume, stored)

    def save_schedule(self, volume: str, cfg: dict) -> dict:
        if not valid_volume_name(volume):
            raise ManagerError("Invalid volume name.")
        stack = self.stacks.covering(volume) if self.stacks else None
        if stack:
            raise ManagerError(f"Volume '{volume}' is already backed up by the schedule of stack '{stack}'.")
        existing = self.get_schedule(volume)
        s = self._normalize_schedule(volume, cfg, existing)
        self._store_schedule(volume, s)
        self.event("info", "schedule.saved", f"Schedule for {volume} {'updated' if existing else 'created'}: {describe_schedule(s)}", volume=volume)
        return self.get_schedule(volume)

    def delete_schedule(self, volume: str) -> None:
        if not self.get_schedule(volume):
            raise ManagerError("Schedule not found.")
        self.db.execute("DELETE FROM schedules WHERE volume=?", (volume,))
        try:
            self.scheduler.remove_job(f"backup:{volume}")
        except Exception:  # noqa: BLE001
            pass
        self._clear_retry("backup", volume)
        self.event("info", "schedule.deleted", f"Schedule for {volume} removed", volume=volume)

    def toggle_schedule(self, volume: str, enabled: bool) -> dict:
        s = self.get_schedule(volume)
        if not s:
            raise ManagerError("Schedule not found.")
        s["enabled"] = bool(enabled)
        self._store_schedule(volume, s)
        self.event("info", "schedule.toggled", f"Schedule for {volume} {'resumed' if enabled else 'paused'}", volume=volume)
        return self.get_schedule(volume)

    def trigger_for(self, cfg: dict):
        if cfg.get("mode") == "daily":
            hh, mm = cfg["time"].split(":")
            dow = ",".join(str(d) for d in cfg.get("weekdays", range(7)))
            return CronTrigger(day_of_week=dow, hour=int(hh), minute=int(mm), timezone=self.settings.timezone)
        return IntervalTrigger(seconds=max(60, int(cfg.get("interval_seconds") or 86400)))

    def _install_schedule_job(self, volume: str, cfg: dict) -> None:
        job_id = f"backup:{volume}"
        try:
            self.scheduler.remove_job(job_id)
        except Exception:  # noqa: BLE001
            pass
        if not cfg.get("enabled", True):
            return
        self.scheduler.add_job(self._scheduled_backup, self.trigger_for(cfg), args=[volume], id=job_id, replace_existing=True)

    def _scheduled_backup(self, volume: str, attempt: int = 0) -> None:
        s = self.get_schedule(volume)
        if not s or not s["enabled"]:
            return
        if not self.docker.volume_exists(volume):
            self.event("error", "backup.failed", f"Scheduled backup skipped: volume {volume} no longer exists", volume=volume)
            self.notifier.notify("backup_failure", f"Volume missing: {volume}", "Scheduled backup skipped because the volume does not exist.", "error")
            return
        if self.tasks.active_for_volume(volume):
            self.event("warning", "backup.skipped", f"Scheduled backup skipped: {volume} is busy", volume=volume)
            return
        opts = self._resolve_backup_options(volume, remotes=s["remotes"], encrypt=s["encrypt"],
                                            stop_containers=s["stop_containers"], notify=s["notify"])
        opts["retry"] = ("backup", volume, attempt)

        def run(task: Task) -> dict:
            res = self._do_backup(task, volume, opts, "schedule")
            res["pruned"] = self.apply_retention(task, s, [volume], lambda policy, rem: self.prune(volume, policy=policy, delete_remote=rem))
            return res

        self.tasks.submit("backup", f"Scheduled backup {volume}", run, volume=volume, meta={"source": "schedule"})

    def run_schedule_now(self, volume: str) -> None:
        if not self.get_schedule(volume):
            raise ManagerError("Schedule not found.")
        self._scheduled_backup(volume)

    # --------------------------------------------------------------- overview
    def storage_sample(self) -> dict:
        self.scan_backups()
        total, n = self.stored_bytes(), int(self.db.one("SELECT COUNT(*) AS n FROM backups")["n"])
        self.db.add_storage_sample(total, n)
        return {"total_bytes": total, "backup_count": n}

    def disk_usage(self) -> dict:
        try:
            u = shutil.disk_usage(self.settings.backup_dir)
            return {"total": u.total, "used": u.used, "free": u.free}
        except OSError:
            return {}

    def volume_usage(self, volume: str, max_age: float = 600) -> int | None:
        """Bytes used by the volume's data (du inside a helper container), cached."""
        if not valid_volume_name(volume):
            raise ManagerError("Invalid volume name.")
        hit = self._usage_cache.get(volume)
        if hit and time.time() - hit[0] < max_age:
            return hit[1]
        size = self.docker.volume_usage_bytes(volume)
        self._usage_cache[volume] = (time.time(), size)
        return size

    def compression_ratios(self) -> dict[str, float]:
        """Observed compressed/raw ratio per volume from previous backups."""
        out: dict[str, float] = {}
        agg: dict[str, list[int]] = {}
        for b in self.list_backups():
            raw = (b.get("meta") or {}).get("raw_bytes")
            if raw and b["format"] == "full" and b["meta"].get("kind", "files") == "files":
                a = agg.setdefault(b["volume"], [0, 0])
                a[0] += b["size"]
                a[1] += int(raw)
        for v, (size, raw) in agg.items():
            if raw > 0:
                out[v] = max(0.01, min(1.5, size / raw))
        return out

    def estimate_backups(self, volumes: list[str], measure: bool = True) -> dict:
        """Per volume: data on disk, expected archive size, and the ratio used."""
        ratios = self.compression_ratios()
        known = [r for r in ratios.values()]
        default_ratio = sum(known) / len(known) if known else 0.6
        items = []
        for v in volumes:
            usage = self.volume_usage(v) if measure else (self._usage_cache.get(v) or (None, None))[1]
            ratio = ratios.get(v, default_ratio)
            items.append({"volume": v, "bytes": usage, "ratio": ratio, "estimated": int(usage * ratio) if usage is not None else None, "ratio_source": "history" if v in ratios else "default"})
        return {"items": items, "default_ratio": default_ratio}

    def storage_forecast(self, days: int = 30) -> dict:
        """Projected local usage after `days` of scheduled backups with retention applied."""
        backups = self.list_backups()
        current = self.stored_bytes()
        by_vol: dict[str, list[int]] = {}
        for b in backups:
            by_vol.setdefault(b["volume"], []).append(b["stored"])
        projected = current
        unknown = []
        plans = self.list_schedules() + (self.stacks.as_volume_schedules() if self.stacks else [])
        for sch in plans:
            if not sch["enabled"]:
                continue
            v = sch["volume"]
            sizes = by_vol.get(v)
            if sizes:
                avg = sum(sizes) / len(sizes)
            else:
                hit = self._usage_cache.get(v)
                ratio = self.compression_ratios().get(v, 0.6)
                avg = hit[1] * ratio if hit and hit[1] else None
            if avg is None:
                unknown.append(v)
                continue
            per_day = len(sch.get("weekdays") or range(7)) / 7 if sch["mode"] == "daily" else 86400 / max(60, int(sch["interval_seconds"]))
            keep = retention.expected_count(policy_of(sch), per_day, days)
            # steady state: `keep` archives of this volume instead of what is there now
            projected += avg * keep - sum(sizes or [])
        return {"current": current, "projected": int(max(projected, 0)), "days": days, "unknown": unknown, "disk": self.disk_usage()}

    def volumes_overview(self) -> list[dict]:
        try:
            volumes = self.docker.list_volumes()
        except DockerError as e:
            raise ManagerError(str(e)) from e
        backups = self.list_backups()
        by_vol: dict[str, list[dict]] = {}
        for b in backups:
            by_vol.setdefault(b["volume"], []).append(b)
        schedules = {s["volume"]: s for s in self.list_schedules()}
        in_stack = self.stacks.by_volume() if self.stacks else {}
        active = {t.volume: t.to_dict() for t in self.tasks.list(active_only=True) if t.volume}
        for v in volumes:
            vb = [b for b in by_vol.get(v["name"], []) if b["source"] != SAFETY]
            v["backup_count"] = len(vb)
            v["backup_bytes"] = sum(b["stored"] for b in vb)
            v["stack"] = in_stack.get(v["name"])
            v["engine"] = next((c.get("engine") for c in v["containers"] if c.get("engine")), None)
            v["last_backup"] = vb[0] if vb else None
            v["schedule"] = schedules.get(v["name"])
            v["active_task"] = active.get(v["name"])
        orphan_volumes = [name for name in by_vol if name not in {v["name"] for v in volumes}]
        for name in orphan_volumes:
            vb = by_vol[name]
            volumes.append({"name": name, "missing": True, "containers": [], "backup_count": len(vb),
                            "backup_bytes": sum(b["stored"] for b in vb), "last_backup": vb[0], "schedule": schedules.get(name), "active_task": active.get(name)})
        return volumes

    def overdue_schedules(self, now: float | None = None) -> list[str]:
        """Enabled schedules whose last backup is older than twice their interval."""
        now = now or time.time()
        last: dict[str, float] = {}
        for b in self.list_backups():
            if b["source"] == SAFETY:
                continue
            last[b["volume"]] = max(last.get(b["volume"], 0), b["created_at"])
        out = []
        plans = self.list_schedules() + (self.stacks.as_volume_schedules() if self.stacks else [])
        for s in plans:
            if not s["enabled"]:
                continue
            expected = s["interval_seconds"] if s["mode"] == "interval" else 86400 * (7 if len(s.get("weekdays") or []) < 7 else 1)
            grace = max(expected * 2, 3600)
            ref = last.get(s["volume"]) or s.get("created_at") or now
            if now - ref > grace:
                out.append(s["volume"])
        return out

    # ----------------------------------------------------------------- coverage
    def coverage(self) -> dict:
        """Volumes that running containers use but no active schedule backs up."""
        ignored = set(self.db.get_setting("coverage_ignored", []) or [])
        planned = {s["volume"] for s in self.list_schedules() if s["enabled"]}
        if self.stacks:
            planned |= {s["volume"] for s in self.stacks.as_volume_schedules() if s["enabled"]}
        names = self.docker.volume_names()   # leaves out Dockbare's own volumes
        own = self._own_id()
        open_, skipped, anonymous = [], [], 0
        for name, containers in sorted(self.docker.container_map().items()):
            running = [c for c in containers if c["status"] == "running" and c["id"] != own]
            if name not in names or name in planned or not running:
                continue
            if ANON_VOLUME.match(name):
                anonymous += 1   # its name changes with the container, so a schedule would not follow it
                continue
            item = {"volume": name, "containers": [c["name"] for c in running], "project": next((c["project"] for c in running if c.get("project")), None),
                    "engine": next((c.get("engine") for c in running if c.get("engine")), None)}
            (skipped if name in ignored else open_).append(item)
        return {"unprotected": open_, "ignored": skipped, "anonymous": anonymous}

    def ignore_coverage(self, volume: str, ignored: bool) -> dict:
        if not valid_volume_name(volume):
            raise ManagerError("Invalid volume name.")
        cur = set(self.db.get_setting("coverage_ignored", []) or [])
        cur = cur | {volume} if ignored else cur - {volume}
        self.db.set_setting("coverage_ignored", sorted(cur))
        self.event("info", "settings.saved", f"Volume {volume} {'needs no backup (marked by you)' if ignored else 'is checked for a backup schedule again'}", volume=volume)
        return self.coverage()

    def overview(self) -> dict:
        backups = [b for b in self.list_backups() if b["source"] != SAFETY]
        total = self.stored_bytes()
        encrypted = sum(1 for b in backups if b["encrypted"])
        remotes = self.list_remotes()
        schedules = self.list_schedules()
        stacks = self.stacks.list_schedules() if self.stacks else []
        next_runs = [s["next_run"] for s in schedules + stacks if s.get("next_run")]
        try:
            volume_names = self.docker.volume_names()
            docker_ok = True
        except DockerError:
            volume_names, docker_ok = set(), False
        protected = {b["volume"] for b in backups} & volume_names
        samples = rows_to_dicts(self.db.query("SELECT ts, total_bytes, backup_count FROM storage_samples WHERE ts > ? ORDER BY ts", (time.time() - 30 * 86400,)))
        return {
            "app": {"version": __version__, "hostname": self.hostname, "instance": self.instance_name(), "started_at": self.started_at, "timezone": self.settings.timezone},
            "docker": {"ok": docker_ok, **(self.docker.info() if docker_ok else {})},
            "volumes": {"total": len(volume_names), "protected": len(protected), "scheduled": len({s["volume"] for s in schedules + (self.stacks.as_volume_schedules() if self.stacks else []) if s["enabled"]})},
            "coverage": self.coverage() if docker_ok else None,
            "retries": [{k: r[k] for k in ("kind", "attempt", "due", "error")} | {"name": os.path.basename(r["data"].get("path", "")) or r["key"]} for r in self.list_retries()],
            "restore_tests": self.restore_tests.summary() if self.restore_tests else None,
            "backups": {"count": len(backups), "bytes": total, "encrypted": encrypted},
            "disk": self.disk_usage(),
            "remotes": [{"id": r["id"], "name": r["name"], "type": r["type"], "enabled": r["enabled"], "health": r["health"]} for r in remotes],
            "encryption": {"configured": self.keyring.available, "fingerprint": self.keyring.fingerprint(), "default": self.general()["encrypt_default"]},
            "next_run": min(next_runs) if next_runs else None,
            "tasks": [t.to_dict() for t in self.tasks.list()[:20]],
            "recent_events": self.list_events(limit=12),
            "storage_history": samples,
            "peers": self.peers.summary() if self.peers else [],
            "uptime": self.uptime.summary() if self.uptime else None,
            "security": self.security_warnings(),
            "forecast": self.storage_forecast(),
            "sync": {"enabled": self.general()["sync_enabled"], "interval_minutes": self.general()["sync_interval_minutes"],
                     "next_run": (lambda j: j.next_run_time.timestamp() if j and j.next_run_time else None)(self.scheduler.get_job("sync") if self.scheduler.running else None)},
        }

    def security_warnings(self) -> list[str]:
        out = []
        first = self.db.get_setting("first_start_at")
        if first and time.time() - float(first) < 7 * 86400 and not self.list_remotes() and not self.list_schedules():
            out.append(f"This database was created {time.strftime('%Y-%m-%d %H:%M', time.localtime(float(first)))} and is empty. If you had configuration before, the /data mount changed (a relative ./data in a Portainer git stack is a new empty directory after every update; keep it in the dockbare_data Docker volume or an absolute host path). Restore everything, including 2FA, via Recovery → configuration snapshot.")
        auth = getattr(self, "auth", None)
        if auth is not None and getattr(auth, "weak_password", None):
            out.append(f"Weak admin login: {auth.weak_password}. Set a long random DOCKBARE_ADMIN_PASSWORD.")
        if self.settings.generated_secret:
            out.append("DOCKBARE_SECRET_KEY is auto-generated; put it into .env so sessions and stored passwords survive a reinstall.")
        if not self.keyring.available:
            out.append("No DOCKBARE_ENCRYPTION_KEY: backups and configuration snapshots are stored and uploaded unencrypted.")
        if auth is not None and not getattr(auth, "totp_enabled", False) and self.settings.behind_proxy:
            out.append("Reachable through a proxy without two-factor login. Consider DOCKBARE_TOTP_SECRET (python -m dockbare totp-setup).")
        return out

    def housekeeping(self) -> None:
        try:
            self.scan_backups()
            self.storage_sample()
            self.docker.cleanup_helpers()
            self.expire_safety_copies()
            n = self.db.prune_events(int(self.general().get("events_keep_days", 365)))
            if self.uptime:
                self.uptime.housekeeping()
            if n:
                log.info("Pruned %d old events", n)
            # drop sessions older than max lifetime
            self.db.execute("DELETE FROM sessions WHERE created_at < ?", (time.time() - self.settings.session_max_hours * 3600,))
            self.db.execute("DELETE FROM login_attempts WHERE ts < ?", (time.time() - 30 * 86400,))
        except Exception:  # noqa: BLE001
            log.exception("Housekeeping failed")

    # -------------------------------------------------------------- migration
    def migrate_legacy(self) -> None:
        """Import v2 config (backup_config.json / ftp_sync_status.json in the backup dir)."""
        legacy = self.settings.backup_dir / "backup_config.json"
        if not legacy.is_file() or self.db.get_setting("legacy_migrated"):
            return
        try:
            data = json.loads(legacy.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            log.warning("Legacy config unreadable: %s", e)
            return
        log.info("Migrating legacy v2 configuration from %s", legacy)
        remote_id = None
        ftp = data.get("ftp_settings") or {}
        if ftp.get("host"):
            try:
                r = self.save_remote({
                    "name": f"FTP {ftp['host']}", "type": "ftp", "enabled": True,
                    "config": {"host": ftp.get("host"), "port": ftp.get("port", 21), "username": ftp.get("username", ""),
                               "password": ftp.get("password", ""), "base_path": ftp.get("remote_base_path") or "/backups",
                               "passive": ftp.get("passive", True), "secure": ftp.get("secure", False),
                               "tls_mode": ftp.get("mode", "explicit"), "nat_pasv_fix": ftp.get("nat_pasv_fix", False),
                               "instance_dir": False},
                })
                remote_id = r["id"]
                g = self.general()
                g["sync_enabled"] = bool(ftp.get("sync_enabled"))
                g["sync_interval_minutes"] = max(5, int(ftp.get("sync_interval_minutes") or 60))
                self.db.set_setting("general", g)
            except Exception as e:  # noqa: BLE001
                log.warning("Could not migrate FTP settings: %s", e)
        ntfy = data.get("notification_settings") or {}
        if ntfy.get("topic"):
            self.save_notify_settings({"ntfy": {"enabled": True, "base_url": ntfy.get("base_url", "https://ntfy.sh"), "topic": ntfy["topic"]}})
        for volume, s in (data.get("schedules") or {}).items():
            try:
                interval = int(s.get("interval_days", 0)) * 86400 + int(s.get("interval_hours", 0)) * 3600 + int(s.get("interval_minutes", 0)) * 60 + int(s.get("interval_seconds", 0))
                keep = int(s.get("prune_keep_days", 0)) * 86400 + int(s.get("prune_keep_hours", 0)) * 3600 + int(s.get("prune_keep_minutes", 0)) * 60
                self.save_schedule(volume, {
                    "mode": "interval", "interval_seconds": max(60, interval), "keep_seconds": keep,
                    "remotes": [remote_id] if (remote_id and s.get("ftp_upload_enabled", True)) else [],
                    "notify": bool(s.get("notifications_enabled", True)), "enabled": bool(s.get("enabled", True)),
                    "encrypt": False, "prune_remote": False,
                })
            except Exception as e:  # noqa: BLE001
                log.warning("Could not migrate schedule for %s: %s", volume, e)
        status_file = self.settings.backup_dir / "ftp_sync_status.json"
        if remote_id and status_file.is_file():
            try:
                st = json.loads(status_file.read_text(encoding="utf-8"))
                for path, status in st.items():
                    if status == "synced":
                        self._set_upload_status(path, remote_id, "synced")
            except (OSError, json.JSONDecodeError):
                pass
        self.db.set_setting("legacy_migrated", {"at": time.time(), "from": str(legacy)})
        for f in (legacy, status_file):
            try:
                if f.is_file():
                    f.rename(f.with_suffix(f.suffix + ".migrated"))
            except OSError:
                pass
        self.event("info", "app.migrated", "Imported configuration from Dockbare v2")


def _fmt_bytes(n: float) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def describe_schedule(cfg: dict) -> str:
    if cfg.get("mode") == "daily":
        days = cfg.get("weekdays") or list(range(7))
        names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        if len(days) == 7:
            d = "daily"
        elif days == [0, 1, 2, 3, 4]:
            d = "weekdays"
        else:
            d = ", ".join(names[i] for i in days)
        return f"{d} at {cfg.get('time', '03:00')}"
    secs = int(cfg.get("interval_seconds") or 0)
    parts = []
    for label, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if secs >= size:
            parts.append(f"{secs // size}{label}")
            secs %= size
    return "every " + (" ".join(parts) or "0s")


fmt_bytes = _fmt_bytes
