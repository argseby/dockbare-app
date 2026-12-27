"""Periodic activity reports (daily / weekly / monthly)."""
from __future__ import annotations

import html
import json
import logging
import time
from datetime import datetime, timedelta, timezone

from apscheduler.triggers.cron import CronTrigger

from .dockerctl import ANON_VOLUME
from .db import rows_to_dicts
from .manager import Manager, ManagerError, fmt_bytes

log = logging.getLogger("dockbare.reports")

PERIODS = {"daily": 1, "weekly": 7, "monthly": 30}

DEFAULTS = {
    "daily": {"enabled": False, "time": "07:00"},
    "weekly": {"enabled": False, "weekday": 0, "time": "07:00"},
    "monthly": {"enabled": False, "day": 1, "time": "07:00"},
    "channels": ["ntfy", "email"],
    "only_on_problems": False,
}


class Reports:
    def __init__(self, manager: Manager):
        self.m = manager

    # --------------------------------------------------------------- settings
    def settings(self) -> dict:
        s = json.loads(json.dumps(DEFAULTS))
        stored = self.m.db.get_setting("reports", {}) or {}
        for k in ("daily", "weekly", "monthly"):
            if isinstance(stored.get(k), dict):
                s[k].update(stored[k])
        if isinstance(stored.get("channels"), list):
            s["channels"] = [c for c in stored["channels"] if c in ("ntfy", "email", "webhook")]
        s["only_on_problems"] = bool(stored.get("only_on_problems", False))
        return s

    def save_settings(self, data: dict) -> dict:
        s = self.settings()
        for k in ("daily", "weekly", "monthly"):
            if isinstance(data.get(k), dict):
                s[k].update(data[k])
                s[k]["enabled"] = bool(s[k].get("enabled"))
                s[k]["time"] = _norm_time(s[k].get("time"))
        if "weekday" in s["weekly"]:
            s["weekly"]["weekday"] = min(6, max(0, int(s["weekly"]["weekday"] or 0)))
        if "day" in s["monthly"]:
            s["monthly"]["day"] = min(28, max(1, int(s["monthly"]["day"] or 1)))
        if isinstance(data.get("channels"), list):
            s["channels"] = [c for c in data["channels"] if c in ("ntfy", "email", "webhook")]
        if "only_on_problems" in data:
            s["only_on_problems"] = bool(data["only_on_problems"])
        self.m.db.set_setting("reports", s)
        self.install_jobs()
        self.m.event("info", "settings.saved", "Report settings saved")
        return self.settings()

    def install_jobs(self) -> None:
        s = self.settings()
        sched = self.m.scheduler
        for period in PERIODS:
            job_id = f"report:{period}"
            try:
                sched.remove_job(job_id)
            except Exception:  # noqa: BLE001
                pass
            cfg = s[period]
            if not cfg.get("enabled"):
                continue
            hh, mm = cfg["time"].split(":")
            if period == "daily":
                trig = CronTrigger(hour=int(hh), minute=int(mm), timezone=self.m.settings.timezone)
            elif period == "weekly":
                trig = CronTrigger(day_of_week=int(cfg.get("weekday", 0)), hour=int(hh), minute=int(mm), timezone=self.m.settings.timezone)
            else:
                trig = CronTrigger(day=int(cfg.get("day", 1)), hour=int(hh), minute=int(mm), timezone=self.m.settings.timezone)
            sched.add_job(self.send, trig, args=[period, True], id=job_id, replace_existing=True)

    def next_runs(self) -> dict:
        out = {}
        for period in PERIODS:
            job = self.m.scheduler.get_job(f"report:{period}") if self.m.scheduler.running else None
            out[period] = job.next_run_time.timestamp() if job and job.next_run_time else None
        return out

    # ------------------------------------------------------------------ build
    def build(self, period: str, end_ts: float | None = None) -> dict:
        if period not in PERIODS:
            raise ManagerError("Unknown report period.")
        end = end_ts or time.time()
        start = end - PERIODS[period] * 86400
        db = self.m.db
        events = rows_to_dicts(db.query("SELECT * FROM events WHERE ts >= ? AND ts < ? ORDER BY ts", (start, end)))
        for e in events:
            try:
                e["data"] = json.loads(e["data"]) if e.get("data") else {}
            except json.JSONDecodeError:
                e["data"] = {}

        def of(kind: str) -> list[dict]:
            return [e for e in events if e["kind"] == kind]

        completed = of("backup.completed")
        failed = of("backup.failed")
        uploads_ok = of("upload.completed")
        uploads_failed = of("upload.failed")
        deleted = of("backup.deleted")
        restores = of("restore.completed") + of("restore.failed")
        recoveries = of("recovery.completed")
        verify_failed = of("backup.verify_failed")
        auth_failed = of("auth.login_failed") + of("auth.lockout")
        remote_down = of("remote.unreachable")

        backups_now = self.m.list_backups()
        total_now = self.m.stored_bytes()
        first = db.one("SELECT total_bytes, backup_count FROM storage_samples WHERE ts <= ? ORDER BY ts DESC LIMIT 1", (start,)) \
            or db.one("SELECT total_bytes, backup_count FROM storage_samples WHERE ts >= ? ORDER BY ts ASC LIMIT 1", (start,))
        total_start = int(first["total_bytes"]) if first else total_now

        per_volume: dict[str, dict] = {}
        for b in backups_now:
            pv = per_volume.setdefault(b["volume"], {"volume": b["volume"], "backups_total": 0, "bytes_total": 0, "created": 0, "created_bytes": 0, "failed": 0, "deleted": 0, "last_backup": None})
            pv["backups_total"] += 1
            pv["bytes_total"] += b["stored"]
            if pv["last_backup"] is None or b["created_at"] > pv["last_backup"]:
                pv["last_backup"] = b["created_at"]
        for e in completed:
            pv = per_volume.setdefault(e["volume"], {"volume": e["volume"], "backups_total": 0, "bytes_total": 0, "created": 0, "created_bytes": 0, "failed": 0, "deleted": 0, "last_backup": None})
            pv["created"] += 1
            pv["created_bytes"] += int(e["data"].get("size") or 0)
        for e in failed:
            if not e["volume"]:
                continue   # a whole stack; named in the list of problems
            per_volume.setdefault(e["volume"], {"volume": e["volume"], "backups_total": 0, "bytes_total": 0, "created": 0, "created_bytes": 0, "failed": 0, "deleted": 0, "last_backup": None})["failed"] += 1
        for e in deleted:
            if e.get("volume") in per_volume:
                per_volume[e["volume"]]["deleted"] += 1

        try:
            docker_volumes = self.m.docker.volume_names()
        except Exception:  # noqa: BLE001
            docker_volumes = set()
        try:
            coverage = [v["volume"] for v in self.m.coverage()["unprotected"]]
        except Exception:  # noqa: BLE001
            coverage = []
        tests = of("restore_test.passed") + of("restore_test.failed")
        without_backup = sorted(v for v in docker_volumes if v not in per_volume)
        ignored = set(db.get_setting("coverage_ignored", []) or [])
        without_backup = [v for v in without_backup if v not in ignored]
        unprotected = [v for v in without_backup if not ANON_VOLUME.match(v)]
        stale = self.m.overdue_schedules(end)
        peers = self.m.peers.summary() if self.m.peers else []

        remotes = self.m.list_remotes()
        stats = {
            "period": period, "start": start, "end": end,
            "backups_created": len(completed), "backups_created_bytes": sum(int(e["data"].get("size") or 0) for e in completed),
            "backups_failed": len(failed), "uploads_ok": len(uploads_ok), "uploads_failed": len(uploads_failed),
            "deleted": len(deleted), "deleted_bytes": sum(int(e["data"].get("size") or 0) for e in deleted),
            "restores": len(restores), "recoveries": len(recoveries), "verify_failed": len(verify_failed),
            "auth_failed": len(auth_failed), "remote_down": len(remote_down),
            "storage_now": total_now, "storage_start": total_start, "storage_delta": total_now - total_start,
            "backup_count": len(backups_now), "disk": self.m.disk_usage(),
            "per_volume": sorted(per_volume.values(), key=lambda x: x["volume"].lower()),
            "unprotected": unprotected, "unprotected_anonymous": len(without_backup) - len(unprotected), "stale": stale,
            "no_schedule": coverage, "restore_tests": self._restore_tests(tests),
            "remotes": [{"name": r["name"], "type": r["type"], "enabled": r["enabled"], "ok": (r["health"] or {}).get("ok")} for r in remotes],
            "peers": peers,
            "problems": [e for e in events if e["level"] == "error"][-25:],
            "encryption": {"configured": self.m.keyring.available, "encrypted_backups": sum(1 for b in backups_now if b["encrypted"])},
            "resources": self._resources(start, end),
        }
        stats["reasons"] = _problem_reasons(stats, remote_down, of("remote.reachable"))
        stats["has_problems"] = bool(stats["reasons"])
        subject = f"{period.capitalize()} backup report — {stats['backups_created']} backups, {stats['backups_failed']} failed, {fmt_bytes(total_now)} stored"
        if stats["has_problems"]:
            subject = "⚠ " + subject
        return {"subject": subject, "text": _render_text(stats, self.m.hostname), "html": _render_html(stats, self.m.hostname), "stats": stats}

    def _restore_tests(self, tests: list[dict]) -> dict | None:
        rt = self.m.restore_tests
        if not rt:
            return None
        s = rt.summary()
        if not s["enabled"] and not s["last"]:
            return None
        return {"passed": sum(e["kind"] == "restore_test.passed" for e in tests), "failed": sum(e["kind"] == "restore_test.failed" for e in tests),
                "failing": s["failing"], "never": s["never"], "volumes": s["volumes"], "proven": len(s["proven"]),
                "last_proven": max(s["proven"].values(), default=None), "oldest_proven": min(s["proven"].values(), default=None)}

    def _resources(self, start: float, end: float) -> dict | None:
        mt = getattr(self.m, "metrics", None)
        if not mt or not mt.settings()["enabled"]:
            return None
        try:
            return mt.report(start, end)
        except Exception:  # noqa: BLE001
            log.exception("Resource section of the report failed")
            return None

    # ------------------------------------------------------------------- send
    def send(self, period: str, scheduled: bool = False, channels: list[str] | None = None) -> dict:
        s = self.settings()
        rep = self.build(period)
        chans = channels or s["channels"]
        if scheduled and s.get("only_on_problems") and not rep["stats"]["has_problems"]:
            status = "skipped (no problems)"
            results: dict = {}
        else:
            results = self.m.notifier.notify("report", rep["subject"], rep["text"], "warning" if rep["stats"]["has_problems"] else "info",
                                             html=rep["html"], force=True, channels=chans)
            if not results:
                status = "no channel enabled"
            elif all(v == "ok" for v in results.values()):
                status = "sent"
            else:
                status = "partial: " + ", ".join(f"{k}={v}" for k, v in results.items())
        cur = self.m.db.execute(
            "INSERT INTO reports(period, generated_at, start_ts, end_ts, subject, text, html, channels, status) VALUES(?,?,?,?,?,?,?,?,?)",
            (period, time.time(), rep["stats"]["start"], rep["stats"]["end"], rep["subject"], rep["text"], rep["html"], json.dumps(chans), status))
        self.m.db.execute("DELETE FROM reports WHERE id NOT IN (SELECT id FROM reports ORDER BY id DESC LIMIT 200)")
        self.m.event("info", "report.sent", f"{period.capitalize()} report: {status}", data={"channels": results})
        return {"id": cur.lastrowid, "status": status, "results": results, "subject": rep["subject"]}

    def list(self, limit: int = 50) -> list[dict]:
        rows = rows_to_dicts(self.m.db.query("SELECT id, period, generated_at, start_ts, end_ts, subject, channels, status FROM reports ORDER BY id DESC LIMIT ?", (limit,)))
        for r in rows:
            r["channels"] = json.loads(r["channels"] or "[]")
        return rows

    def get(self, report_id: int) -> dict | None:
        row = self.m.db.one("SELECT * FROM reports WHERE id=?", (report_id,))
        if not row:
            return None
        d = dict(row)
        d["channels"] = json.loads(d["channels"] or "[]")
        return d


def _norm_time(t) -> str:
    try:
        hh, mm = [int(x) for x in str(t or "07:00").split(":")]
        if not (0 <= hh < 24 and 0 <= mm < 60):
            raise ValueError
        return f"{hh:02d}:{mm:02d}"
    except Exception as e:
        raise ManagerError("Time must be HH:MM.") from e


def _fmt_ts(ts: float | None) -> str:
    if not ts:
        return "never"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _problem_reasons(s: dict, remote_down: list[dict], remote_up: list[dict]) -> list[str]:
    """Everything that makes a report a problem report, so the warning always names its cause."""
    out = []
    if s["backups_failed"]:
        out.append(f"{_count(s['backups_failed'], 'backup')} failed")
    if s["uploads_failed"]:
        out.append(f"{_count(s['uploads_failed'], 'upload')} failed")
    if s["verify_failed"]:
        out.append(f"{_count(s['verify_failed'], 'backup verification')} failed")
    rt = s["restore_tests"]
    if rt:
        out += [f"Restore test failed: {f['volume']}: {f['error']}" for f in rt["failing"]]
    if s["stale"]:
        out.append("Overdue schedules: " + ", ".join(s["stale"]))
    for e in remote_down:
        back = next((u["ts"] for u in remote_up if u["remote_id"] == e["remote_id"] and u["ts"] >= e["ts"]), None)
        out.append(f"{_fmt_ts(e['ts'])}: {e['message']}" + (f" (reachable again {_fmt_ts(back)})" if back else ""))
    out += [f"Remote '{r['name']}' is down now" for r in s["remotes"] if r["enabled"] and r["ok"] is False]
    out += [f"Peer '{p['name']}' is down or reports problems" for p in s["peers"] if p["enabled"] and (p["alert_active"] or p["ok"] is False)]
    res = s["resources"]
    if res:
        if res["alerts_fired"]:
            out.append(f"{_count(res['alerts_fired'], 'resource alert')} fired")
        for d in res["disks"]:
            days = d.get("days_to_full")
            if days is not None and days < 7:
                out.append(f"Disk {d['name']} full in ~{days:.0f} days")
    return out


def _restore_test_line(s: dict) -> str:
    rt = s["restore_tests"]
    if not rt:
        return "off (turn them on under Schedules to prove that backups can be restored)"
    out = f"{rt['passed']} passed, {rt['failed']} failed; {rt['proven']} of {rt['volumes']} volumes proven restorable"
    if rt["last_proven"]:
        out += f", last {_fmt_ts(rt['last_proven'])}"
    return out


def _unprotected_line(s: dict) -> str:
    parts = list(s["unprotected"])
    if s["unprotected_anonymous"]:
        parts.append(_count(s["unprotected_anonymous"], "anonymous volume"))
    return ", ".join(parts)


def _render_text(s: dict, host: str) -> str:
    lines = [
        f"Dockbare {s['period']} report for {host}",
        f"Period: {_fmt_ts(s['start'])} → {_fmt_ts(s['end'])}",
        *(["", "⚠ There were problems in this period:"] + [f"  - {r}" for r in s["reasons"]] if s["reasons"] else []),
        "",
        f"Backups created: {s['backups_created']} ({fmt_bytes(s['backups_created_bytes'])})",
        f"Backups failed:  {s['backups_failed']}",
        f"Uploads:         {s['uploads_ok']} ok, {s['uploads_failed']} failed",
        f"Deleted/pruned:  {s['deleted']} ({fmt_bytes(s['deleted_bytes'])})",
        f"Restores:        {s['restores']}   Recoveries: {s['recoveries']}",
        f"Storage:         {fmt_bytes(s['storage_now'])} ({'+' if s['storage_delta'] >= 0 else '-'}{fmt_bytes(abs(s['storage_delta']))} in period), {s['backup_count']} files",
    ]
    lines.append(f"Restore tests:   {_restore_test_line(s)}")
    if s["disk"]:
        lines.append(f"Disk free:       {fmt_bytes(s['disk'].get('free', 0))} of {fmt_bytes(s['disk'].get('total', 0))}")
    lines.append(f"Encryption:      {'on' if s['encryption']['configured'] else 'OFF'} ({s['encryption']['encrypted_backups']} encrypted files)")
    if s["remotes"]:
        lines.append("Remotes:         " + ", ".join(f"{r['name']} ({'ok' if r['ok'] else 'DOWN' if r['ok'] is False else 'n/a'})" for r in s["remotes"]))
    if s.get("peers"):
        lines.append("Peers:           " + ", ".join(f"{p['name']} ({'DOWN' if p['alert_active'] or p['ok'] is False else 'ok' if p['ok'] else 'n/a'})" for p in s["peers"]))
    if s["stale"]:
        lines += ["", "⚠ Overdue schedules: " + ", ".join(s["stale"])]
    if s["no_schedule"]:
        lines += ["", "In use, but no backup schedule: " + ", ".join(s["no_schedule"])]
    if s["unprotected"] or s["unprotected_anonymous"]:
        lines += ["", "Volumes without backups: " + _unprotected_line(s)]
    if s["auth_failed"]:
        lines += ["", f"Security: {s['auth_failed']} failed login attempts / lockouts"]
    lines += ["", "Per volume:"]
    for pv in s["per_volume"]:
        lines.append(f"  {pv['volume']}: {pv['created']} new ({fmt_bytes(pv['created_bytes'])}), {pv['failed']} failed, "
                     f"{pv['backups_total']} total ({fmt_bytes(pv['bytes_total'])}), last {_fmt_ts(pv['last_backup'])}")
    lines += _resources_text(s.get("resources"))
    if s["problems"]:
        lines += ["", "Problems:"]
        for e in s["problems"]:
            lines.append(f"  {_fmt_ts(e['ts'])} {e['message']}")
    return "\n".join(lines)


def _render_html(s: dict, host: str) -> str:
    h = html.escape
    bad = s["has_problems"]
    reasons = "".join(f"<li>{h(r)}</li>" for r in s["reasons"])
    rows = "".join(
        f"<tr><td>{h(pv['volume'])}</td><td align=right>{pv['created']}</td><td align=right>{h(fmt_bytes(pv['created_bytes']))}</td>"
        f"<td align=right style='color:{'#b91c1c' if pv['failed'] else 'inherit'}'>{pv['failed']}</td><td align=right>{pv['backups_total']}</td>"
        f"<td align=right>{h(fmt_bytes(pv['bytes_total']))}</td><td>{h(_fmt_ts(pv['last_backup']))}</td></tr>"
        for pv in s["per_volume"])
    stat = lambda label, val, color=None: (  # noqa: E731
        f"<td style='padding:10px 14px;border:1px solid #e5e7eb;border-radius:8px'><div style='font-size:12px;color:#6b7280'>{h(label)}</div>"
        f"<div style='font-size:20px;font-weight:600;color:{color or '#111827'}'>{h(str(val))}</div></td>")
    problems = "".join(f"<li>{h(_fmt_ts(e['ts']))} — {h(e['message'])}</li>" for e in s["problems"])
    remotes = ", ".join(f"{h(r['name'])} <b style='color:{'#15803d' if r['ok'] else '#b91c1c' if r['ok'] is False else '#6b7280'}'>{'ok' if r['ok'] else 'down' if r['ok'] is False else 'n/a'}</b>" for r in s["remotes"]) or "none configured"
    delta = ("+" if s["storage_delta"] >= 0 else "−") + fmt_bytes(abs(s["storage_delta"]))
    return f"""<!doctype html><html><body style="font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#111827;max-width:760px;margin:0 auto;padding:20px">
<h2 style="margin:0 0 4px">Dockbare {h(s['period'])} report</h2>
<div style="color:#6b7280;font-size:13px">{h(host)} · {h(_fmt_ts(s['start']))} → {h(_fmt_ts(s['end']))}</div>
{f"<div style='background:#fef2f2;border:1px solid #fecaca;color:#991b1b;padding:10px;border-radius:8px'>There were problems in this period:<ul style='margin:6px 0 0;padding-left:20px'>{reasons}</ul></div>" if bad else "<p style='background:#f0fdf4;border:1px solid #bbf7d0;color:#166534;padding:10px;border-radius:8px'>All good: no failures in this period.</p>"}
<table cellspacing="8"><tr>{stat('Backups created', s['backups_created'])}{stat('Failed', s['backups_failed'], '#b91c1c' if s['backups_failed'] else None)}{stat('Uploads ok / failed', f"{s['uploads_ok']} / {s['uploads_failed']}")}{stat('Pruned', f"{s['deleted']} ({fmt_bytes(s['deleted_bytes'])})")}</tr>
<tr>{stat('Storage used', fmt_bytes(s['storage_now']))}{stat('Change', delta)}{stat('Backup files', s['backup_count'])}{stat('Encrypted files', s['encryption']['encrypted_backups'])}</tr></table>
<p style="font-size:13px"><b>Remotes:</b> {remotes}<br>{('<b>Peers:</b> ' + ', '.join(f"{h(p['name'])} <b style='color:{'#b91c1c' if p['alert_active'] or p['ok'] is False else '#15803d' if p['ok'] else '#6b7280'}'>{'down' if p['alert_active'] or p['ok'] is False else 'ok' if p['ok'] else 'n/a'}</b>" for p in s['peers']) + '<br>') if s.get('peers') else ''}<b>Encryption:</b> {'enabled' if s['encryption']['configured'] else '<span style=color:#b91c1c>disabled</span>'}
{('<br><b>Disk free:</b> ' + h(fmt_bytes(s['disk'].get('free', 0))) + ' of ' + h(fmt_bytes(s['disk'].get('total', 0)))) if s['disk'] else ''}
{('<br><b style=color:#b45309>Overdue schedules:</b> ' + h(', '.join(s['stale']))) if s['stale'] else ''}
{('<br><b style=color:#b45309>In use, but no backup schedule:</b> ' + h(', '.join(s['no_schedule']))) if s['no_schedule'] else ''}
<br><b>Restore tests:</b> {h(_restore_test_line(s))}
{('<br><b>Volumes without backups:</b> ' + h(_unprotected_line(s))) if s['unprotected'] or s['unprotected_anonymous'] else ''}
{('<br><b style=color:#b91c1c>Security:</b> ' + str(s['auth_failed']) + ' failed logins / lockouts') if s['auth_failed'] else ''}</p>
<h3 style="font-size:15px;margin:18px 0 6px">Per volume</h3>
<table style="border-collapse:collapse;width:100%;font-size:13px"><thead><tr style="background:#f3f4f6"><th align=left>Volume</th><th>New</th><th>New size</th><th>Failed</th><th>Total</th><th>Total size</th><th align=left>Last backup</th></tr></thead>
<tbody>{rows or '<tr><td colspan=7>No backups</td></tr>'}</tbody></table>
{_resources_html(s.get("resources"))}
{('<h3 style="font-size:15px;margin:18px 0 6px">Problems</h3><ul style="font-size:13px">' + problems + '</ul>') if problems else ''}
<p style="color:#9ca3af;font-size:11px;margin-top:24px">Sent by Dockbare</p></body></html>"""


def _disk_line(d: dict) -> str:
    fc = ""
    if d.get("days_to_full") is not None:
        fc = f", full in ~{d['days_to_full']:.0f} days"
    elif d.get("growth_per_day") is not None:
        fc = ", not growing" if d["growth_per_day"] <= 0 else ""
    grow = f", {'+' if (d.get('growth_per_day') or 0) >= 0 else '-'}{fmt_bytes(abs(d['growth_per_day']))}/day" if d.get("growth_per_day") else ""
    return f"{d['name']}: {d.get('pct') or 0:.0f}% used ({fmt_bytes(d['used'])} of {fmt_bytes(d['total'])}){grow}{fc}"


def _resources_text(r: dict | None) -> list[str]:
    if not r:
        return []
    lines = ["", "Resources:"]
    h = r.get("host")
    if h:
        lines.append(f"  Host CPU:    {h['cpu']:.0f}% average, {h['cpu_max']:.0f}% peak")
        lines.append(f"  Host memory: {h['mem']:.0f}% average, {h['mem_max']:.0f}% peak" + (f"   Temperature peak: {h['temp_max']:.0f} °C" if h.get("temp_max") else ""))
    for d in r.get("disks") or []:
        lines.append("  Disk " + _disk_line(d))
    if r.get("top_cpu"):
        lines.append("  Top CPU:     " + ", ".join(f"{c['name']} {c['cpu']:.0f}% (peak {c['cpu_max']:.0f}%)" for c in r["top_cpu"]))
    if r.get("top_mem"):
        lines.append("  Top memory:  " + ", ".join(f"{c['name']} {fmt_bytes(c['mem'])} (peak {fmt_bytes(c['mem_max'])})" for c in r["top_mem"]))
    lines.append(f"  Alerts fired: {r.get('alerts_fired', 0)}")
    for a in r.get("alerts") or []:
        lines.append(f"    {_fmt_ts(a['ts'])} {a['message']}")
    return lines


def _resources_html(r: dict | None) -> str:
    if not r:
        return ""
    h = html.escape
    host = r.get("host")
    rows = []
    if host:
        rows.append(f"<b>Host CPU:</b> {host['cpu']:.0f}% average, {host['cpu_max']:.0f}% peak<br>"
                    f"<b>Host memory:</b> {host['mem']:.0f}% average, {host['mem_max']:.0f}% peak"
                    + (f"<br><b>Temperature peak:</b> {host['temp_max']:.0f} °C" if host.get("temp_max") else ""))
    for d in r.get("disks") or []:
        warn = (d.get("days_to_full") or 1e9) < 7 or (d.get("pct") or 0) >= 90
        rows.append(f"<b>Disk</b> <span style='color:{'#b91c1c' if warn else 'inherit'}'>{h(_disk_line(d))}</span>")
    if r.get("top_cpu"):
        rows.append("<b>Top CPU:</b> " + h(", ".join(f"{c['name']} {c['cpu']:.0f}% (peak {c['cpu_max']:.0f}%)" for c in r["top_cpu"])))
    if r.get("top_mem"):
        rows.append("<b>Top memory:</b> " + h(", ".join(f"{c['name']} {fmt_bytes(c['mem'])} (peak {fmt_bytes(c['mem_max'])})" for c in r["top_mem"])))
    n = r.get("alerts_fired", 0)
    rows.append(f"<b>Alerts fired:</b> <span style='color:{'#b91c1c' if n else 'inherit'}'>{n}</span>")
    alerts = "".join(f"<li>{h(_fmt_ts(a['ts']))} — {h(a['message'])}</li>" for a in r.get("alerts") or [])
    return ('<h3 style="font-size:15px;margin:18px 0 6px">Resources</h3><p style="font-size:13px">' + "<br>".join(rows) + "</p>"
            + (f'<ul style="font-size:13px">{alerts}</ul>' if alerts else ""))
