"""Safe restore, retries, restore tests, coverage, stacks, retention, incremental backups, dumps, S3."""
import hashlib
import io
import json
import os
import random
import shutil
import tarfile
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

import pytest
from docker.errors import DockerException, NotFound

from dockbare import archive, chunks, crypto, dumps, retention
from dockbare.dockerctl import DockerCtl, HELPER_LABEL, HELPER_OWNER, detect_engine
from dockbare.manager import ManagerError
from dockbare.remotes import RemoteError, RemoteInfo
from dockbare.remotes.base import Remote
from dockbare.remotes.s3 import S3Remote, sign

from conftest import container, make_tar, wait_task


# ------------------------------------------------------------------- helpers
class DirRemote(Remote):
    """A remote that is a local folder. ``broken`` makes every connection fail."""

    type = "ftp"

    def __init__(self, info, root, state):
        super().__init__(info)
        self.root, self.state = Path(root), state

    def _p(self, path):
        return self.root / path.strip("/")

    def _open(self):
        if self.state.get("broken"):
            raise RemoteError("connection refused")
        return object()

    def _test(self):
        return "ok"

    def _ensure_dir(self, path):
        self._p(path).mkdir(parents=True, exist_ok=True)

    def _upload(self, local, remote, progress):
        self.state.setdefault("uploads", []).append(os.path.basename(remote))
        shutil.copyfile(local, self._p(remote))

    def _download(self, remote, local, progress):
        self.state.setdefault("downloads", []).append(os.path.basename(remote))
        shutil.copyfile(self._p(remote), local)

    def _delete(self, remote):
        if not self._p(remote).exists():
            return False
        self._p(remote).unlink()
        return True

    def _size(self, remote):
        return self._p(remote).stat().st_size if self._p(remote).exists() else None

    def _listdir(self, path):
        d = self._p(path)
        return [(f.name, f.is_dir(), None if f.is_dir() else f.stat().st_size) for f in d.iterdir()] if d.is_dir() else []

    def _read_small(self, remote, limit):
        p = self._p(remote)
        return p.read_bytes() if p.exists() and p.stat().st_size <= limit else None


@pytest.fixture
def m(app):
    return app.extensions["dockbare"].manager


@pytest.fixture
def stacks(app):
    return app.extensions["dockbare"].stacks


@pytest.fixture
def remote(m, tmp_path):
    """A working remote; returns (id, folder with this instance's files, switches)."""
    state = {}
    r = m.save_remote({"name": "Dir", "type": "ftp", "enabled": True, "config": {"host": "x", "username": "u", "password": "p", "base_path": "/b"}})
    orig = m.build_remote

    def build(rid):
        real = orig(rid)
        return DirRemote(real.info, tmp_path / "remote" / rid, state)

    m.build_remote = build
    return r["id"], tmp_path / "remote" / r["id"] / "b" / m.instance_name(), state


def finish(task, ok=True):
    end = time.time() + 20
    while task.status in ("queued", "running") and time.time() < end:
        time.sleep(0.02)
    assert (task.status == "success") == ok, (task.status, task.error)
    return task


def backup(m, volume="vol1", ok=True, **kw):
    kw.setdefault("remotes", [])
    return finish(m.start_backup([volume], **kw)[0], ok).result


def kinds(m, kind):
    return [e for e in m.list_events(limit=500) if e["kind"] == kind]


def notes(m, monkeypatch):
    out = []
    monkeypatch.setattr(m.notifier, "notify", lambda ev, title, msg, level="info", **k: out.append((ev, title, msg)) or {})
    return out


def big_tar(seed=0, changed=()):
    """Some small files, plus one 5 MiB file; ``changed`` blocks of it differ."""
    rnd = random.Random(seed)
    big = bytearray(rnd.randbytes(5 * 1024 * 1024))
    for block in changed:
        big[block * 1024 * 1024 + 10] ^= 0xFF
    files = {f"./small/{i:03d}.txt": rnd.randbytes(3000) for i in range(100)}
    return make_tar({**files, "./big.db": bytes(big)})


# --------------------------------------------------------------- safe restore
def test_restore_saves_current_content_and_can_be_undone(m, fake_docker):
    old = backup(m)
    now = fake_docker.tars["vol1"] = make_tar({"./new.txt": b"today"})
    res = finish(m.start_restore(old["path"], "vol1")).result
    assert fake_docker.restored["vol1"] == fake_docker.tar
    safety = next(b for b in m.list_backups("vol1") if b["source"] == "safety")
    assert res["safety"] == safety["path"]
    finish(m.start_restore(safety["path"], "vol1"))   # undo
    assert fake_docker.restored["vol1"] == now


def test_damaged_backup_is_refused_before_anything_is_touched(m, fake_docker):
    fake_docker.containers = [container("web", volumes=["vol1"])]
    b = backup(m, stop_containers=False)
    data = bytearray(Path(b["path"]).read_bytes())
    data[-3] ^= 1   # the very last chunk: only noticed when the file is read to its end
    Path(b["path"]).write_bytes(data)
    fake_docker.calls.clear()
    t = finish(m.start_restore(b["path"], "vol1"), ok=False)
    assert "Nothing was changed" in t.error
    assert fake_docker.calls == [] and fake_docker.cleared == []
    assert not [x for x in m.list_backups("vol1") if x["source"] == "safety"]


def test_plain_backup_cut_short_does_not_verify(m, tmp_path):
    b = backup(m, encrypt=False)
    p = Path(b["path"])
    p.write_bytes(p.read_bytes()[:-6])   # only the gzip trailer is damaged
    assert archive.verify_backup(p, m.keyring)["ok"] is False


def test_failed_restore_puts_previous_content_back(m, fake_docker):
    fake_docker.containers = [container("web", volumes=["vol1"])]
    old = backup(m)
    now = fake_docker.tars["vol1"] = make_tar({"./new.txt": b"today"})
    fake_docker.fail_restore = 1
    t = finish(m.start_restore(old["path"], "vol1"), ok=False)
    assert "previous content of vol1 was put back" in t.error
    assert fake_docker.tars["vol1"] == now
    assert fake_docker.containers[0]["status"] == "running"


def test_restore_aborts_when_the_safety_copy_fails(m, fake_docker):
    old = backup(m)
    fake_docker.fail_archive["vol1"] = 1
    finish(m.start_restore(old["path"], "vol1"), ok=False)
    assert fake_docker.cleared == []
    # ... or when there is no room for it
    m.volume_usage = lambda v, max_age=0: 10 ** 18
    t = finish(m.start_restore(old["path"], "vol1"), ok=False)
    assert "Not enough disk space" in t.error and fake_docker.cleared == []
    finish(m.start_restore(old["path"], "vol1", safety=False))
    assert fake_docker.cleared == ["vol1"]


def test_safety_copies_expire_and_stay_out_of_everything_else(m, fake_docker, remote):
    rid, rdir, _ = remote
    old = backup(m)
    finish(m.start_restore(old["path"], "vol1"))
    safety = next(b for b in m.list_backups("vol1") if b["source"] == "safety")
    m.prune("vol1", keep_max=1)
    assert os.path.exists(safety["path"]) and os.path.exists(old["path"])   # neither counted nor deleted
    finish(m.start_sync([rid]))
    assert sorted(f.name for f in (rdir / "vol1").glob("*.enc")) == [old["filename"]]
    assert m.expire_safety_copies() == 0
    m.db.execute("UPDATE backups SET created_at=? WHERE path=?", (time.time() - 8 * 86400, safety["path"]))
    assert m.expire_safety_copies() == 1 and not os.path.exists(safety["path"])


# -------------------------------------------------------------------- retries
def test_scheduled_backup_is_retried_and_alerts_only_at_the_end(m, fake_docker, monkeypatch):
    sent = notes(m, monkeypatch)
    m.save_general({"retry_attempts": 2, "retry_delay_minutes": 5})
    m.save_schedule("vol1", {"mode": "interval", "interval_seconds": 3600})
    fake_docker.fail_archive["vol1"] = 99

    def wait_idle():
        end = time.time() + 10
        while m.tasks.active_for_volume("vol1") and time.time() < end:
            time.sleep(0.02)

    m._scheduled_backup("vol1")
    wait_idle()
    assert [r["attempt"] for r in m.list_retries()] == [1]
    assert not kinds(m, "backup.failed") and not sent and len(kinds(m, "backup.retry")) == 1
    assert m.process_retries() == 0                       # not due yet
    assert m.process_retries(time.time() + 301) == 1
    wait_idle()
    first, second = m.list_retries()[0]["due"] - time.time(), 600
    assert second - 30 < first <= second                  # waits longer the second time
    m.process_retries(time.time() + 3600)
    wait_idle()
    assert m.list_retries() == []
    assert len(kinds(m, "backup.failed")) == 1 and [s[0] for s in sent] == ["backup_failure"]
    assert "after 3 attempts" in sent[0][2]


def test_retry_that_works_is_quiet(m, fake_docker, monkeypatch):
    sent = notes(m, monkeypatch)
    m.save_schedule("vol1", {"mode": "interval", "interval_seconds": 3600})
    fake_docker.fail_archive["vol1"] = 1
    m._scheduled_backup("vol1")
    for _ in range(2):
        while m.tasks.active_for_volume("vol1"):
            time.sleep(0.02)
        m.process_retries(time.time() + 9999)
    assert [s[0] for s in sent] == ["backup_success"] and m.list_retries() == []
    assert len(m.list_backups("vol1")) == 1


def test_manual_backup_is_not_retried(m, fake_docker):
    fake_docker.fail_archive["vol1"] = 1
    backup(m, ok=False)
    assert m.list_retries() == [] and len(kinds(m, "backup.failed")) == 1


def test_upload_is_retried_when_the_remote_is_back(m, remote, monkeypatch):
    rid, rdir, state = remote
    sent = notes(m, monkeypatch)
    state["broken"] = True
    b = backup(m, remotes=[rid])
    assert b["uploads"] == {rid: "failed"}
    assert m.list_backups("vol1")[0]["uploads"][rid]["status"] == "retrying"
    assert not [s for s in sent if s[0] == "upload_failure"] and not kinds(m, "upload.failed")
    state["broken"] = False
    m._retry_uploads_now(rid)
    m.process_retries(time.time() + 1)
    end = time.time() + 10
    while not (rdir / "vol1" / b["filename"]).exists() and time.time() < end:
        time.sleep(0.05)
    time.sleep(0.2)
    assert m.list_backups("vol1")[0]["uploads"][rid]["status"] == "synced" and m.list_retries() == []


def test_upload_gives_up_with_one_alert(m, remote, monkeypatch):
    rid, _, state = remote
    sent = notes(m, monkeypatch)
    m.save_general({"retry_attempts": 1})
    state["broken"] = True
    backup(m, remotes=[rid])
    m.process_retries(time.time() + 9999)
    end = time.time() + 10
    while not kinds(m, "upload.failed") and time.time() < end:
        time.sleep(0.05)
    time.sleep(0.1)
    assert [s[0] for s in sent if s[0] == "upload_failure"] == ["upload_failure"] and m.list_retries() == []
    assert m.list_backups("vol1")[0]["uploads"][rid]["status"] == "failed"


# ------------------------------------------------------------- helper cleanup
def test_cleanup_leaves_helpers_in_use_alone():
    removed = []

    class C:
        def __init__(self, name):
            self.name, self.labels = name, {}

        def remove(self, **k):
            removed.append(self.name)

    ctl = DockerCtl.__new__(DockerCtl)
    ctl._active_helpers = set()
    with ctl._helper_slot() as busy:
        ctl._client = type("X", (), {})()
        everything = [C(busy), C("dockbare-helper-left-behind")]
        fake = type("Cl", (), {"containers": type("L", (), {"list": staticmethod(lambda all, filters, ignore_removed: everything if filters == {"label": HELPER_LABEL} else [])})})()
        type(ctl).client, orig = property(lambda self: fake), type(ctl).client
        try:
            ctl.cleanup_helpers()
        finally:
            type(ctl).client = orig
    assert removed == ["dockbare-helper-left-behind"]
    assert not ctl._active_helpers


def test_cleanup_leaves_helpers_of_another_running_instance_alone(monkeypatch):
    removed = []

    class C:
        def __init__(self, name, owner):
            self.name, self.labels = name, {HELPER_LABEL: "1", **({} if owner is None else {HELPER_OWNER: owner})}

        def remove(self, **k):
            removed.append(self.name)

    states = {"other": "running", "stopped": "exited"}

    class Containers:
        @staticmethod
        def list(**k):
            return [C("mine", "me"), C("theirs", "other"), C("of-stopped", "stopped"), C("of-removed", "gone"), C("unknown", "broken"), C("old-version", None)]

        @staticmethod
        def get(cid):
            if cid == "broken":
                raise DockerException("no answer")
            if cid not in states:
                raise NotFound("gone")
            return type("O", (), {"status": states[cid]})()

    monkeypatch.setattr(DockerCtl, "client", property(lambda self: type("Cl", (), {"containers": Containers})()))
    monkeypatch.setattr(DockerCtl, "own_container_id", lambda self: "me")
    DockerCtl().cleanup_helpers()
    assert removed == ["mine", "of-stopped", "of-removed", "old-version"]

    class Volumes:
        @staticmethod
        def list(**k):
            return [type("V", (), {"name": f"t-{o}", "attrs": {"Labels": {HELPER_OWNER: o}}})() for o in ("me", "other", "gone")]

    monkeypatch.setattr(DockerCtl, "client", property(lambda self: type("Cl", (), {"containers": Containers, "volumes": Volumes})()))
    monkeypatch.setattr(DockerCtl, "remove_test_volume", lambda self, name: removed.append(name))
    removed.clear()
    DockerCtl().cleanup_test_volumes()
    assert removed == ["t-me", "t-gone"]


# ------------------------------------------------------------------ retention
def _days(*ago, now):
    return [(now - timedelta(days=d)).timestamp() for d in ago]


def test_tiered_retention_keeps_one_per_bucket():
    now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
    stamps = _days(*range(400), now=now)   # one a day for 400 days
    pol = retention.normalize({"mode": "tiered", "keep_last": 2, "keep_daily": 7, "keep_weekly": 4, "keep_monthly": 6, "keep_yearly": 2})
    keep = [datetime.fromtimestamp(stamps[i], tz=timezone.utc).date().isoformat() for i in range(400) if i not in retention.select(stamps, pol, tz="UTC")]
    assert keep[:7] == [f"2026-12-{d}" for d in range(20, 13, -1)]
    assert "2026-12-13" in keep and "2026-12-06" in keep and "2026-11-29" in keep   # Sundays: newest of their week
    assert {"2026-11-30", "2026-10-31", "2026-09-30", "2026-08-31", "2026-07-31", "2025-12-31"} <= set(keep)
    assert len(keep) == 7 + 3 + 5 + 1


def test_retention_never_deletes_the_newest_and_survives_gaps():
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    stamps = _days(100, 200, 300, now=now)
    assert retention.select(stamps, retention.normalize({"keep_seconds": 86400}), now=now.timestamp()) == {1, 2}
    # old backups still fill daily buckets when nothing newer exists
    assert retention.select(stamps, retention.normalize({"mode": "tiered", "keep_daily": 2}), tz="UTC") == {2}
    assert retention.select(stamps, retention.normalize({}), now=now.timestamp()) == set()
    with pytest.raises(ValueError):
        retention.normalize({"mode": "tiered"})


def _spread(m, volume, days, **kw):
    """Backups of ``volume``, one per entry in ``days`` (ago)."""
    out = []
    for d in days:
        ts = datetime.now(timezone.utc) - timedelta(days=d)
        orig, m._free_ts = m._free_ts, lambda v, ts=ts: ts.replace(microsecond=0)
        try:
            out.append(backup(m, volume, **kw))
        finally:
            m._free_ts = orig
    return out


def test_remote_can_have_its_own_retention(m, remote):
    rid, rdir, _ = remote
    old = _spread(m, "vol1", [4, 3, 2, 1], remotes=[rid])
    m.save_schedule("vol1", {"mode": "interval", "interval_seconds": 3600, "keep_seconds": 0, "keep_max": 3, "remotes": [rid],
                             "remote_retention": {"mode": "simple", "keep_max": 4}})
    m._scheduled_backup("vol1")
    while m.tasks.active_for_volume("vol1"):
        time.sleep(0.02)
    names = lambda: sorted(f.name for f in (rdir / "vol1").glob("*.enc"))  # noqa: E731
    assert len(m.list_backups("vol1")) == 3
    assert len(names()) == 4 and old[0]["filename"] not in names() and old[1]["filename"] in names()
    # stricter on the remote: what was removed there is not uploaded again
    assert m.prune_remotes(["vol1"], retention.normalize({"keep_max": 1}), [rid]) == 3
    finish(m.start_sync([rid]))
    assert len(names()) == 1


def test_remote_retention_ignores_files_of_other_servers_in_a_shared_folder(m, remote):
    rid, rdir, _ = remote
    r = m.get_remote(rid, with_secrets=True)
    m.save_remote({"name": "Dir", "type": "ftp", "config": {**r["config"], "instance_dir": False}}, rid)
    b = _spread(m, "vol1", [3, 2], remotes=[rid])
    flat = rdir.parent / "vol1"
    foreign = flat / "2020-01-01_00-00-00.tar.gz"
    foreign.write_bytes(b"x")
    Path(str(foreign) + ".meta.json").write_text(json.dumps({"instance": "another-server"}))
    m.prune_remotes(["vol1"], retention.normalize({"keep_max": 1}), [rid])
    left = sorted(f.name for f in flat.iterdir() if not f.name.endswith(".json"))
    assert left == [foreign.name, b[1]["filename"]]


def test_retention_preview(auth_client, m):
    _spread(m, "vol1", [3, 2, 1])
    r = auth_client.post("/api/retention/preview", json={"volume": "vol1", "policy": {"mode": "simple", "keep_max": 1}}).get_json()
    assert (r["total"], r["delete"]) == (3, 2) and r["bytes"] > 0
    assert auth_client.post("/api/retention/preview", json={"volume": "vol1", "policy": {"mode": "tiered"}}).status_code == 400
    assert len(m.list_backups("vol1")) == 3


# ----------------------------------------------------------------- incremental
def test_split_is_lossless_for_every_kind_of_tar():
    rnd = random.Random(1)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as t:
        for i in range(300):
            ti = tarfile.TarInfo(("ü" * 60 + "/") * 3 + f"{i}" if i % 7 == 0 else f"dir/{i}")
            data = rnd.randbytes(rnd.choice([0, 1, 511, 512, 513, 70_000, 300_000]))
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
        link = tarfile.TarInfo("link")
        link.type, link.linkname = tarfile.SYMTYPE, "dir/1"
        t.addfile(link)
    gnu = io.BytesIO()
    with tarfile.open(fileobj=gnu, mode="w", format=tarfile.GNU_FORMAT) as t:
        ti = tarfile.TarInfo("x" * 300)
        ti.size = 9
        t.addfile(ti, io.BytesIO(b"123456789"))
    for data in (buf.getvalue(), gnu.getvalue(), b"", b"no tar at all" * 100_000, buf.getvalue()[:1_000_001]):
        for step in (4096, 65536, 1 << 22):
            pieces = [data[i:i + step] for i in range(0, len(data), step)]
            assert b"".join(chunks.split_tar(pieces)) == data


@pytest.mark.parametrize("encrypt", [True, False])
def test_incremental_stores_only_changes_and_restores_exactly(m, fake_docker, encrypt):
    fake_docker.tars["vol1"] = big_tar()
    a = backup(m, incremental=True, encrypt=encrypt)
    second = fake_docker.tars["vol1"] = big_tar(changed=[2])
    b = backup(m, incremental=True, encrypt=encrypt)
    assert a["size"] > 5_000_000 and b["size"] < 1_300_000      # one 1 MiB block plus the index
    folder = Path(b["path"]).parent
    assert len(list(folder.glob("p-*.dkbp"))) == 2
    if encrypt:
        assert b"small/001" not in b"".join(f.read_bytes() for f in folder.iterdir() if not f.name.endswith(".json"))
    assert b"".join(archive.open_backup_stream(b["path"], m.keyring)) == second
    assert archive.verify_backup(a["path"], m.keyring)["files"] == 101
    m.delete_backup(a["path"])                                   # still needed by b, so its data stays
    assert archive.verify_backup(b["path"], m.keyring)["ok"]
    finish(m.start_restore(b["path"], "vol1"))
    assert fake_docker.restored["vol1"] == second
    assert m.stored_bytes() >= sum(f.stat().st_size for f in folder.glob("p-*")) or m.scan_backups() is not None
    for x in m.list_backups("vol1"):
        m.delete_backup(x["path"])
    assert not list(folder.glob("p-*")), "data files of deleted backups must go"


def test_storage_total_counts_shared_data(m, fake_docker):
    fake_docker.tars["vol1"] = big_tar()
    backup(m, incremental=True)
    b = backup(m, incremental=True)
    on_disk = sum(f.stat().st_size for f in Path(b["path"]).parent.iterdir() if not f.name.endswith(".json"))
    m.scan_backups()
    assert m.stored_bytes() == on_disk


def test_damaged_pack_is_found_and_the_next_backup_starts_over(m, fake_docker):
    fake_docker.tars["vol1"] = big_tar()
    a = backup(m, incremental=True)
    pack = next(Path(a["path"]).parent.glob("p-*"))
    data = bytearray(pack.read_bytes())
    data[len(data) // 2] ^= 1
    pack.write_bytes(data)
    assert "damaged" in finish(m.start_verify(a["path"]), ok=False).error
    b = backup(m, incremental=True)
    assert b["size"] > 5_000_000 and archive.verify_backup(b["path"], m.keyring)["ok"]
    assert backup(m, incremental=True)["size"] < 100_000          # and is incremental again afterwards


def test_failed_incremental_leaves_nothing_behind(m, fake_docker):
    def broken(volume, chunk_size=0):
        yield big_tar()[:3_000_000]
        raise RuntimeError("daemon went away")
    fake_docker.volume_archive_stream = broken
    backup(m, incremental=True, ok=False)
    assert list((m.settings.backup_dir / "vol1").iterdir()) == []


def test_incremental_on_a_remote(m, fake_docker, remote):
    rid, rdir, state = remote
    fake_docker.tars["vol1"] = big_tar()
    a = backup(m, incremental=True, remotes=[rid])
    fake_docker.tars["vol1"] = big_tar(changed=[1])
    state["uploads"] = []
    b = backup(m, incremental=True, remotes=[rid])
    assert len([n for n in state["uploads"] if chunks.is_pack_name(n)]) == 1       # only the new data
    assert state["uploads"][-1] == b["filename"]                                    # the index comes last
    # local copies gone: fetch everything back
    folder = m.settings.backup_dir / "vol1"
    m.delete_backup(a["path"], delete_remote=True)
    assert len(list((rdir / "vol1").glob("p-*"))) == 2                              # still needed there
    shutil.rmtree(folder)
    p = m.fetch_backup(m.build_remote(rid), "vol1", b["filename"], folder)
    assert b"".join(archive.open_backup_stream(p, m.keyring)) == fake_docker.tars["vol1"]
    m.scan_backups()
    m._set_upload_status(str(p), rid, "synced")
    m.delete_backup(str(p), delete_remote=True)
    assert list((rdir / "vol1").iterdir()) == []


def test_download_of_an_incremental_backup_is_self_contained(auth_client, m, fake_docker):
    fake_docker.tars["vol1"] = big_tar()
    b = backup(m, incremental=True)
    r = auth_client.get("/api/backups/download", query_string={"path": b["path"], "decrypt": 1})
    assert r.headers["Content-Disposition"].endswith('.tar.gz"')
    import gzip
    assert gzip.decompress(r.data) == fake_docker.tars["vol1"]
    enc = auth_client.get("/api/backups/download", query_string={"path": b["path"]})
    assert b"".join(archive._gunzip_stream(crypto.decrypt_stream(iter([enc.data]), m.keyring))) == fake_docker.tars["vol1"]


def test_cli_exports_incremental_backups(m, fake_docker, tmp_path, monkeypatch):
    from dockbare.__main__ import main
    b = backup(m, incremental=True)
    monkeypatch.setenv("DOCKBARE_ENCRYPTION_KEY", "test-encryption-key")
    out = tmp_path / "out.tar.gz"
    assert main(["decrypt", b["path"], str(out)]) == 0
    with tarfile.open(out) as t:
        assert t.extractfile("./a.txt").read() == b"hello"


def test_leftovers_of_a_killed_run_are_removed_at_start(m):
    d = m.settings.backup_dir / "vol1"
    d.mkdir(parents=True, exist_ok=True)
    for n in ("p-abc.dkbp.part", "2026-01-01_00-00-00.tar.gz.part", "notes.part"):
        (d / n).write_bytes(b"x")
    m._clean_partial_files()
    assert [f.name for f in d.iterdir()] == ["notes.part"]


def test_containers_left_stopped_by_a_crash_are_started_again(m, fake_docker):
    fake_docker.containers = [container("db", volumes=["vol1"]), container("web", volumes=["vol1"], depends_on=["db"])]

    def killed(volume, chunk_size=0):
        assert list(m.db.get_setting("stopped_containers").values()) == ["web", "db"]
        yield b""
    fake_docker.volume_archive_stream = killed
    m._stop_all(type("T", (), {"add_log": print})(), fake_docker.containers, [], "backup")
    list(killed("vol1"))
    fake_docker.calls.clear()
    m._start_left_stopped()                 # what start() does
    assert fake_docker.calls == [("start", "db"), ("start", "web")] and m.db.get_setting("stopped_containers") == {}


def test_restore_killed_half_way_is_undone_at_the_next_start(m, fake_docker):
    fake_docker.containers = [container("web", volumes=["vol1"])]
    old = backup(m)
    now = fake_docker.tars["vol1"] = make_tar({"./new.txt": b"today"})
    seen = {}

    def snapshot(volume, stream, clear=True, real=fake_docker.restore_archive):
        seen.update({k: m.db.get_setting(k) for k in ("restore_journal", "stopped_containers")})
        real(volume, stream, clear)
    fake_docker.restore_archive = snapshot
    finish(m.start_restore(old["path"], "vol1"))
    assert m.db.get_setting("restore_journal") == {} and list(seen["restore_journal"]) == ["vol1"]
    # the state a kill at that moment leaves behind
    del fake_docker.restore_archive
    for k, v in seen.items():
        m.db.set_setting(k, v)
    fake_docker.tars["vol1"], fake_docker.containers[0]["status"] = b"half", "exited"
    m._recover_interrupted()
    finish(m.tasks.list()[0])
    assert fake_docker.tars["vol1"] == now and fake_docker.containers[0]["status"] == "running"
    assert fake_docker.calls[-1] == ("start", "web")


# --------------------------------------------------------------------- stacks
def _shop(fake_docker):
    fake_docker.vols |= {"shop_db", "shop_files"}
    fake_docker.tars = {"shop_db": make_tar({"./db": b"D"}), "shop_files": make_tar({"./f": b"F"})}
    fake_docker.containers = [container("db", volumes=["shop_db"], project="shop"),
                              container("cache", project="shop"),
                              container("web", volumes=["shop_files"], project="shop", depends_on=["db", "cache"]),
                              container("other", volumes=["vol1"])]


def test_stack_backup_stops_once_and_shares_one_timestamp(stacks, m, fake_docker):
    _shop(fake_docker)
    s = stacks.save("shop", {"project": "shop", "mode": "daily", "time": "04:00"}, create=True)
    assert s["resolved"] == ["shop_db", "shop_files"] and s["next_run"]
    fake_docker.calls.clear()
    finish(stacks.run_now("shop"))
    calls = fake_docker.calls
    assert calls[0] == ("stop", "web") and {c[1] for c in calls[:3]} == {"web", "db", "cache"}
    assert {c for c in calls[3:5]} == {("archive", "shop_db"), ("archive", "shop_files")}
    assert calls[-1] == ("start", "web") and len(calls) == 8       # everything exactly once, "other" untouched
    st = stacks.sets("shop")
    assert len(st) == 1 and not st[0]["missing"] and len({b["filename"] for b in st[0]["members"]}) == 1


def test_stack_backup_is_all_or_nothing(stacks, m, fake_docker):
    _shop(fake_docker)
    stacks.save("shop", {"project": "shop"})
    fake_docker.fail_archive["shop_files"] = 1
    finish(stacks.run_now("shop"), ok=False)
    assert m.list_backups("shop_db") == [] and all(c["status"] == "running" for c in fake_docker.containers)


def test_stack_restore_is_one_unit(stacks, m, fake_docker):
    _shop(fake_docker)
    stacks.save("shop", {"project": "shop"})
    finish(stacks.run_now("shop"))
    before = dict(fake_docker.tars)
    fake_docker.tars.update({"shop_db": make_tar({"./db": b"D2"}), "shop_files": make_tar({"./f": b"F2"})})
    current = dict(fake_docker.tars)
    set_id = stacks.sets("shop")[0]["id"]
    # the second volume fails: the first one must go back as well
    real, n = fake_docker.restore_archive, []

    def flaky(volume, stream, clear=True):
        n.append(volume)
        if len(n) == 2:
            fake_docker.fail_restore = 1
        real(volume, stream, clear)
    fake_docker.restore_archive = flaky
    finish(stacks.start_restore(set_id), ok=False)
    assert fake_docker.tars == current and all(c["status"] == "running" for c in fake_docker.containers)
    fake_docker.restore_archive = real
    finish(stacks.start_restore(set_id))
    assert fake_docker.tars == before


def test_stack_restore_can_be_undone_in_one_step(auth_client, stacks, m, fake_docker):
    _shop(fake_docker)
    stacks.save("shop", {"project": "shop"})
    finish(stacks.run_now("shop"))
    fake_docker.tars.update({"shop_db": make_tar({"./db": b"D2"}), "shop_files": make_tar({"./f": b"F2"})})
    current = dict(fake_docker.tars)
    task = stacks.start_restore(stacks.sets("shop")[0]["id"])
    finish(task)
    copies = task.result["safety"]
    assert set(copies) == {"shop_db", "shop_files"} and fake_docker.tars != current
    r = auth_client.post("/api/stacks/undo", json={"stack": "shop", "copies": copies})
    assert r.status_code == 200, r.json
    finish(m.tasks.get(r.json["task"]["id"]))
    assert fake_docker.tars == current
    assert all(c["status"] == "running" for c in fake_docker.containers)
    # only safety copies are accepted, and only for the volume they belong to
    normal = m.list_backups("shop_db")
    normal = next(b["path"] for b in normal if b["source"] != "safety")
    for bad in ({"shop_db": normal}, {"shop_files": copies["shop_db"]}, {}):
        assert auth_client.post("/api/stacks/undo", json={"stack": "shop", "copies": bad}).status_code == 400


def test_stack_retention_removes_whole_sets(stacks, m, fake_docker):
    _shop(fake_docker)
    stacks.save("shop", {"project": "shop"})
    for d in (3, 2, 1):
        ts = (datetime.now(timezone.utc) - timedelta(days=d)).replace(microsecond=0)
        m._free_ts = lambda v, ts=ts: ts
        finish(stacks.run_now("shop"))
    assert m.prune("shop_db", keep_max=1)["deleted"] == []      # single-volume rules keep their hands off sets
    stacks.prune("shop", retention.normalize({"keep_max": 1}))
    left = stacks.sets("shop")
    assert len(left) == 1 and len(left[0]["members"]) == 2


def test_stack_remote_retention_only_touches_its_own_sets(stacks, m, fake_docker, remote):
    rid, rdir, _ = remote
    _shop(fake_docker)
    single = _spread(m, "shop_db", [9], remotes=[rid])[0]
    stacks.save("shop", {"project": "shop", "remotes": [rid]})
    for d in (3, 2):
        ts = (datetime.now(timezone.utc) - timedelta(days=d)).replace(microsecond=0)
        m._free_ts = lambda v, ts=ts: ts
        finish(stacks.run_now("shop"))
    m.prune_remotes(["shop_db", "shop_files"], retention.normalize({"keep_max": 1}), [rid], stack="shop")
    names = {v: sorted(f.name for f in (rdir / v).glob("*.enc")) for v in ("shop_db", "shop_files")}
    assert len(names["shop_files"]) == 1 and names["shop_db"] == [single["filename"]] + names["shop_files"]


def test_stack_and_volume_schedules_do_not_overlap(stacks, m, fake_docker):
    _shop(fake_docker)
    m.save_schedule("shop_db", {"mode": "daily"})
    with pytest.raises(ManagerError, match="own schedule"):
        stacks.save("shop", {"project": "shop"})
    stacks.save("shop", {"project": "shop", "replace_schedules": True})
    assert m.get_schedule("shop_db") is None
    with pytest.raises(ManagerError, match="already backed up"):
        m.save_schedule("shop_db", {"mode": "daily"})
    with pytest.raises(ManagerError, match="already belongs"):
        stacks.save("two", {"volumes": ["shop_db"]})


def test_stack_never_stops_dockbare_itself(stacks, m, fake_docker):
    _shop(fake_docker)
    fake_docker.containers.append(container("dockbare", project="shop"))
    fake_docker.own_container_id = lambda: "id-dockbare"
    stacks.save("shop", {"project": "shop"})
    finish(stacks.run_now("shop"))
    assert ("stop", "dockbare") not in fake_docker.calls


# ------------------------------------------------------------------- coverage
def test_coverage_lists_only_what_needs_attention(auth_client, m, stacks, fake_docker):
    _shop(fake_docker)
    anon = "a" * 64
    fake_docker.vols |= {anon, "stopped_data"}
    fake_docker.containers += [container("x", volumes=[anon]), container("old", volumes=["stopped_data"], status="exited")]
    c = auth_client.get("/api/coverage").get_json()
    assert [v["volume"] for v in c["unprotected"]] == ["shop_db", "shop_files", "vol1"] and c["anonymous"] == 1
    m.save_schedule("vol1", {"mode": "daily"})
    c = auth_client.post("/api/coverage/ignore", json={"volume": "shop_files"}).get_json()
    assert [v["volume"] for v in c["unprotected"]] == ["shop_db"] and [v["volume"] for v in c["ignored"]] == ["shop_files"]
    stacks.save("shop", {"project": "shop"})
    assert m.coverage()["unprotected"] == []
    m.toggle_schedule("vol1", False)                       # a paused schedule protects nothing
    assert [v["volume"] for v in m.coverage()["unprotected"]] == ["vol1"]
    assert "vol1" in m.reports.build("weekly")["text"].split("In use, but no backup schedule")[1].splitlines()[0]


# --------------------------------------------------------------- restore tests
def test_restore_test_downloads_checks_and_cleans_up(m, fake_docker, remote):
    rid, rdir, state = remote
    rt = m.restore_tests
    rt.save_settings({"depth": "restore"})
    b = backup(m, remotes=[rid])
    state["downloads"] = []
    finish(rt.start())
    s = rt.summary()
    assert b["filename"] in state["downloads"] and s["last"]["ok"] and s["last"]["remote"] == "Dir" and s["never"] == []
    assert not list((m.settings.backup_dir / "_restore-test").iterdir()) and "dockbare-test-1" not in fake_docker.vols
    assert fake_docker.cleared == []                        # no live volume involved
    assert "1 of 1 volumes proven restorable" in m.reports.build("weekly")["text"]


def test_restore_test_notices_a_damaged_remote_file(m, remote, monkeypatch):
    rid, rdir, _ = remote
    sent = notes(m, monkeypatch)
    b = backup(m, remotes=[rid])
    f = rdir / "vol1" / b["filename"]
    data = bytearray(f.read_bytes())
    data[-1] ^= 1
    f.write_bytes(data)
    finish(m.restore_tests.start(), ok=False)
    assert m.restore_tests.summary()["failing"][0]["volume"] == "vol1"
    assert [s[0] for s in sent if s[0] == "restore_test"] == ["restore_test"]
    rep = m.reports.build("weekly")
    assert any("Restore test failed: vol1" in r for r in rep["stats"]["reasons"])


def test_restore_tests_take_turns(m, fake_docker, remote):
    rid, *_ = remote
    fake_docker.vols |= {"vol3"}
    for v in ("vol1", "vol2", "vol3"):
        backup(m, v, remotes=[rid] if v != "vol3" else [])
    m.restore_tests.save_settings({"per_run": 2, "enabled": True, "frequency": "daily", "time": "02:30"})
    assert m.scheduler.get_job("restore-test")
    finish(m.restore_tests.start())
    finish(m.restore_tests.start())
    got = [r["volume"] for r in m.restore_tests.results()][::-1]
    assert got[:3] == ["vol1", "vol2", "vol3"]
    assert next(r for r in m.restore_tests.results() if r["volume"] == "vol3")["source"] == "local"


# ---------------------------------------------------------------------- dumps
class FakeDb:
    """exec_stream / exec_feed of a database container."""

    def __init__(self, engine="postgres", dbs=("app", 'we"ird'), size=100):
        self.engine, self.dbs, self.size, self.fed, self.fail = engine, dbs, size, [], None

    def exec_stream(self, cid, cmd, stderr_to=None):
        script = cmd[2]
        if "pg_database" in script or "show databases" in script:
            yield "\n".join((*self.dbs, *(["mysql", "sys"] if self.engine == "mysql" else []))).encode()
        elif "server_version_num" in script:
            yield b"160004\n"
        elif "globals-only" in script:
            yield b"CREATE ROLE app;"
        else:
            if self.fail == cmd[4]:
                yield b"partial"
                raise RuntimeError("Command in the container failed (exit code 1): permission denied")
            yield f"-- {cmd[4]}\n".encode() + b"x" * self.size

    def exec_feed(self, cid, cmd, data):
        self.fed.append((cmd[2], b"".join(data)))


def _db_volume(fake_docker, engine="postgres", **kw):
    db = FakeDb(engine, **kw)
    fake_docker.containers = [container("pg", volumes=["vol1"], engine=engine, project="p"), container("app", project="p")]
    fake_docker.exec_stream, fake_docker.exec_feed = db.exec_stream, db.exec_feed
    return db


def test_dump_backup_and_restore(m, fake_docker):
    db = _db_volume(fake_docker, size=dumps.PART + 5)       # large enough to be split
    b = backup(m, method="dump")
    assert fake_docker.calls == []                           # nothing stopped, volume files not read
    v = archive.verify_backup(b["path"], m.keyring)
    assert v["kind"] == "dump" and v["databases"] == ["app", 'we"ird'] and v["engine"] == "postgres"
    os.unlink(b["path"] + ".meta.json")                      # recognised without the sidecar too
    finish(m.start_restore(b["path"], "vol1"))
    assert fake_docker.calls == [("stop", "app"), ("start", "app")] and fake_docker.cleared == []
    data = [d for _, d in db.fed]
    assert data[0] == b"CREATE ROLE app;"
    assert data[1] == b'DROP DATABASE IF EXISTS "app" WITH (FORCE);\n' and data[2] == b"-- app\n" + b"x" * db.size
    assert data[3].startswith(b'DROP DATABASE IF EXISTS "we""ird"') and len(data) == 5
    assert [x["meta"]["kind"] for x in m.list_backups("vol1") if x["source"] == "safety"] == ["dump"]


def test_failed_dump_is_a_failed_backup(m, fake_docker):
    db = _db_volume(fake_docker, "mysql", dbs=("app", "b"))
    db.fail = "b"
    t = finish(m.start_backup(["vol1"], method="dump", remotes=[])[0], ok=False)
    assert "permission denied" in t.error and m.list_backups("vol1") == []
    db.fail = None
    b = backup(m, method="dump")
    assert archive.verify_backup(b["path"], m.keyring)["databases"] == ["app", "b"]     # system databases left out


def test_dump_needs_a_running_database_of_the_same_kind(m, fake_docker):
    _db_volume(fake_docker)
    b = backup(m, method="dump")
    fake_docker.containers[0]["engine"] = "mysql"
    assert "is not" in finish(m.start_restore(b["path"], "vol1"), ok=False).error
    fake_docker.containers[0].update(engine="postgres", status="exited")
    assert "must be running" in finish(m.start_restore(b["path"], "vol1"), ok=False).error
    fake_docker.containers = []
    assert "nothing to dump" in finish(m.start_backup(["vol1"], method="dump", remotes=[])[0], ok=False).error


def test_engine_detection():
    assert dumps.holds_database("/var/lib/postgresql/data", []) and dumps.holds_database("/data", ["PGDATA=/data/pg"])
    assert not dumps.holds_database("/backups", ["PGDATA=/var/lib/postgresql/data"]) and dumps.holds_database("/var/lib/mysql/", [])
    assert detect_engine("postgres:16", []) == "postgres" and detect_engine("ghcr.io/x/custom", ["PG_MAJOR=16"]) == "postgres"
    assert detect_engine("mariadb:11", []) == "mysql" and detect_engine("bitnami/x", ["MYSQL_MAJOR=8.0"]) == "mysql"
    assert detect_engine("nginx", ["POSTGRES_PASSWORD=x"]) is None      # an app that merely talks to one
    assert detect_engine("postgrest/postgrest", []) in (None, "postgres")


# ------------------------------------------------------------------------- S3
def test_sigv4_matches_the_published_example():
    h = sign("GET", "examplebucket.s3.amazonaws.com", "/test.txt", {}, {"Range": "bytes=0-9"}, hashlib.sha256(b"").hexdigest(), region="us-east-1",
             key="AKIAIOSFODNN7EXAMPLE", secret="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", now=datetime(2013, 5, 24, tzinfo=timezone.utc))
    assert h["authorization"].endswith("Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41")


@pytest.fixture
def s3():
    """Tiny in-memory S3: enough for listing with pages, multipart uploads and failures."""
    objects, parts, log, fail = {}, {}, [], []

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def answer(self, code, body=b"", **headers):
            self.send_response(code)
            for k, v in headers.items():
                self.send_header(k.replace("_", "-"), v)
            self.send_header("Content-Length", headers.pop("size", None) or str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def handle_all(self):
            u = urlsplit(self.path)
            q, key = dict(parse_qsl(u.query, keep_blank_values=True)), unquote(u.path)[len("/bucket/"):]
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            log.append((self.command, key, q, dict(self.headers)))
            if fail:
                return self.answer(fail.pop(0), b"<Error><Code>SlowDown</Code><Message>later</Message></Error>")
            if self.command == "GET" and "list-type" in q:
                pre, start = q["prefix"], int(q.get("continuation-token", 0))
                names = sorted({pre + k[len(pre):].split("/")[0] + ("/" if "/" in k[len(pre):] else "") for k in objects if k.startswith(pre)})
                page = names[start:start + 2]
                xml = "".join(f"<CommonPrefixes><Prefix>{n}</Prefix></CommonPrefixes>" if n.endswith("/") else
                              f"<Contents><Key>{n}</Key><Size>{len(objects[n])}</Size></Contents>" for n in page)
                more = f"<NextContinuationToken>{start + 2}</NextContinuationToken>" if start + 2 < len(names) else ""
                return self.answer(200, f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">{xml}{more}</ListBucketResult>'.encode())
            if self.command == "POST" and "uploads" in q:
                parts["u1"] = {}
                return self.answer(200, b"<R><UploadId>u1</UploadId></R>")
            if self.command == "PUT" and "uploadId" in q:
                parts["u1"][int(q["partNumber"])] = body
                return self.answer(200, ETag='"e%s"' % q["partNumber"])
            if self.command == "POST":
                assert body.count(b"<Part>") == len(parts["u1"])
                objects[key] = b"".join(v for _, v in sorted(parts.pop("u1").items()))
                return self.answer(200, b"<CompleteMultipartUploadResult/>")
            if self.command == "PUT":
                objects[key] = body
                return self.answer(200)
            if self.command == "DELETE":
                parts.pop(q.get("uploadId"), None) if "uploadId" in q else objects.pop(key, None)
                return self.answer(204)
            if key not in objects:
                return self.answer(404)
            if self.command == "HEAD":
                self.send_response(200)
                self.send_header("Content-Length", str(len(objects[key])))
                return self.end_headers()
            return self.answer(200, objects[key])

        do_GET = do_PUT = do_POST = do_DELETE = do_HEAD = handle_all

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    cfg = {"host": f"http://127.0.0.1:{srv.server_port}", "bucket": "bucket", "username": "k", "password": "s", "base_path": "/backups", "path_style": True}
    yield type("S", (), {"objects": objects, "parts": parts, "log": log, "fail": fail, "cfg": cfg, "make": staticmethod(lambda **k: S3Remote(RemoteInfo("r", "S3", "s3", True, {**cfg, **k})))})
    srv.shutdown()


def test_s3_round_trip(s3, tmp_path, monkeypatch):
    monkeypatch.setattr("dockbare.remotes.s3.PART", 1024)
    monkeypatch.setattr("time.sleep", lambda s: None)
    r = s3.make()
    small, big = tmp_path / "s", tmp_path / "b"
    small.write_bytes(b"x" * 1024)
    big.write_bytes(os.urandom(5000))
    for i in range(4):
        r.upload(str(small), "vol", f"2026-01-0{i + 1}_00-00-00.tar.gz")
    s3.fail.append(503)                                                # a busy moment is not a failure
    r.upload(str(big), "vol", "big ü+.tar.gz")
    assert s3.objects["backups/vol/big ü+.tar.gz"] == big.read_bytes()
    assert len(r.list_volume("vol")) == 5 and r.size("vol", "big ü+.tar.gz") == 5000 and r.size("vol", "nope") is None
    assert [(t["instance"], t["volume"], len(t["files"])) for t in r.list_tree()] == [(None, "vol", 5)]
    r.download("vol", "big ü+.tar.gz", str(tmp_path / "back"))
    assert (tmp_path / "back").read_bytes() == big.read_bytes()
    assert r.delete("vol", "big ü+.tar.gz") and not r.delete("vol", "big ü+.tar.gz")
    s3.fail.extend([403])
    assert r.test() == (False, "RemoteError: S3 GET failed: HTTP 403 SlowDown later")


def test_s3_aborts_a_broken_multipart_upload(s3, tmp_path, monkeypatch):
    monkeypatch.setattr("dockbare.remotes.s3.PART", 1024)
    f = tmp_path / "f"
    f.write_bytes(b"y" * 3000)
    r = s3.make()
    real = r._request

    def boom(method, key="", query=None, **k):
        if (query or {}).get("partNumber") == 2:
            raise RemoteError("line dropped")
        return real(method, key, query, **k)
    r._request = boom
    with pytest.raises(RemoteError):
        r.upload(str(f), "vol", "f.tar.gz")
    assert s3.parts == {} and s3.objects == {}


def test_s3_object_lock_headers(s3, tmp_path):
    f = tmp_path / "f"
    f.write_bytes(b"z")
    s3.make(lock_days=30, lock_mode="compliance").upload(str(f), "vol", "f.tar.gz")
    h = {k.lower(): v for k, v in s3.log[-1][3].items()}
    assert h["x-amz-object-lock-mode"] == "COMPLIANCE" and h["content-md5"]
    until = datetime.strptime(h["x-amz-object-lock-retain-until-date"], "%Y-%m-%dT%H:%M:%SZ")
    assert 29 < (until - datetime.now(timezone.utc).replace(tzinfo=None)).total_seconds() / 86400 <= 30


def test_s3_remote_through_the_api(auth_client, s3, m):
    bad = {"name": "S3", "type": "s3", "config": {**s3.cfg, "bucket": ""}}
    assert auth_client.post("/api/remotes", json=bad).status_code == 400
    r = auth_client.post("/api/remotes", json={"name": "S3", "type": "s3", "config": s3.cfg}).get_json()
    assert r["config"].get("password") in (None, "") and "s3" == r["type"]
    t = auth_client.post("/api/remotes/test", json={"id": r["id"]}).get_json()
    assert t["ok"] and "Writing works" in t["message"] and s3.objects == {}
    b = backup(m, incremental=True, remotes=[r["id"]])
    assert b["uploads"] == {r["id"]: "synced"} and len(s3.objects) == 3
    finish(m.restore_tests.start())
    assert m.restore_tests.summary()["last"]["remote"] == "S3"


# ----------------------------------------------------------- everything together
def test_new_settings_survive_a_configuration_snapshot(m, stacks, fake_docker):
    _shop(fake_docker)
    stacks.save("shop", {"project": "shop", "retention": "tiered", "keep_daily": 5, "methods": {"shop_db": "sqlite"}})
    m.save_schedule("vol1", {"mode": "daily", "incremental": True, "remote_retention": {"mode": "tiered", "keep_monthly": 12}})
    m.restore_tests.save_settings({"enabled": True, "per_run": 7})
    m.ignore_coverage("vol2", True)
    m.save_general({"retry_attempts": 5})
    doc = json.loads(json.dumps(m.configsync.export()))
    stacks.delete("shop")
    m.delete_schedule("vol1")
    m.restore_tests.save_settings({"enabled": False, "per_run": 1})
    m.db.set_setting("coverage_ignored", [])
    m.save_general({"retry_attempts": 0})
    m.configsync.apply(doc)
    s = stacks.get("shop")
    assert s["auto"] and s["keep_daily"] == 5 and s["methods"] == {"shop_db": "sqlite"} and s["retention_str"] == "5 daily"
    v = m.get_schedule("vol1")
    assert v["incremental"] and v["remote_retention"]["keep_monthly"] == 12
    assert m.restore_tests.settings()["per_run"] == 7 and m.general()["retry_attempts"] == 5
    assert m.db.get_setting("coverage_ignored") == ["vol2"]


def test_stack_api(auth_client, m, fake_docker):
    _shop(fake_docker)
    assert auth_client.post("/api/stacks", json={"name": "shop", "project": "shop"}).status_code == 200
    assert auth_client.post("/api/stacks", json={"name": "shop", "project": "shop"}).status_code == 400
    t = auth_client.post("/api/stacks/shop/run").get_json()["task"]
    assert wait_task(auth_client, t["id"])["status"] == "success"
    d = auth_client.get("/api/stacks").get_json()
    assert d["projects"][0]["containers"] == ["cache", "db", "web"] and len(d["sets"]) == 1
    t = auth_client.post("/api/stacks/restore", json={"set": d["sets"][0]["id"]}).get_json()["task"]
    assert wait_task(auth_client, t["id"])["status"] == "success"
    ov = auth_client.get("/api/overview").get_json()
    assert ov["coverage"]["unprotected"][0]["volume"] == "vol1" and ov["restore_tests"]["volumes"] == 2
    assert auth_client.delete("/api/stacks/sets", json={"set": d["sets"][0]["id"]}).get_json()["deleted"] == 2
    assert auth_client.delete("/api/stacks/shop").status_code == 200
