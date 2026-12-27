"""Stack backups: all volumes of an application, captured at one point in time and restored as one set.

A stack schedule either follows a compose project (``volumes`` = None: whatever named volumes the project
has when the backup runs) or a fixed list of volumes. The whole stack is stopped once, every volume is
archived under the same timestamp, and the stack starts again in dependency order. Each volume still
gets an ordinary backup file of its own; the sidecar's ``set`` field ties them together.
"""
from __future__ import annotations

import json
import logging
import re
import time

from . import retention
from .dockerctl import ANON_VOLUME, DockerError, valid_volume_name
from .manager import SAFETY, Manager, ManagerError, describe_schedule, policy_of
from .tasks import Task

log = logging.getLogger("dockbare.stacks")
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")


class Stacks:
    def __init__(self, manager: Manager):
        self.m = manager
        self._projects: tuple[float, dict] = (0, {})

    # ---------------------------------------------------------------- projects
    def projects(self, max_age: float = 5) -> dict[str, dict]:
        """Compose projects on this host with their named volumes and containers."""
        if self._projects[1] and time.time() - self._projects[0] < max_age:
            return self._projects[1]
        out: dict[str, dict] = {}
        for v in self.m.docker.list_volumes():
            if ANON_VOLUME.match(v["name"]):
                continue
            for project in {v.get("project"), *(c.get("project") for c in v["containers"])} - {None, ""}:
                p = out.setdefault(project, {"volumes": [], "containers": {}, "engines": {}})
                p["volumes"].append(v["name"])
                for c in v["containers"]:
                    p["containers"][c["id"]] = c["name"]
                    if c.get("engine"):
                        p["engines"][v["name"]] = c["engine"]
        self._projects = (time.time(), out)
        return out

    def volumes_of(self, cfg: dict) -> list[str]:
        """Volumes a stack covers right now. Falls back to the last known list without Docker."""
        if cfg["volumes"] is not None:
            return cfg["volumes"]
        try:
            return sorted((self.projects().get(cfg["project"]) or {}).get("volumes") or [])
        except DockerError:
            return cfg.get("last_volumes") or []

    # --------------------------------------------------------------- schedules
    def _row(self, row) -> dict:
        cfg = {**self.m.SCHEDULE_DEFAULTS, **json.loads(row["config"])}
        cfg.update({"name": row["name"], "enabled": bool(row["enabled"]), "created_at": row["created_at"], "updated_at": row["updated_at"]})
        cfg["auto"] = cfg["volumes"] is None
        cfg["resolved"] = self.volumes_of(cfg)
        cfg["retention_str"] = retention.describe(policy_of(cfg))
        cfg["remote_retention_str"] = retention.describe(cfg["remote_retention"]) if cfg["remote_retention"] else None
        cfg["interval_str"] = describe_schedule(cfg)
        sch = self.m.scheduler
        job = sch.get_job(f"stack:{row['name']}") if sch.running else None
        cfg["next_run"] = job.next_run_time.timestamp() if job and job.next_run_time else None
        return cfg

    def list_schedules(self) -> list[dict]:
        return [self._row(r) for r in self.m.db.query("SELECT * FROM stacks ORDER BY name COLLATE NOCASE")]

    def get(self, name: str) -> dict | None:
        row = self.m.db.one("SELECT * FROM stacks WHERE name=?", (name,))
        return self._row(row) if row else None

    def covering(self, volume: str) -> str | None:
        return next((s["name"] for s in self.list_schedules() if volume in s["resolved"]), None)

    def by_volume(self) -> dict[str, dict]:
        return {v: {k: s[k] for k in ("name", "enabled", "next_run", "interval_str")} for s in self.list_schedules() for v in s["resolved"]}

    def as_volume_schedules(self) -> list[dict]:
        """One entry per covered volume, for everything that reasons about single volumes."""
        return [{**s, "volume": v, "method": s["methods"].get(v, "files")} for s in self.list_schedules() for v in s["resolved"]]

    def save(self, name: str, data: dict, *, create: bool = False) -> dict:
        m = self.m
        name = str(name or "").strip()
        if not NAME.match(name):
            raise ManagerError("The stack name may only contain letters, digits, '.', '_' and '-'.")
        old = self.get(name)
        if create and old:
            raise ManagerError(f"Stack '{name}' already has a schedule.")
        cfg = m._normalize_schedule(name, data, old)
        cfg["project"] = (str(data["project"]).strip() or None) if data.get("project") else (old or {}).get("project")
        volumes = data["volumes"] if "volumes" in data else (old or {}).get("volumes")
        if volumes is not None:
            if not isinstance(volumes, list) or not all(isinstance(v, str) and valid_volume_name(v) for v in volumes):
                raise ManagerError("Invalid volume list.")
            volumes = sorted(set(volumes))
            if not volumes:
                raise ManagerError("Choose at least one volume.")
        elif not cfg["project"]:
            raise ManagerError("Choose a compose project or a list of volumes.")
        cfg["volumes"] = volumes
        methods = data.get("methods", (old or {}).get("methods") or {})
        if not isinstance(methods, dict) or any(v not in m.METHODS for v in methods.values()):
            raise ManagerError("Unknown backup method.")
        cfg["methods"] = {str(k): v for k, v in methods.items() if v != "files"}
        covered = self.volumes_of(cfg)
        cfg["last_volumes"] = covered
        for other in self.list_schedules():
            both = sorted(set(other["resolved"]) & set(covered)) if other["name"] != name else []
            if both:
                raise ManagerError(f"Volume '{both[0]}' already belongs to stack '{other['name']}'.")
        own = [v for v in covered if m.get_schedule(v)]
        if own:
            if not data.get("replace_schedules"):
                raise ManagerError(f"These volumes have their own schedule: {', '.join(own)}. Allow replacing them, or they would be backed up twice.")
            for v in own:
                m.delete_schedule(v)
        now = time.time()
        stored = {k: cfg.get(k) for k in (*m.SCHEDULE_DEFAULTS, "project", "volumes", "methods", "last_volumes")}
        m.db.execute(
            "INSERT INTO stacks(name, enabled, config, created_at, updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET enabled=excluded.enabled, config=excluded.config, updated_at=excluded.updated_at",
            (name, int(cfg["enabled"]), json.dumps(stored), now, now))
        self._install(name, cfg)
        m.event("info", "schedule.saved", f"Stack schedule {name} {'updated' if old else 'created'}: {describe_schedule(cfg)}, {len(covered)} volume(s)")
        return self.get(name)

    def delete(self, name: str) -> None:
        if not self.get(name):
            raise ManagerError("Stack schedule not found.")
        self.m.db.execute("DELETE FROM stacks WHERE name=?", (name,))
        self.m._clear_retry("stack", name)
        self._install(name, {"enabled": False})
        self.m.event("info", "schedule.deleted", f"Stack schedule {name} removed")

    def toggle(self, name: str, enabled: bool) -> dict:
        s = self.get(name)
        if not s:
            raise ManagerError("Stack schedule not found.")
        self.m.db.execute("UPDATE stacks SET enabled=?, updated_at=? WHERE name=?", (int(enabled), time.time(), name))
        self._install(name, {**s, "enabled": enabled})
        self.m.event("info", "schedule.toggled", f"Stack schedule {name} {'resumed' if enabled else 'paused'}")
        return self.get(name)

    def forget_remote(self, remote_id: str) -> None:
        for s in self.list_schedules():
            if remote_id in s["remotes"]:
                self.save(s["name"], {"remotes": [r for r in s["remotes"] if r != remote_id]})

    def _install(self, name: str, cfg: dict) -> None:
        job_id = f"stack:{name}"
        try:
            self.m.scheduler.remove_job(job_id)
        except Exception:  # noqa: BLE001
            pass
        if cfg.get("enabled"):
            self.m.scheduler.add_job(self.scheduled, self.m.trigger_for(cfg), args=[name], id=job_id, replace_existing=True)

    def install_jobs(self) -> None:
        for s in self.list_schedules():
            self._install(s["name"], s)

    # ------------------------------------------------------------------ backup
    def busy(self, name: str) -> bool:
        return any(t.meta.get("stack") == name for t in self.m.tasks.list(active_only=True))

    def scheduled(self, name: str, attempt: int = 0) -> None:
        s = self.get(name)
        if not s or not s["enabled"]:
            return
        if self.busy(name):
            self.m.event("warning", "backup.skipped", f"Backup of stack {name} skipped: the previous one is still running")
            return
        self._submit(s, "schedule", attempt)

    def run_now(self, name: str) -> Task:
        s = self.get(name)
        if not s:
            raise ManagerError("Stack schedule not found.")
        if self.busy(name):
            raise ManagerError(f"A task for stack '{name}' is already running.")
        return self._submit(s, "manual", None)

    def _submit(self, s: dict, source: str, attempt: int | None) -> Task:
        m, name = self.m, s["name"]
        opts = m._resolve_backup_options(None, remotes=s["remotes"], encrypt=s["encrypt"], stop_containers=s["stop_containers"], notify=s["notify"], sched=s)
        opts["method"] = "files"
        if attempt is not None:
            opts["retry"] = ("stack", name, attempt)

        def run(task: Task) -> dict:
            self._projects = (0, {})
            volumes = self.volumes_of(s)
            missing = sorted(set(volumes) - m.docker.volume_names())
            if missing or not volumes:
                msg = f"Backup of stack {name} failed: " + (f"volume {', '.join(missing)} no longer exists" if missing else "it has no volumes")
                m.event("error", "backup.failed", msg, data={"stack": name})
                m.notifier.notify("backup_failure", f"Backup failed: stack {name}", msg, "error")
                raise ManagerError(msg)
            res = m._run_backup(task, volumes, opts, source, stack={"name": name, "project": s["project"]})
            out = {"volumes": res, "size": sum(r["size"] for r in res.values())}
            if source == "schedule":
                out["pruned"] = m.apply_retention(task, s, volumes, lambda policy, rem: self.prune(name, policy, delete_remote=rem), stack=name)
            return out

        return m.tasks.submit("stack-backup", f"Backup stack {name}", run, meta={"source": source, "stack": name})

    # -------------------------------------------------------------------- sets
    def sets(self, name: str | None = None) -> list[dict]:
        """Stored stack backups, newest first."""
        out: dict[str, dict] = {}
        for b in self.m.list_backups():
            key = b["meta"].get("set")
            if not key or b["source"] == SAFETY or (name and b["meta"].get("stack") != name):
                continue
            s = out.setdefault(key, {"id": key, "stack": b["meta"].get("stack"), "created_at": b["created_at"], "source": b["source"],
                                     "expected": b["meta"].get("set_volumes") or [], "size": 0, "encrypted": b["encrypted"], "members": []})
            s["size"] += b["stored"]
            s["members"].append(b)
        for s in out.values():
            s["missing"] = sorted(set(s["expected"]) - {b["volume"] for b in s["members"]})
            s["members"].sort(key=lambda b: b["volume"])
        return sorted(out.values(), key=lambda s: s["created_at"], reverse=True)

    def get_set(self, set_id: str) -> dict:
        s = next((s for s in self.sets() if s["id"] == set_id), None)
        if not s:
            raise ManagerError("Stack backup not found.")
        return s

    def prune(self, name: str, policy: dict, *, delete_remote: bool = False, dry_run: bool = False) -> dict:
        """Retention for whole sets. The newest complete one always stays."""
        sets = self.sets(name)
        gone = self.m._select([s["created_at"] for s in sets], policy)
        newest_full = next((i for i, s in enumerate(sets) if not s["missing"]), None)
        victims = [b for i, s in enumerate(sets) if i in gone and i != newest_full for b in s["members"]]
        return self.m._prune_files(victims, sum(len(s["members"]) for s in sets), f"stack {name}", dry_run=dry_run, delete_remote=delete_remote)

    def delete_set(self, set_id: str, *, delete_remote: bool = False) -> dict:
        s = self.get_set(set_id)
        res = [self.m.delete_backup(b["path"], delete_remote=delete_remote) for b in s["members"]]
        return {"deleted": len(res), "size": sum(r["size"] for r in res)}

    def start_restore(self, set_id: str, *, volumes: list[str] | None = None, safety: bool = True, create: bool = False) -> Task:
        m = self.m
        s = self.get_set(set_id)
        members = [b for b in s["members"] if volumes is None or b["volume"] in volumes]
        if not members:
            raise ManagerError("Nothing selected.")
        if s["missing"] and volumes is None:
            raise ManagerError(f"This stack backup is incomplete (missing: {', '.join(s['missing'])}). Select the volumes to restore.")
        absent = [b["volume"] for b in members if not m.docker.volume_exists(b["volume"])]
        if absent and not create:
            raise ManagerError(f"Volume '{absent[0]}' does not exist. Start the stack once, or allow creating missing volumes.")
        if self.busy(s["stack"]) or any(m.tasks.active_for_volume(b["volume"]) for b in members):
            raise ManagerError(f"A task for stack '{s['stack']}' is already running.")
        cfg = self.get(s["stack"])

        def run(task: Task) -> dict:
            for v in absent:
                task.add_log(f"Creating volume {v}")
                m.docker.create_volume(v)
            return m._run_restore(task, [(b["path"], b["volume"]) for b in members], safety=safety,
                                  stack={"name": s["stack"], "project": cfg["project"] if cfg else None})

        return m.tasks.submit("restore", f"Restore stack {s['stack']}", run, meta={"stack": s["stack"]})

    def start_undo(self, name: str, copies: dict[str, str]) -> Task:
        """Put the safety copies of a stack restore back, all volumes in one go."""
        m = self.m
        items = []
        for volume, path in copies.items():
            b = m.get_backup(path)
            if not b or b["source"] != SAFETY or b["volume"] != volume:
                raise ManagerError(f"The safety copy of '{volume}' no longer exists.")
            if not m.docker.volume_exists(volume):
                raise ManagerError(f"Volume '{volume}' does not exist.")
            items.append((b["path"], volume))
        if not items:
            raise ManagerError("Nothing to undo.")
        if self.busy(name) or any(m.tasks.active_for_volume(v) for _, v in items):
            raise ManagerError(f"A task for stack '{name}' is already running.")
        cfg = self.get(name)
        return m.tasks.submit("restore", f"Undo restore of stack {name}",
                              lambda t: m._run_restore(t, items, safety=False, stack={"name": name, "project": cfg["project"] if cfg else None}), meta={"stack": name})
