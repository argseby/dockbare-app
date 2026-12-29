"""Reports to Muffin, a client portal: how services are doing and what maintenance is planned.

Once a minute the state of every service and external check goes to one address, signed with a
shared secret. Dockbare only sends, so nothing has to be opened up for it. Muffin decides which
client sees which service. Configured with DOCKBARE_MUFFIN_URL and DOCKBARE_MUFFIN_SECRET.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
import time
import uuid

import requests

from .manager import Manager
from .uptime import CHECK_PREFIX

log = logging.getLogger("dockbare.muffin")

INTERVAL = 60
DAYS = 30
FAILURES_BEFORE_EVENT = 5  # a short hiccup is not worth an entry in the log
MAINTENANCE_KEEP = 7 * 86400  # finished windows are repeated this long, in case Muffin missed them


class Muffin:
    def __init__(self, manager: Manager):
        self.m = manager
        self.url = (manager.settings.muffin_url or "").strip()
        self.secret = manager.settings.muffin_secret or ""
        self._stop = threading.Event()
        self._failures = 0
        self.hosting = None  # set by the app, once there is one

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.secret)

    def start(self, background: bool = True) -> None:
        if self.url and not self.secret:
            log.error("DOCKBARE_MUFFIN_URL is set without DOCKBARE_MUFFIN_SECRET. Nothing is sent to Muffin.")
        if self.enabled and background:
            threading.Thread(target=self._loop, name="dockbare-muffin", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        # The first poll and the first checks need a moment.
        self._stop.wait(20)
        while not self._stop.is_set():
            try:
                self.send()
            except Exception:  # noqa: BLE001
                log.exception("Report to Muffin failed")
            self._stop.wait(INTERVAL)

    def _instance_id(self) -> str:
        """Stays the same when the instance is renamed, so links in Muffin do not break."""
        iid = self.m.db.get_setting("muffin_instance_id")
        if not iid:
            iid = uuid.uuid4().hex
            self.m.db.set_setting("muffin_instance_id", iid)
        return iid

    # ------------------------------------------------------------- report
    def report(self, now: float | None = None) -> dict:
        now = now or time.time()
        up = self.m.uptime
        checks = {c["id"]: c for c in up.checks()}
        services = up.services()
        targets = [(f"service:{s['id']}", s["name"], s["members"], s["down_if_any"]) for s in services]
        grouped = {k for s in services for k in s["members"]}
        targets += [(CHECK_PREFIX + cid, c["name"], [CHECK_PREFIX + cid], True)
                    for cid, c in checks.items() if c["enabled"] and CHECK_PREFIX + cid not in grouped]
        last_backup = self._last_backups()
        # Websites from Muffin are reported by their external check, which has no volumes.
        hosted = self.hosting.last_backups() if self.hosting and self.hosting.enabled else {}
        windows = [a for a in up.announcements(public_only=True, limit=400)
                   if a["type"] == "maintenance" and a["ends_at"] >= now - MAINTENANCE_KEEP]
        covered: dict[int, list[str]] = {a["id"]: [] for a in windows}
        items = []
        for key, name, members, any_down in targets:
            items.append({"key": key, "name": name, **self._state(members, any_down, checks), **self._history(members, any_down, now),
                          "last_backup": self._oldest({**last_backup, **hosted}, members)})
            for a in windows:
                if any(up._covers(a, m) for m in members):
                    covered[a["id"]].append(key)
        return {"v": 1, "instance": self._instance_id(), "name": self.m.instance_name(), "sent_at": now, "services": items,
                "maintenance": [{**{k: a[k] for k in ("id", "title", "message", "status", "starts_at", "ends_at")}, "services": covered[a["id"]]}
                                for a in windows if covered[a["id"]]],
                "hosting": self.hosting.report() if self.hosting else None}

    def _state(self, members: list[str], any_down: bool, checks: dict[str, dict]) -> dict:
        up = self.m.uptime

        def is_known(s: dict) -> bool:
            if s["check"] or s["incident"]:
                return s["known"]
            # A container that was stopped cleanly is no outage here, but a client must not read "online".
            # Without Docker, the last known state says nothing.
            return s["known"] and not up.last_error and up.snapshot[s["key"]].get("state") == "running"

        known = [s for s in (up._member_state(m, checks) for m in members) if is_known(s)]
        down = [s["incident"] for s in known if s["incident"]]
        if down:
            status = "down" if any_down or len(down) == len(known) else "degraded"
        else:
            status = "up" if known else "unknown"
        return {"status": status, "since": min((i["started_at"] for i in down), default=None)}

    def _history(self, members: list[str], any_down: bool, now: float) -> dict:
        """Availability of the last 30 days, or since monitoring began. Days before that are None."""
        up = self.m.uptime
        seen = up._first_seen(members)
        if not seen:
            return {"uptime": None, "days": [None] * DAYS}
        first = min(seen.values())
        start = int(now // 86400) * 86400 - (DAYS - 1) * 86400
        spans = up._merged_spans([m for m in members if m in seen], start, now, require_all=not any_down)
        a = max(first, start)
        down = sum(max(0.0, min(e, now) - max(s, a)) for s, e, _ in spans)
        pct = 100.0 * (1 - down / (now - a)) if now > a else None
        return {"uptime": None if pct is None else round(max(0.0, pct), 4),
                "days": [d["pct"] for d in up._history_from(spans, first, DAYS, now)]}

    def _last_backups(self) -> dict[str, float]:
        """Container -> when all of its volumes that get backups were last saved."""
        latest: dict[str, float] = {}
        for b in self.m.list_backups():
            latest[b["volume"]] = max(latest.get(b["volume"], 0), b["created_at"])
        out: dict[str, float] = {}
        if not latest:
            return out
        try:
            users = self.m.docker.container_map()
        except Exception as e:  # noqa: BLE001
            log.debug("No volumes for the report: %s", e)
            return out
        for volume, at in latest.items():
            for c in users.get(volume, []):
                out[c["name"]] = min(out.get(c["name"], at), at)
        return out

    @staticmethod
    def _oldest(last_backup: dict[str, float], members: list[str]) -> float | None:
        return min((last_backup[m] for m in members if m in last_backup), default=None)

    # --------------------------------------------------------------- send
    def post(self, message: dict) -> requests.Response:
        body = json.dumps(message, separators=(",", ":")).encode("utf-8")
        stamp = str(int(time.time()))
        signature = hmac.new(self.secret.encode("utf-8"), stamp.encode("ascii") + b"." + body, hashlib.sha256).hexdigest()
        return requests.post(self.url, data=body, timeout=20, allow_redirects=False,
                             headers={"Content-Type": "application/json", "X-Dockbare-Signature": f"t={stamp},v1={signature}"})

    def send(self) -> bool:
        if not self.enabled:
            return False
        try:
            r = self.post(self.report())
            error = None if r.status_code == 200 else f"HTTP {r.status_code}"
        except requests.RequestException as e:
            error = e.__class__.__name__
        if error:
            self._failures += 1
            log.warning("Muffin did not take the report: %s", error)
            if self._failures == FAILURES_BEFORE_EVENT:
                self.m.event("warning", "muffin.failed", f"Muffin has not taken a report for {self._failures} minutes: {error}")
            return False
        if self._failures >= FAILURES_BEFORE_EVENT:
            self.m.event("success", "muffin.recovered", "Muffin takes reports again")
        self._failures = 0
        return True
