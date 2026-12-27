import io
import tarfile

import pytest

from dockbare.config import load_settings


def make_tar(files=None) -> bytes:
    files = files or {"./a.txt": b"hello", "./sub/b.bin": b"\x00" * 5000}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def container(name, *, volumes=(), project=None, service=None, depends_on=(), engine=None, status="running"):
    return {"id": f"id-{name}", "short_id": name[:12], "name": name, "status": status, "image": f"{name}:1", "project": project,
            "service": service or name, "engine": engine, "depends_on": list(depends_on), "volumes": list(volumes)}


class FakeDocker:
    """Stands in for DockerCtl without a Docker daemon. ``tars`` holds the content of single volumes."""

    def __init__(self, volumes=("vol1", "vol2"), tar=None):
        self.vols = set(volumes)
        self.tar = tar or make_tar()
        self.tars = {}
        self.restored = {}
        self.cleared = []
        self.containers = []
        self.calls = []          # ("stop" | "start" | "archive" | "restore", name), in order
        self.fail_restore = 0    # so many restores fail half way through
        self.fail_archive = {}   # volume -> number of failures left
        self.fail_stop = set()
        self._helper_image = "fake:latest"

    def volume_names(self):
        return set(self.vols)

    def volume_exists(self, n):
        return n in self.vols

    def create_volume(self, n):
        self.vols.add(n)

    def create_test_volume(self):
        self.vols.add("dockbare-test-1")
        return "dockbare-test-1"

    def remove_test_volume(self, n):
        assert n.startswith("dockbare-test-")
        self.vols.discard(n)
        self.restored.pop(n, None)

    def cleanup_test_volumes(self):
        pass

    def count_volume_files(self, v):
        with tarfile.open(fileobj=io.BytesIO(self.restored[v])) as t:
            return sum(not m.isdir() for m in t)

    def list_volumes(self):
        users = self.container_map()
        return [{"name": v, "driver": "local", "created": None, "mountpoint": "", "labels": {},
                 "project": next((c["project"] for c in users.get(v, []) if c["project"]), None),
                 "compose_volume": None, "containers": users.get(v, [])} for v in sorted(self.vols)]

    def container_map(self):
        out = {}
        for c in self.containers:
            for v in c["volumes"]:
                out.setdefault(v, []).append({**c, "destination": "/data"})
        return out

    def containers_using(self, v):
        return self.container_map().get(v, [])

    def project_containers(self, project):
        return [c for c in self.containers if c["project"] == project]

    def _set(self, cid, status):
        for c in self.containers:
            if c["id"] == cid:
                self.calls.append(("stop" if status == "exited" else "start", c["name"]))
                c["status"] = status

    def stop_container(self, cid, timeout=30):
        if cid in self.fail_stop:
            return False
        self._set(cid, "exited")
        return True

    def start_container(self, cid):
        self._set(cid, "running")
        return True

    def volume_usage_bytes(self, volume):
        return len(self.tars.get(volume, self.tar))

    def volume_archive_stream(self, volume, chunk_size=65536):
        if volume not in self.vols:
            raise RuntimeError("no such volume")
        if self.fail_archive.get(volume):
            self.fail_archive[volume] -= 1
            raise RuntimeError("disk read error")
        self.calls.append(("archive", volume))
        tar = self.tars.get(volume, self.tar)
        for i in range(0, len(tar), chunk_size):
            yield tar[i:i + chunk_size]

    def restore_archive(self, volume, stream, clear=True):
        if clear:
            self.cleared.append(volume)
        self.calls.append(("restore", volume))
        if self.fail_restore:
            self.fail_restore -= 1
            self.tars[volume] = b"half written"
            raise RuntimeError("no space left on device")
        self.restored[volume] = self.tars[volume] = b"".join(stream)

    def clear_volume(self, v):
        self.cleared.append(v)

    def cleanup_helpers(self):
        return 0

    def info(self):
        return {"ok": True, "version": "fake", "api": "1.0"}

    def ping(self):
        return True

    def helper_image(self):
        return self._helper_image


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCKBARE_ENV_FILE", "")
    monkeypatch.setenv("DOCKBARE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DOCKBARE_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setenv("DOCKBARE_ADMIN_USER", "admin")
    monkeypatch.setenv("DOCKBARE_ADMIN_PASSWORD", "test-password-1234")
    monkeypatch.setenv("DOCKBARE_SECRET_KEY", "s" * 48)
    monkeypatch.setenv("DOCKBARE_ENCRYPTION_KEY", "test-encryption-key")
    monkeypatch.setenv("DOCKBARE_LOGIN_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("DOCKBARE_LOG_LEVEL", "WARNING")
    for k in ("DOCKBARE_TOTP_SECRET", "DOCKBARE_ADMIN_PASSWORD_HASH", "DOCKBARE_HELPER_IMAGE"):
        monkeypatch.delenv(k, raising=False)
    return load_settings()


@pytest.fixture
def fake_docker():
    return FakeDocker()


@pytest.fixture
def app(settings, fake_docker, monkeypatch):
    import dockbare.app as appmod

    monkeypatch.setattr(appmod, "DockerCtl", lambda *a, **k: fake_docker)
    application = appmod.create_app(settings, start=True)
    yield application
    application.extensions["dockbare"].stop()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def auth_client(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "test-password-1234"})
    assert r.status_code == 200, r.get_json()
    client.environ_base["HTTP_X_REQUESTED_WITH"] = "Dockbare"
    return client


def wait_task(client, task_id, timeout=20):
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        t = client.get(f"/api/tasks/{task_id}").get_json()
        if t["status"] in ("success", "failure", "cancelled"):
            return t
        time.sleep(0.05)
    raise AssertionError("task did not finish")
