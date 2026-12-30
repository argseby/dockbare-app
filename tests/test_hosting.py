"""Websites from Muffin: which jobs are taken, what is refused, and what Portainer and the proxy are told."""
import hashlib
import hmac
import io
import json
import tarfile
import time
import zipfile

import pytest

from dockbare import hosting as mod
from dockbare.config import load_settings
from dockbare.hosting import Hosting, HostingError, zip_to_tar
from dockbare.manager import ManagerError
from tests.conftest import container
from tests.test_muffin import Answer, muffin  # noqa: F401  (fixture)
from tests.test_peers_remotes import uptime_app  # noqa: F401  (fixture)

SETTINGS = {"domain": "test.lab", "network": "proxy", "git": ["https://git.example/studio"], "git_user": "git", "git_token": None, "check_dns": True,
            "portainer_url": "http://portainer", "portainer_token": "t", "npm_url": "http://npm", "npm_user": "u@x.example", "npm_password": "p"}


def zipped(files, **kinds):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, content in files.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = kinds.get(name.replace(".", "_"), 0o100644) << 16
            z.writestr(info, content)
    return out.getvalue()


def names(data):
    out = io.BytesIO()
    zip_to_tar(data, "releases/1", out)
    out.seek(0)
    with tarfile.open(fileobj=out) as t:
        return t.getnames()


def test_files_of_a_zip():
    assert names(zipped({"index.html": "x", "a/b.css": "y", ".DS_Store": "", "__MACOSX/index.html": "", ".well-known/x": "1"})) == \
        ["releases/1/.well-known/x", "releases/1/a/b.css", "releases/1/index.html"]
    assert names(zipped({"site/index.html": "x", "site/a.js": "y", "__MACOSX/site/x": ""})) == ["releases/1/a.js", "releases/1/index.html"]


@pytest.mark.parametrize("data", [
    b"no zip", zipped({"a.html": "x"}), zipped({"index.html": "x", "../up.html": "y"}), zipped({"index.html": "x", "/etc/passwd": "y"}),
    zipped({"index.html": "x", "a\\..\\..\\b": "y"}), zipped({"index.html": "x", "link": "/etc/passwd"}, link=0o120777)])
def test_what_is_no_website(data):
    with pytest.raises(HostingError) as e:
        names(data)
    assert e.value.code == "files"


def test_a_zip_that_grows_is_refused(monkeypatch):
    monkeypatch.setattr(mod, "MAX_UNPACKED", 1000)
    with pytest.raises(HostingError, match="unpacked"):
        names(zipped({"index.html": "x" * 600, "a.html": "x" * 600}))
    monkeypatch.setattr(mod, "MAX_FILES", 1)
    with pytest.raises(HostingError, match="files"):
        names(zipped({"index.html": "x", "a.html": "x"}))


class Reply:
    def __init__(self, status, data=None):
        self.status_code, self.data = status, data
        self.content = json.dumps(data).encode() if data is not None else b""

    def json(self):
        return json.loads(self.content)


class Services:
    """Portainer and the proxy manager, as far as they are used here."""

    def __init__(self):
        self.stacks, self.hosts, self.certs, self.calls, self.files, self.old = [], [], [], [], {}, False
        self.fail = {}
        self.slow = 0  # so many questions until a stack is up
        self.n = 0

    def request(self, method, url, json=None, params=None, headers=None, **k):
        path = url.split("/api", 1)[1]
        self.calls.append((method, path, json))
        for start, reply in self.fail.items():
            if f"{method} {path}".startswith(start):
                return reply
        self.n += 1
        if url.startswith("http://portainer"):
            assert headers == {"X-API-Key": "t"}
            return self.portainer(method, path, json, params)
        if path == "/tokens":
            return Reply(200, {"token": "jwt"}) if json == {"identity": "u@x.example", "secret": "p"} else Reply(401, {})
        assert headers == {"Authorization": "Bearer jwt"}
        return self.npm(method, path, json)

    def portainer(self, method, path, body, params):
        if path == "/endpoints":
            return Reply(200, [{"Id": 3, "Type": 1}, {"Id": 4, "Type": 2}])
        if path == "/stacks":
            return Reply(200, self.stacks)
        assert method == "GET" or params == {"endpointId": 3}
        if "/create/" in path:
            s = {"Id": self.n, "Name": body["name"], "EndpointId": 3, "Status": 1, "Env": [], "EntryPoint": body.get("composeFile"),
                 "GitConfig": {"URL": body.get("repositoryURL")}}
            self.stacks.append(s)
            self.files[s["Id"]] = body.get("stackFileContent")
            return Reply(200, s)
        s = next(x for x in self.stacks if x["Id"] == int(path.split("/")[2]))
        if method == "GET" and not path.endswith("/file"):
            self.slow -= 1
            return Reply(200, {**s, "Status": 3 if self.slow > 0 else 1})
        if path.endswith("/file"):
            return Reply(200, {"StackFileContent": self.files[s["Id"]]})
        if path.endswith(("/start", "/stop")):
            s["Status"] = 1 if path.endswith("/start") else 2
        elif method == "DELETE":
            self.stacks.remove(s)
            return Reply(204)
        elif "stackFileContent" in body:
            self.files[s["Id"]] = body["stackFileContent"]
        return Reply(200, {**s, "Status": 3} if self.slow else s)

    def npm(self, method, path, body):
        kind, _, rest = path.removeprefix("/nginx/").partition("/")
        items = self.certs if kind == "certificates" else self.hosts
        if method == "GET":
            return Reply(200, items)
        if method == "POST" and not rest:
            if kind == "certificates" and self.old and "letsencrypt_agree" not in body["meta"]:
                return Reply(400, {"error": {"message": "data/meta must have required property 'letsencrypt_agree'"}})
            items.append({**body, "id": self.n, "enabled": True})
            return Reply(201, items[-1])
        x = next(i for i in items if i["id"] == int(rest.split("/")[0]))
        if method == "DELETE":
            items.remove(x)
        elif method == "PUT":
            x.update(body)
        elif rest.endswith(("/enable", "/disable")):
            x["enabled"] = rest.endswith("/enable")
        return Reply(200, True)

    def made(self, *kinds):
        return [f"{m} {p}" for m, p, _ in self.calls if m in kinds and p != "/tokens"]


@pytest.fixture
def site(muffin, monkeypatch):  # noqa: F811
    core, c, d, _ = muffin
    core.muffin.url, core.muffin.secret = "https://muffin.example/dockbare", "s3cret"
    core.manager.settings.hosting = dict(SETTINGS)
    h = core.muffin.hosting = Hosting(core.manager, core.muffin)
    s = Services()
    monkeypatch.setattr(mod.requests, "request", s.request)
    monkeypatch.setattr(mod, "_addresses", lambda n: {"5.5.5.5"} if n.endswith(".lab") else set() if n == "none.example" else {"6.6.6.6"})
    monkeypatch.setattr(h, "_download", lambda url: zipped({"index.html": url}))
    docker = core.manager.docker
    monkeypatch.setattr(docker, "site_containers", lambda p: [
        {"id": f"c-{x['Name']}", "name": x["Name"], "state": "running", "project": x["Name"], "service": "web"}
        for x in s.stacks if x["Status"] == 1 and p in (None, x["Name"])], raising=False)
    s.connected, s.shown, s.runs = [], [], []
    up = {"running": True, "started": "1", "restarts": 0, "exit_code": 0, "error": ""}
    monkeypatch.setattr(docker, "container_run", lambda cid: s.runs.pop(0) if s.runs else up, raising=False)
    monkeypatch.setattr(docker, "containers_of_image", lambda part: [{"name": "npm", "networks": ["web"]}], raising=False)
    monkeypatch.setattr(docker, "own_networks", lambda: ["dockbare_default"], raising=False)
    monkeypatch.setattr(docker, "container_logs", lambda cid, tail: [(1.0, "exec /usr/bin/caddy: operation not permitted")], raising=False)
    monkeypatch.setattr(h, "steady", 0)
    monkeypatch.setattr(h, "pause", 0)
    monkeypatch.setattr(docker, "connect_network", lambda *a: s.connected.append(a), raising=False)
    monkeypatch.setattr(docker, "remove_volume", docker.vols.discard, raising=False)
    monkeypatch.setattr(h.portainer, "pause", 0)
    monkeypatch.setattr(docker, "switch_release", lambda *a: s.shown.append(a), raising=False)
    s.kept = []
    monkeypatch.setattr(docker, "keep_draft", s.kept.append, raising=False)
    monkeypatch.setattr(docker, "restore_archive", lambda v, t, clear=True: s.shown.append((v, b"".join(t))), raising=False)

    def job(action, **a):
        return h.do({"id": 1, "action": action, "args": {"slug": "anna", "source": "files", "service": "web", "port": 80, **a}})
    return core, h, s, job


def test_publishing_files(site):
    core, h, s, job = site
    assert job("publish", number=2, url="https://muffin.example/x") == {"ok": True, "address": "https://anna.test.lab", "id": 1}
    assert core.manager.docker.volume_exists("muffin_anna") and s.shown[-1] == ("muffin_anna", "2", "current")
    compose = s.files[s.stacks[0]["Id"]]
    assert s.stacks[0]["Name"] == "muffin-anna" and 'name: "muffin_anna"' in compose and 'aliases: ["muffin-anna"]' in compose
    assert "no-new-privileges" not in compose
    assert s.connected == [("c-muffin-anna", "proxy", "muffin-anna")]
    host = s.hosts[0]
    assert (host["domain_names"], host["forward_host"], host["forward_port"], host["ssl_forced"]) == (["anna.test.lab"], "muffin-anna", 80, True)
    assert host["certificate_id"] == s.certs[0]["id"] and s.certs[0]["meta"] == {}
    # the next release changes nothing but the files
    s.calls.clear()
    assert job("publish", number=3, url="https://muffin.example/y")["ok"] and s.shown[-1] == ("muffin_anna", "3", "current")
    assert s.made("POST", "PUT", "DELETE") == []
    assert h.states() == {"anna": "running"}


def by_name(s, name):
    return next(h for h in s.hosts if name in h["domain_names"])


def test_a_draft_does_not_touch_the_website(site):
    core, h, s, job = site
    assert job("publish", number=1, url="x", target="draft") == {"ok": True, "address": "https://anna.test.lab", "id": 1}
    assert s.shown[-1] == ("muffin_anna", "draft-1", "draft") and by_name(s, "anna.test.lab")["forward_port"] == 81
    r = job("live", number=1, url="x", domains=["anna.lab", "www.anna.lab"], draft_on=False)
    assert r["ok"] and r["service"].startswith("check:")
    assert s.shown[-1] == ("muffin_anna", "1", "current")
    assert by_name(s, "anna.lab")["forward_port"] == 80 and by_name(s, "anna.test.lab")["enabled"] is False
    s.shown.clear()
    assert job("publish", number=2, url="x", target="draft")["ok"], "the next draft is online again"
    assert [x for x in s.shown if len(x) == 3] == [("muffin_anna", "draft-2", "draft")] and by_name(s, "anna.test.lab")["enabled"]
    assert job("publish", number=1, url="x", target="live") == {"ok": True, "id": 1}, "only the files once more"
    assert job("publish", number=1, url="x", target="both")["error"] == "unknown"


def test_a_website_from_before_keeps_its_draft(site):
    core, h, s, job = site
    job("publish", number=1, url="x")
    assert by_name(s, "anna.test.lab")["forward_port"] == 80
    assert job("live", number=2, url="x", domains=["anna.lab"])["ok"]
    assert s.kept == ["muffin_anna"] and by_name(s, "anna.test.lab")["forward_port"] == 81


def test_nothing_changes_while_the_entry_is_missing(site):
    core, h, s, job = site
    job("publish", number=1, url="x", target="draft")
    s.calls.clear(), s.shown.clear()
    assert job("live", number=1, url="x", domains=["none.example"])["error"] == "dns"
    assert s.shown == [] and s.made("POST", "PUT", "DELETE") == []
    assert job("live", number=1, url="x", domains=[])["error"] == "unknown"


def test_another_address_for_the_draft(site):
    core, h, s, job = site
    job("publish", number=1, url="x", target="draft")
    r = job("draft", draft_names=["cafe.test.lab", "anna.test.lab"])
    assert r["address"] == "https://cafe.test.lab" and len(s.hosts) == 1 and len(s.certs) == 1
    assert job("draft", draft_names=["neu.cafe.lab"])["ok"], "also one of its own"
    assert s.hosts[0]["domain_names"] == ["neu.cafe.lab"] and h._own_hosts("anna") == (s.hosts[0], None)
    assert job("draft", draft_names=["neu.cafe.lab"], draft_on=False) == {"ok": True, "id": 1}
    assert s.hosts[0]["enabled"] is False and len(s.certs) == 1
    assert job("draft", draft_names=["neu.cafe.lab"])["ok"] and s.hosts[0]["enabled"]
    s.hosts.append({"id": 99, "domain_names": ["shop.lab"], "forward_host": "shop"})
    assert job("draft", draft_names=["shop.lab"])["error"] == "taken"
    assert job("draft", draft_names=["x; y"])["error"] == "unknown"
    assert job("remove")["ok"] and [x["id"] for x in s.hosts] == [99]


def test_the_check_and_the_backup_can_be_off(site, monkeypatch):
    core, h, s, job = site
    monkeypatch.setattr(core.manager.stacks, "run_now", lambda name: None)
    on_server(core, container("web-1", volumes=["muffin_anna"], project="muffin-anna"))
    r = job("live", number=1, url="x", domains=["anna.lab"], watch=False, backup=False)
    assert r["ok"] and r["service"] is None and core.uptime.checks() == [] and core.manager.stacks.list_schedules() == []
    assert job("services", domains=["anna.lab"])["service"] and core.uptime.checks() and core.manager.stacks.get("muffin-anna")
    assert job("services", domains=["anna.lab"], watch=False, backup=False)["ok"]
    assert core.uptime.checks() == [] and core.manager.stacks.list_schedules() == []


def test_a_container_that_keeps_crashing_is_not_online(site):
    core, h, s, job = site
    # it is "running" for a moment each time, which one look would take for good
    h.steady = 60
    s.runs = [{"running": n % 2 == 0, "started": str(n), "restarts": 3 + n, "exit_code": 255, "error": ""} for n in range(9)]
    r = job("publish", number=1, url="x")
    assert r["error"] == "service" and "exit code 255" in r["detail"] and "operation not permitted" in r["detail"]
    assert s.hosts == [] and s.connected == [], "no address leads to it"


def test_restarts_from_before_do_not_count(site):
    core, h, s, job = site
    s.runs = [{"running": True, "started": "1", "restarts": 40, "exit_code": 0, "error": ""}] * 2
    assert job("publish", number=1, url="x")["ok"]


def test_a_proxy_that_does_not_answer_is_found_out_first(site, monkeypatch):
    core, h, s, job = site
    for error, said in ((mod.requests.ConnectionError("Failed to resolve 'npm'"), "The name in npm is not known here"),
                        (mod.requests.ConnectionError("[Errno 111] Connection refused"), "Nothing listens at npm"),
                        (mod.requests.ConnectTimeout(), "No answer from npm in time")):
        def request(method, url, error=error, **k):
            raise error
        monkeypatch.setattr(mod.requests, "request", request)
        r = job("publish", number=1, url="x")
        assert r["error"] == "proxy" and said in r["detail"]
        assert "It runs as “npm” in: web. Dockbare is in: dockbare_default." in r["detail"]
    assert s.stacks == [] and s.shown == [], "nothing was put on the server"


def test_older_proxy_managers_want_an_address_for_certificates(site):
    core, h, s, job = site
    s.old = True
    assert job("publish", number=1, url="x")["ok"]
    assert s.certs[0]["meta"] == {"letsencrypt_email": "u@x.example", "letsencrypt_agree": True, "dns_challenge": False}


def test_publishing_from_a_repository(site):
    core, h, s, job = site
    git = {"source": "git", "repo": "https://git.example/studio/shop", "ref": "refs/heads/main", "compose_file": "docker-compose.yml", "port": 3000}
    assert job("publish", **git)["ok"]
    body = next(b for m, p, b in s.calls if p.endswith("/repository"))
    assert body == {"name": "muffin-anna", "repositoryURL": git["repo"], "repositoryReferenceName": "refs/heads/main", "composeFile": "docker-compose.yml",
                    "repositoryAuthentication": False}
    assert s.hosts[0]["forward_port"] == 3000 and s.shown == []
    s.stacks[0]["Env"] = [{"name": "KEY", "value": "1"}]
    s.calls.clear()
    assert job("publish", **{**git, "ref": "refs/tags/v1"})["ok"]
    [(m, p, body)] = [c for c in s.calls if "/git/" in c[1]]
    assert body["repositoryReferenceName"] == "refs/tags/v1" and body["env"] == [{"name": "KEY", "value": "1"}]
    # the new containers come after the answer
    s.slow = 3
    assert job("publish", **git)["ok"] and s.slow == 0
    s.fail["PUT /stacks"] = Reply(200, {"Id": 1, "Status": 4, "DeploymentStatus": [{"Status": 3}, {"Status": 4, "Message": "build failed"}]})
    assert job("publish", **git)["detail"] == "Portainer: build failed"
    s.fail.clear()
    for bad in ({"repo": "https://git.example/studio-evil/x"}, {"repo": "https://git.example/studio/../evil"}, {"repo": "https://u:p@git.example/studio/x"}, {"repo": None}):
        assert job("publish", **{**git, **bad})["error"] == "git_not_allowed"
    for bad in ({"ref": "main"}, {"ref": "refs/heads/../x"}, {"compose_file": "../x"}, {"compose_file": "/etc/x"}):
        assert job("publish", **{**git, **bad})["error"] == "unknown"
    assert job("publish", **{**git, "service": "api"})["error"] == "service"


def test_the_real_address(site):
    core, h, s, job = site
    job("publish", number=1, url="x")
    assert job("domain", domains=["anna.example"]) == {"ok": False, "error": "dns", "detail": "anna.example: 6.6.6.6 → 5.5.5.5", "id": 1}
    assert job("domain", domains=["none.example"])["detail"] == "none.example: - → 5.5.5.5"
    done = job("domain", domains=["anna.lab", "www.anna.lab"])
    key = done["service"]
    assert done["ok"] and [x["url"] for x in core.uptime.checks()] == ["https://anna.lab/"] and key == f"check:{core.uptime.checks()[0]['id']}"
    assert len(s.hosts) == 2 and len(s.certs) == 2
    # another address: the old certificate goes, the check stays the same one
    assert job("domain", domains=["neu.lab"])["service"] == key
    assert [x["domain_names"] for x in s.hosts] == [["anna.test.lab"], ["neu.lab"]] == [x["domain_names"] for x in s.certs]
    assert job("domain", domains=["x.test.lab"])["error"] == "taken"
    s.hosts.append({"id": 99, "domain_names": ["shop.lab"], "forward_host": "shop"})
    assert job("domain", domains=["shop.lab"])["error"] == "taken"
    # a certificate that is refused leaves everything as it is
    s.fail["POST /nginx/certificates"] = Reply(500, {"error": {"message": "too many failures"}})
    r = job("domain", domains=["andere.lab"])
    assert r["error"] == "certificate" and "too many failures" in r["detail"] and s.hosts[1]["domain_names"] == ["neu.lab"]
    s.fail.clear()
    assert job("domain", domains=[])["ok"] and core.uptime.checks() == [] and len(s.certs) == 1


def test_switching_and_removing(site):
    core, h, s, job = site
    job("publish", number=1, url="x")
    job("domain", domains=["anna.lab"])
    s.stacks.append({"Id": 77, "Name": "shop", "EndpointId": 3, "Status": 1})
    assert job("stop")["ok"] and h.states() == {"anna": "stopped"} and not core.uptime.checks()[0]["enabled"]
    assert job("restart")["error"] == "docker"
    assert job("start")["ok"] and h.states() == {"anna": "running"} and core.uptime.checks()[0]["enabled"]
    s.hosts.append({"id": 99, "domain_names": ["shop.lab"], "forward_host": "shop"})
    assert job("remove") == {"ok": True, "id": 1}
    assert [x["Name"] for x in s.stacks] == ["shop"] and [x["domain_names"] for x in s.hosts] == [["shop.lab"]] and s.certs == []
    assert not core.manager.docker.volume_exists("muffin_anna")
    assert job("remove")["ok"], "again does no harm"
    assert job("start")["error"] == "portainer"
    s.fail["GET /stacks"] = Reply(500, {"message": "x"})
    assert h.states() is None


def on_server(core, *containers):
    core.manager.docker.base.containers = list(containers)
    core.manager.docker.base.vols.update(v for c in containers for v in c["volumes"])


def test_a_backup_comes_with_the_real_address(site, monkeypatch):
    core, h, s, job = site
    m, started = core.manager, []
    monkeypatch.setattr(m.stacks, "run_now", started.append)
    monkeypatch.setattr(m, "list_remotes", lambda *a, **k: [{"id": "r1", "enabled": True}, {"id": "r2", "enabled": False}])
    on_server(core, container("web-1", volumes=["muffin_anna"], project="muffin-anna"))
    job("publish", number=1, url="x")
    assert m.stacks.list_schedules() == [] and started == [], "the test address needs none"
    assert job("domain", domains=["anna.lab"])["ok"]
    [b] = m.stacks.list_schedules()
    assert (b["name"], b["resolved"], b["mode"], b["time"], b["enabled"]) == ("muffin-anna", ["muffin_anna"], "daily", "03:00", True)
    assert b["remotes"] == ["r1"] and b["stop_containers"] is False and started == ["muffin-anna"], "the first one at once"
    # as long as there is no backup, it is tried again
    job("domain", domains=["anna.lab"])
    assert len(started) == 2
    monkeypatch.setattr(m, "list_backups", lambda volume=None: [{"volume": "muffin_anna", "created_at": 1.0}])
    # whatever the studio decides in Dockbare stays
    m.stacks.save("muffin-anna", {"time": "05:00"})
    job("domain", domains=["neu.lab"])
    assert m.stacks.get("muffin-anna")["time"] == "05:00" and len(started) == 2
    m.stacks.delete("muffin-anna")
    job("publish", number=2, url="x")
    assert m.stacks.list_schedules() == []
    # without the address there is nothing to save, and with one it starts again
    job("domain", domains=[])
    job("domain", domains=["anna.lab"])
    assert m.stacks.get("muffin-anna") and len(started) == 3
    job("domain", domains=[])
    assert m.stacks.list_schedules() == []


def test_a_backup_of_a_repository(site, monkeypatch):
    core, h, s, job = site
    m, started = core.manager, []
    monkeypatch.setattr(m.stacks, "run_now", started.append)
    git = {"source": "git", "repo": "https://git.example/studio/shop", "ref": "refs/heads/main", "compose_file": "docker-compose.yml", "port": 3000}
    job("publish", **git)
    assert job("domain", **git, domains=["anna.lab"])["ok"] and m.stacks.list_schedules() == [], "there is nothing to save"
    on_server(core, container("app-1", volumes=["up"], project="muffin-anna"), container("db-1", volumes=["data"], project="muffin-anna", engine="postgres"))
    assert job("publish", **git)["ok"]
    b = m.stacks.get("muffin-anna")
    assert b["resolved"] == ["data", "up"] and b["methods"] == {"data": "dump"} and b["stop_containers"] is True
    assert job("remove")["ok"] and m.stacks.list_schedules() == []


def test_an_own_schedule_is_left_alone(site, monkeypatch):
    core, h, s, job = site
    m = core.manager
    monkeypatch.setattr(m.stacks, "run_now", lambda name: pytest.fail("not asked for"))
    on_server(core, container("web-1", volumes=["muffin_anna"], project="muffin-anna"))
    job("publish", number=1, url="x")
    m.save_schedule("muffin_anna", {"mode": "daily", "time": "01:00"})
    job("domain", domains=["anna.lab"])
    assert m.stacks.list_schedules() == [] and m.get_schedule("muffin_anna")["time"] == "01:00"
    job("domain", domains=[])
    assert m.get_schedule("muffin_anna")


def test_a_backup_that_fails_does_not_stop_the_address(site, monkeypatch):
    core, h, s, job = site

    def refuse(name):
        raise ManagerError("busy")
    monkeypatch.setattr(core.manager.stacks, "run_now", refuse)
    on_server(core, container("web-1", volumes=["muffin_anna"], project="muffin-anna"))
    job("publish", number=1, url="x")
    assert job("domain", domains=["anna.lab"])["ok"]
    assert any(e["kind"] == "hosting.backup" for e in core.manager.list_events())


def test_the_last_backup_of_a_website_is_reported(site, monkeypatch):
    core, h, s, job = site
    monkeypatch.setattr(core.manager.stacks, "run_now", lambda name: None)
    on_server(core, container("web-1", volumes=["muffin_anna"], project="muffin-anna"))
    job("publish", number=1, url="x")
    key = job("domain", domains=["anna.lab"])["service"]
    last = lambda: {x["key"]: x for x in core.muffin.report()["services"]}[key]["last_backup"]  # noqa: E731
    assert last() is None
    monkeypatch.setattr(core.manager, "list_backups", lambda volume=None: [
        {"volume": "muffin_anna", "created_at": 500.0}, {"volume": "muffin_anna", "created_at": 900.0}, {"volume": "other", "created_at": 1.0}])
    assert last() == 900.0


SCRIPT = "https://muffin.example/functions/v1/site-content/" + "a" * 64 + ".js"


def test_a_script_goes_into_every_page(site, monkeypatch):
    core, h, s, job = site
    tag = f'<script src="{SCRIPT}" defer></script>'
    pages = {"index.html": "<head><title>ä</title></HEAD><body></body>", "a/b.HTM": "<body>x</body>", "part.html": "<p>",
             "own.html": f"<head>{tag}</head>", "a.js": "'</head>'"}
    monkeypatch.setattr(h, "_download", lambda url: zipped(pages))
    assert job("publish", number=1, url="x", script=SCRIPT)["script"] is True
    data = next(x[1] for x in s.shown if x[0] == "muffin_anna" and isinstance(x[1], bytes))
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        got = {n.removeprefix("releases/1/"): t.extractfile(n).read().decode() for n in t.getnames()}
    assert got == {"index.html": f"<head><title>ä</title>{tag}\n</HEAD><body></body>", "a/b.HTM": f"<body>x{tag}\n</body>", "part.html": "<p>",
                   "own.html": pages["own.html"], "a.js": "'</head>'"}
    assert "script" not in job("publish", number=2, url="x")
    for bad in ("https://evil.example/x.js", "https://muffin.example.evil/x.js", 'https://muffin.example/x"><b>.js', "https://muffin.example/x.js?a", 5):
        assert job("publish", number=3, url="x", script=bad)["error"] == "files"


def test_only_known_jobs(site):
    core, h, s, job = site
    assert job("exec", command="rm")["error"] == "unknown"
    for bad in ("../x", "a_b", "A", "", None, "a" * 41):
        assert job("remove", slug=bad)["error"] == "unknown"
    for bad in ("80", 0, True, None):
        assert job("publish", number=1, url="x", port=bad)["error"] == "unknown"
    assert job("domain", domains=["anna.lab; x"])["error"] == "unknown" and job("domain", domains="anna.lab")["error"] == "unknown"


def test_files_only_from_muffin(site, monkeypatch):
    core, h, s, job = site
    monkeypatch.undo()
    for bad in ("https://evil.example/x", "http://muffin.example/x", "file:///etc/passwd", None):
        with pytest.raises(HostingError, match="not where Muffin is"):
            h._download(bad)


def test_asking_for_jobs(site, monkeypatch):
    core, h, s, job = site
    sent, secret = [], [b"s3cret"]

    def post(url, data=None, **k):
        sent.append(json.loads(data))
        a = Answer(200)
        a.content, t = json.dumps({"jobs": [{"id": 5, "action": "logs", "args": {"slug": "anna"}}]}).encode(), str(int(time.time()))
        a.json = lambda: json.loads(a.content)
        a.headers = {"X-Muffin-Signature": f"t={t},v1={hmac.new(secret[0], t.encode() + b'.' + a.content, hashlib.sha256).hexdigest()}"}
        return a
    monkeypatch.setattr("dockbare.muffin.requests.post", post)
    secret[0] = b"other"
    assert h.poll() is False and h._jobs.empty()
    secret[0] = b"s3cret"
    assert h.poll() and h.poll() and h._jobs.qsize() == 1, "taken once"
    assert sent[-1]["running"] == [5]
    h.do(h._jobs.get())
    monkeypatch.setattr(h, "_signed", lambda *a: False)
    assert h.poll() is False and [r["id"] for r in sent[-1]["results"]] == [5]
    monkeypatch.undo()
    assert [r["id"] for r in h._results] == [5], "sent again until Muffin has it"


def test_no_method_of_docker_is_defined_twice():
    """The later one would silently replace the other, as once happened to the one for stack backups."""
    import ast
    import inspect

    from dockbare import dockerctl
    for c in ast.walk(ast.parse(inspect.getsource(dockerctl))):
        if isinstance(c, ast.ClassDef):
            seen = [f.name for f in c.body if isinstance(f, ast.FunctionDef) and not f.decorator_list]
            assert len(seen) == len(set(seen)), sorted({n for n in seen if seen.count(n) > 1})


def test_off_without_all_settings(muffin):  # noqa: F811
    core, *_ = muffin
    core.muffin.url, core.muffin.secret = "https://muffin.example/dockbare", "s3cret"
    assert not core.hosting.enabled and core.muffin.report()["hosting"] is None
    core.manager.settings.hosting = {**SETTINGS, "npm_password": None}
    h = Hosting(core.manager, core.muffin)
    assert not h.enabled and h.missing == ["NPM_PASSWORD"]


def test_settings_from_the_environment(monkeypatch, tmp_path):
    for k, v in {"DATA_DIR": tmp_path, "BACKUP_DIR": tmp_path, "HOSTING_DOMAIN": "test.lab", "HOSTING_GIT": "https://a.example/x, http://b.example", "PORTAINER_ENDPOINT": "2"}.items():
        monkeypatch.setenv(f"DOCKBARE_{k}", str(v))
    h = load_settings().hosting
    assert (h["domain"], h["git"], h["portainer_endpoint"], h["check_dns"], h["git_token"]) == ("test.lab", ["https://a.example/x"], 2, True, None)
