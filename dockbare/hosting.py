"""Websites on this server that are looked after from Muffin, a client portal.

Dockbare asks Muffin for jobs every few seconds, so nothing has to be opened up for it. A job is
one of a fixed list (see ``ACTIONS``) and is carried out with Portainer, which runs the containers,
and Nginx Proxy Manager, which has the addresses and certificates. Their logins stay in the .env of
this server. What a job asks for is checked here again, whatever Muffin says: a name of its own for
each website, only the allowed repositories, and never a command.
"""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import logging
import posixpath
import queue
import re
import socket
import tarfile
import tempfile
import threading
import time
import zipfile
from urllib.parse import urlsplit

import requests

from .dockerctl import DockerError
from .manager import Manager, ManagerError
from .uptime import CHECK_PREFIX

log = logging.getLogger("dockbare.hosting")

IDLE = 20           # seconds between two questions
BUSY = 4            # the same while someone is working on a website
BUSY_FOR = 600
SIGNATURE_AGE = 300
MAX_ZIP = 50 * 1024 * 1024
MAX_FILES = 3000
MAX_UNPACKED = 250 * 1024 * 1024
LOG_LINES = 300
STEADY = 5          # seconds a container has to stay up before it counts as started
MAX_RESTARTS = 5
BACKUP_AT = "03:00"

SLUG = re.compile(r"[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?")
DOMAIN = re.compile(r"([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")
GIT_REF = re.compile(r"refs/(heads|tags)/[A-Za-z0-9._/-]{1,200}")
COMPOSE_FILE = re.compile(r"[A-Za-z0-9._-][A-Za-z0-9._/-]{0,199}")
SERVICE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")
NETWORK = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")

# What visitors see and what the client looks at before are two websites in one container, so a new
# draft never changes the website. The draft is never for search engines, whatever its address is.
CADDYFILE = """{
	admin off
	auto_https off
	persist_config off
}
(site) {
	root * /srv/{args[0]}
	encode zstd gzip
	header X-Content-Type-Options nosniff
	header Referrer-Policy strict-origin-when-cross-origin
	header -Server
	@assets path *.woff2 *.webp *.jpg *.jpeg *.png *.svg *.css *.js *.ico
	header @assets Cache-Control "public, max-age=3600"
	@pages not path *.woff2 *.webp *.jpg *.jpeg *.png *.svg *.css *.js *.ico
	header @pages Cache-Control "no-cache"
	try_files {path} {path}/index.html {path}.html
	file_server
	handle_errors {
		@own file /404.html
		handle @own {
			rewrite * /404.html
			file_server
		}
		handle {
			respond "{err.status_code}"
		}
	}
}
:80 {
	@test host *.%(test_domain)s
	header @test X-Robots-Tag "noindex, nofollow"
	import site current
}
:81 {
	header X-Robots-Tag "noindex, nofollow"
	import site draft
}
"""
DRAFT_PORT = 81

# The files are in a volume, so a new release needs no new container.
# Without "no-new-privileges": where Docker itself is confined (snap, LXC), AppArmor then refuses to
# start the program at all (exit code 255). It would add nothing, because the container has no other
# capability than the one for port 80 and cannot gain any.
COMPOSE = """# Written by Dockbare for a website from Muffin. Changes here are overwritten.
services:
  web:
    image: caddy:2-alpine
    command: caddy run --config /srv/Caddyfile --adapter caddyfile
    restart: unless-stopped
    read_only: true
    cap_drop: [ALL]
    cap_add: [NET_BIND_SERVICE]
    mem_limit: 128m
    tmpfs: [/data, /config, /tmp]
    volumes:
      - site:/srv:ro
    environment:
      SETTINGS: "%(settings)s"
    networks:
      proxy:
        aliases: ["%(stack)s"]
volumes:
  site:
    external: true
    name: "%(volume)s"
networks:
  proxy:
    external: true
    name: "%(network)s"
"""


def _why(e: requests.RequestException, url: str) -> str:
    """What is wrong with a connection, so that it can be put right without the log."""
    where, text = urlsplit(url).netloc or url, str(e)
    if isinstance(e, requests.exceptions.SSLError):
        return f"The certificate of {where} is not accepted. DOCKBARE_HOSTING_VERIFY_TLS=false allows it."
    if isinstance(e, requests.Timeout):
        return f"No answer from {where} in time."
    if re.search(r"resolve|Name or service not known|name resolution|nodename", text):
        return f"The name in {where} is not known here. Dockbare has to be in the same Docker network."
    if "refused" in text:
        return f"Nothing listens at {where}. The port is wrong or the service is not running."
    if "unreachable" in text:
        return f"There is no way to {where}."
    return f"{where}: {e.__class__.__name__}"


class HostingError(Exception):
    """``code`` is one Muffin has words for, the text is for the studio."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code, self.detail = code, detail


def _shape(pattern: re.Pattern, value, what: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value) or ".." in value:
        raise HostingError("unknown", f"Not a valid {what}.")
    return value


def stack_name(slug: str) -> str:
    return f"muffin-{slug}"


def volume_name(slug: str) -> str:
    return f"muffin_{slug}"


# ---------------------------------------------------------------- files
def _clean_name(name: str) -> str | None:
    """The path inside the website. None for what is left out, such as the extras of macOS."""
    name = name.replace("\\", "/")
    if name.startswith("/") or "\0" in name or re.match(r"[A-Za-z]:", name) or ".." in name.split("/"):
        raise HostingError("files", f"Path not allowed: {name[:100]}")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or parts[0] == "__MACOSX" or any(p.startswith(".") and p != ".well-known" for p in parts):
        return None
    return posixpath.join(*parts)


def with_script(page: bytes, script: str) -> bytes:
    """The page with a script of Muffin in it, unless it is there already."""
    if script.encode() in page:
        return page
    for end in (rb"</head\s*>", rb"</body\s*>"):
        if m := re.search(end, page, re.IGNORECASE):
            return page[:m.start()] + f'<script src="{script}" defer></script>\n'.encode() + page[m.start():]
    return page


def zip_to_tar(data: bytes, folder: str, out, script: str = "") -> int:
    """Write the files of a ZIP as a tar below ``folder``. Returns how many there are."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        infos = [i for i in archive.infolist() if not i.is_dir()]
    except (zipfile.BadZipFile, ValueError) as e:
        raise HostingError("files", "This is not a readable ZIP file.") from e
    if len(infos) > MAX_FILES:
        raise HostingError("files", f"More than {MAX_FILES} files.")
    files: dict[str, zipfile.ZipInfo] = {}
    for i in infos:
        if (i.external_attr >> 16) & 0o170000 not in (0, 0o100000):
            raise HostingError("files", f"Only files are allowed: {i.filename[:100]}")
        if name := _clean_name(i.filename):
            files[name] = i
    # Someone packed the folder and not what is in it.
    if "index.html" not in files:
        tops = {n.split("/", 1)[0] for n in files}
        if len(tops) == 1 and f"{next(iter(tops))}/index.html" in files:
            files = {n.split("/", 1)[1]: i for n, i in files.items()}
    if "index.html" not in files:
        raise HostingError("files", "There is no index.html.")
    left = MAX_UNPACKED
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, info in sorted(files.items()):
            try:
                with archive.open(info) as f:
                    content = f.read(left + 1)  # the size it claims may be wrong
            except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, OSError, ValueError) as e:
                raise HostingError("files", f"Cannot read {name[:100]}.") from e
            left -= len(content)
            if left < 0:
                raise HostingError("files", f"More than {MAX_UNPACKED // 1024 // 1024} MB unpacked.")
            if script and name.lower().endswith((".html", ".htm")):
                content = with_script(content, script)
            _add(tar, f"{folder}/{name}", content)
    return len(files)


def _add(tar: tarfile.TarFile, name: str, content: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size, info.mode, info.mtime = len(content), 0o644, int(time.time())
    tar.addfile(info, io.BytesIO(content))


# ---------------------------------------------------------------- Portainer
class Portainer:
    pause = 1.0

    def __init__(self, url: str, token: str, endpoint: int | None = None, verify: bool = True):
        self.url, self.verify, self._endpoint = url.rstrip("/"), verify, endpoint
        self._headers = {"X-API-Key": token}

    def _call(self, method: str, path: str, *, body=None, timeout: int = 60, **params):
        try:
            r = requests.request(method, f"{self.url}/api{path}", json=body, params=params or None, headers=self._headers,
                                 timeout=timeout, verify=self.verify, allow_redirects=False)
        except requests.RequestException as e:
            raise HostingError("portainer", f"Portainer does not answer. {_why(e, self.url)}") from e
        if r.status_code // 100 != 2:
            try:
                d = r.json()
                text = " ".join(str(d.get(k) or "") for k in ("message", "details")).strip()
            except (ValueError, AttributeError):
                text = ""
            raise HostingError("portainer", f"Portainer: {r.status_code} {text}"[:900])
        return r.json() if r.content else None

    @property
    def endpoint(self) -> int:
        if self._endpoint is None:
            # 1 is Docker over its socket, which is this server.
            found = [e for e in self._call("GET", "/endpoints") or [] if e.get("Type") == 1]
            if len(found) != 1:
                raise HostingError("portainer", f"Portainer has {len(found)} local environments. Set DOCKBARE_PORTAINER_ENDPOINT.")
            self._endpoint = int(found[0]["Id"])
        return self._endpoint

    def stacks(self) -> dict[str, dict]:
        """Only the ones from here, whatever else there is."""
        return {s["Name"]: s for s in self._call("GET", "/stacks") or []
                if s.get("EndpointId") == self.endpoint and str(s.get("Name", "")).startswith("muffin-")}

    def _settle(self, stack: dict | None, timeout: float = 1800) -> None:
        """Newer versions answer before the containers are there: 3 is still at it, 4 went wrong."""
        until = time.time() + timeout
        while stack and stack.get("Status") in (3, 4):
            if stack["Status"] == 4:
                said = [str(d.get("Message") or "") for d in stack.get("DeploymentStatus") or []]
                raise HostingError("portainer", f"Portainer: {' '.join(x for x in said if x) or 'the stack did not start'}"[:900])
            if time.time() > until:
                raise HostingError("portainer", "Portainer is still not done with the stack.")
            time.sleep(self.pause)
            stack = self._call("GET", f"/stacks/{stack['Id']}")

    def put_file(self, name: str, content: str) -> None:
        s = self.stacks().get(name)
        if s is None:
            self._settle(self._call("POST", "/stacks/create/standalone/string", body={"name": name, "stackFileContent": content}, timeout=600, endpointId=self.endpoint))
            return
        if s.get("Status") not in (1, 2) or (self._call("GET", f"/stacks/{s['Id']}/file") or {}).get("StackFileContent") != content:
            self._settle(self._call("PUT", f"/stacks/{s['Id']}", body={"stackFileContent": content, "env": s.get("Env") or [], "prune": True}, timeout=600, endpointId=self.endpoint))
        else:
            self.switch(s, on=True)

    def put_git(self, name: str, repo: str, ref: str, compose_file: str, login: tuple[str, str] | None) -> None:
        s = self.stacks().get(name)
        access = {"repositoryAuthentication": login is not None}
        if login:
            access.update({"repositoryUsername": login[0], "repositoryPassword": login[1]})
        if s is not None and ((s.get("GitConfig") or {}).get("URL") != repo or s.get("EntryPoint") != compose_file):
            # Portainer cannot change these. The volumes stay.
            self.delete(s)
            s = None
        if s is None:
            self._settle(self._call("POST", "/stacks/create/standalone/repository", timeout=1800, endpointId=self.endpoint,
                                    body={"name": name, "repositoryURL": repo, "repositoryReferenceName": ref, "composeFile": compose_file, **access}))
            return
        # What was entered in Portainer, such as passwords, stays.
        self._settle(self._call("PUT", f"/stacks/{s['Id']}/git/redeploy", timeout=1800, endpointId=self.endpoint,
                                body={"repositoryReferenceName": ref, "env": s.get("Env") or [], "prune": True, "pullImage": True, **access}))

    def switch(self, stack: dict, *, on: bool) -> None:
        if (stack.get("Status") == 1) != on:
            self._settle(self._call("POST", f"/stacks/{stack['Id']}/{'start' if on else 'stop'}", timeout=600, endpointId=self.endpoint))

    def delete(self, stack: dict) -> None:
        self._call("DELETE", f"/stacks/{stack['Id']}", timeout=600, endpointId=self.endpoint)


# ---------------------------------------------------------------- Nginx Proxy Manager
class ProxyManager:
    def __init__(self, url: str, user: str, password: str, verify: bool = True):
        self.url, self.user, self.password, self.verify = url.rstrip("/"), user, password, verify
        self._token, self._until = "", 0.0

    def _request(self, method: str, path: str, body=None, timeout: int = 60, headers: dict | None = None):
        try:
            return requests.request(method, f"{self.url}/api{path}", json=body, headers=headers, timeout=timeout, verify=self.verify, allow_redirects=False)
        except requests.RequestException as e:
            raise HostingError("proxy", f"Nginx Proxy Manager does not answer. {_why(e, self.url)}") from e

    @staticmethod
    def _message(r) -> str:
        try:
            return str((r.json().get("error") or {}).get("message") or "")[:800]
        except (ValueError, AttributeError):
            return ""

    def _login(self) -> dict:
        if time.time() > self._until:
            r = self._request("POST", "/tokens", {"identity": self.user, "secret": self.password})
            token = r.json().get("token") if r.status_code == 200 else None
            if not token:
                raise HostingError("proxy", f"Nginx Proxy Manager refuses the login: {r.status_code} {self._message(r)}"
                                   + (" An account with a second factor does not work here." if r.status_code == 200 else ""))
            self._token, self._until = token, time.time() + 3600
        return {"Authorization": f"Bearer {self._token}"}

    def _call(self, method: str, path: str, body=None, *, code: str = "proxy", timeout: int = 60):
        r = self._request(method, path, body, timeout, self._login())
        if r.status_code // 100 != 2:
            raise HostingError(code, f"Nginx Proxy Manager: {r.status_code} {self._message(r)}")
        return r.json() if r.content else None

    def hosts(self) -> list[dict]:
        return self._call("GET", "/nginx/proxy-hosts") or []

    def certificate(self, names: list[str]) -> int:
        """The one for exactly these names, or a new one. It is renewed by the proxy manager."""
        for c in self._call("GET", "/nginx/certificates") or []:
            if c.get("provider") == "letsencrypt" and set(c.get("domain_names") or []) == set(names):
                return int(c["id"])
        want = {"provider": "letsencrypt", "domain_names": names, "meta": {}}
        r = self._request("POST", "/nginx/certificates", want, 300, self._login())
        if r.status_code == 400 and "letsencrypt" in self._message(r):
            # Versions that ask for them with each certificate. Newer ones refuse them.
            want["meta"] = {"letsencrypt_email": self.user, "letsencrypt_agree": True, "dns_challenge": False}
            r = self._request("POST", "/nginx/certificates", want, 300, self._login())
        if r.status_code // 100 != 2:
            raise HostingError("certificate", f"No certificate for {', '.join(names)}: {r.status_code} {self._message(r)}")
        return int(r.json()["id"])

    def put_host(self, names: list[str], forward: str, port: int, *, old: dict | None) -> int:
        """Certificate first, so an address that works goes on working when that fails. Returns its id."""
        for h in self.hosts():
            if set(h.get("domain_names") or []) & set(names) and (old is None or h["id"] != old["id"]):
                raise HostingError("taken", f"{', '.join(h['domain_names'])} is used for {h.get('forward_host')} in Nginx Proxy Manager.")
        want = {"domain_names": names, "forward_scheme": "http", "forward_host": forward, "forward_port": port,
                "certificate_id": self.certificate(names), "ssl_forced": True, "http2_support": True, "block_exploits": True,
                "allow_websocket_upgrade": True}
        if old is None:
            old = self._call("POST", "/nginx/proxy-hosts", {**want, "caching_enabled": False, "access_list_id": 0, "advanced_config": "", "meta": {}, "locations": []})
        elif any(old.get(k) not in (v, int(v) if isinstance(v, bool) else v) for k, v in want.items()) or not old.get("enabled"):
            self._call("PUT", f"/nginx/proxy-hosts/{old['id']}", want)
            if not old.get("enabled"):
                self._call("POST", f"/nginx/proxy-hosts/{old['id']}/enable")
        return int(old["id"])

    def disable_host(self, host: dict) -> None:
        """The certificate stays, so it is back at once. Let's Encrypt gives out only a few a week."""
        if host.get("enabled"):
            self._call("POST", f"/nginx/proxy-hosts/{host['id']}/disable")

    def drop_certificate(self, cert: int | None) -> None:
        """Only if no address uses it any more."""
        if cert and not any(h.get("certificate_id") == cert for h in self.hosts()):
            try:
                self._call("DELETE", f"/nginx/certificates/{cert}", timeout=120)
            except HostingError as e:
                log.warning("Certificate %s stays: %s", cert, e.detail)

    def delete_host(self, host: dict) -> None:
        self._call("DELETE", f"/nginx/proxy-hosts/{host['id']}")
        self.drop_certificate(host.get("certificate_id"))


# ---------------------------------------------------------------- the jobs
class Hosting:
    steady, pause = float(STEADY), 1.0

    def __init__(self, manager: Manager, muffin):
        self.m, self.muffin = manager, muffin
        s = manager.settings.hosting
        self.test_domain = (s.get("domain") or "").strip().lower().strip(".")
        self.network = s.get("network") or ""
        self.git = [g if g.endswith("/") else g + "/" for g in s.get("git") or []]
        self.git_login = (s["git_user"], s["git_token"]) if s.get("git_token") else None
        self.check_dns = bool(s.get("check_dns", True))
        self.portainer = Portainer(s.get("portainer_url") or "", s.get("portainer_token") or "", s.get("portainer_endpoint"), bool(s.get("verify_tls", True)))
        self.proxy = ProxyManager(s.get("npm_url") or "", s.get("npm_user") or "", s.get("npm_password") or "", bool(s.get("verify_tls", True)))
        self.missing = [n for n, v in (("HOSTING_DOMAIN", self.test_domain), ("HOSTING_NETWORK", self.network), ("PORTAINER_URL", self.portainer.url),
                                       ("PORTAINER_TOKEN", s.get("portainer_token")), ("NPM_URL", self.proxy.url), ("NPM_USER", self.proxy.user),
                                       ("NPM_PASSWORD", self.proxy.password)) if not v]
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._jobs: queue.Queue = queue.Queue()
        self._running: set[int] = set()
        self._results: list[dict] = []
        self._busy_until = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.muffin.enabled and not self.missing and DOMAIN.fullmatch(self.test_domain) and NETWORK.fullmatch(self.network))

    def start(self, background: bool = True) -> None:
        if self.test_domain and not self.enabled:
            log.error("Websites from Muffin are switched off. Missing or wrong: %s", ", ".join(f"DOCKBARE_{n}" for n in self.missing) or
                      ("DOCKBARE_MUFFIN_URL and DOCKBARE_MUFFIN_SECRET" if not self.muffin.enabled else "DOCKBARE_HOSTING_DOMAIN or DOCKBARE_HOSTING_NETWORK"))
        if self.enabled and background:
            threading.Thread(target=self._ask, name="dockbare-hosting", daemon=True).start()
            threading.Thread(target=self._work, name="dockbare-hosting-jobs", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _ask(self) -> None:
        self._stop.wait(10)
        while not self._stop.is_set():
            try:
                self.poll()
            except Exception:  # noqa: BLE001
                log.exception("Asking Muffin for jobs failed")
            self._stop.wait(BUSY if time.time() < self._busy_until else IDLE)

    def _work(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._jobs.get(timeout=1)
            except queue.Empty:
                continue
            self.do(job)

    # ------------------------------------------------------------ talking to Muffin
    def report(self) -> dict | None:
        """Part of the report: what this server can do and how the websites are."""
        if not self.enabled:
            return None
        return {"test_domain": self.test_domain, "git": self.git, "sites": self.states(),
                # Drafts and the website are apart, and a draft can have another address or none.
                "features": ["live"]}

    def poll(self) -> bool:
        with self._lock:
            results = list(self._results)
            running = sorted(self._running)
        try:
            r = self.muffin.post({"v": 1, "kind": "jobs", "instance": self.muffin._instance_id(), "running": running, "results": results})
        except requests.RequestException as e:
            log.debug("Muffin does not answer: %s", e.__class__.__name__)  # the report says so in the log
            return False
        if r.status_code != 200:
            log.debug("Muffin has no jobs: %s", r.status_code)
            return False
        if not self._signed(r.content, r.headers.get("X-Muffin-Signature") or ""):
            log.error("The answer from Muffin is not signed with DOCKBARE_MUFFIN_SECRET. No job was taken.")
            return False
        with self._lock:
            # Muffin has them now. A lost answer sends them again, which does no harm.
            self._results = [x for x in self._results if x not in results]
            for job in r.json().get("jobs") or []:
                if isinstance(job, dict) and isinstance(job.get("id"), int) and job["id"] not in self._running:
                    self._running.add(job["id"])
                    self._jobs.put(job)
                    self._busy_until = time.time() + BUSY_FOR
        return True

    def _signed(self, body: bytes, header: str) -> bool:
        parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
        stamp = parts.get("t", "")
        if not (stamp.isascii() and stamp.isdigit()) or abs(time.time() - int(stamp)) > SIGNATURE_AGE:
            return False
        expected = hmac.new(self.muffin.secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected.encode(), parts.get("v1", "").encode())

    def do(self, job: dict) -> dict:
        action, args = job.get("action"), job.get("args") if isinstance(job.get("args"), dict) else {}
        try:
            if action not in self.ACTIONS:
                raise HostingError("unknown", "This version of Dockbare does not know the job.")
            slug = _shape(SLUG, args.get("slug"), "name")
            result = {"ok": True, **(self.ACTIONS[action](self, slug, args) or {})}
            if action != "logs":
                self.m.event("success", f"hosting.{action}", f"Website {slug}: {action} done for Muffin")
        except HostingError as e:
            result = {"ok": False, "error": e.code, "detail": e.detail}
        except DockerError as e:
            result = {"ok": False, "error": "docker", "detail": str(e)}
        except Exception as e:  # noqa: BLE001
            log.exception("Job %s failed", job.get("id"))
            result = {"ok": False, "error": "unknown", "detail": e.__class__.__name__}
        if not result["ok"]:
            self.m.event("warning", "hosting.failed", f"Website {args.get('slug')}: {action} failed: {result['detail'] or result['error']}")
        result["id"] = job["id"]
        with self._lock:
            self._running.discard(job["id"])
            self._results.append(result)
            self._busy_until = time.time() + BUSY_FOR
        return result

    # ------------------------------------------------------------ each job
    def _check_proxy(self) -> None:
        """Before anything is changed: without the proxy nobody could open the website."""
        try:
            self.proxy.hosts()
        except HostingError as e:
            if "does not answer" in e.detail and (hint := self._find_proxy()):
                raise HostingError(e.code, f"{e.detail} {hint}") from e
            raise

    def _find_proxy(self) -> str:
        """Where the proxy manager really is, if it runs on this server."""
        try:
            found = self.m.docker.containers_of_image("nginx-proxy-manager")
            own = self.m.docker.own_networks()
        except DockerError:
            return ""
        if not found:
            return "No running container of Nginx Proxy Manager was found on this server."
        return " ".join(f"It runs as “{c['name']}” in: {', '.join(c['networks']) or '-'}." for c in found) + (f" Dockbare is in: {', '.join(own)}." if own else "")

    def _put(self, slug: str, args: dict, folder: str) -> None:
        """The files or the repository, and the container that answers."""
        name = stack_name(slug)
        if args.get("source") == "git":
            repo = args.get("repo")
            if not isinstance(repo, str) or not re.fullmatch(r"https://[^\s@?#]{1,290}", repo) or ".." in repo or not any(repo.startswith(g) for g in self.git):
                raise HostingError("git_not_allowed", "The repository is not below an address in DOCKBARE_HOSTING_GIT.")
            self.portainer.put_git(name, repo, _shape(GIT_REF, args.get("ref"), "branch or tag"),
                                   _shape(COMPOSE_FILE, args.get("compose_file"), "Compose file"), self.git_login)
        else:
            self._put_files(slug, args, folder)
            self.portainer.put_file(name, self._compose(slug))
        self._connect(slug, args)

    @staticmethod
    def _scripted(args: dict) -> dict:
        return {"script": True} if args.get("script") and args.get("source") != "git" else {}

    def publish(self, slug: str, args: dict) -> dict:
        """A draft on its own address. Without "target", from an older Muffin, it is also the website."""
        target = args.get("target")
        if target not in (None, "draft", "live"):
            raise HostingError("unknown", "Not a valid target.")
        self._check_proxy()
        if target == "live":
            self._keep_draft(slug, args)
        self._put(slug, args, "draft" if target == "draft" else "current")
        if target == "live":
            self._move_draft(slug, args)
            return self._scripted(args)
        address = self._put_draft(slug, args, apart=target == "draft")
        self._watch_on(slug, True)  # it may have been stopped
        if self._own_hosts(slug)[1]:
            self._protect(slug, args)  # a repository may have its first volume now
        return {"address": address, **self._scripted(args)}

    def live(self, slug: str, args: dict) -> dict:
        """Everything for the website in one job: the files, its domain, and what runs by itself."""
        names = self._names(args.get("domains"))
        if not names:
            raise HostingError("unknown", "Not without a domain.")
        self._check_proxy()
        # Before anything changes, because the entry may only come in a few days.
        self._look_up(names, f"{slug}.{self.test_domain}")
        self._keep_draft(slug, args)
        self._put(slug, args, "current")
        result = {**self.domain(slug, args), **self._scripted(args)}
        self._move_draft(slug, args)
        return result

    # --- the draft
    def _draft_names(self, slug: str, args: dict) -> list[str]:
        """The first one is the address, the others are from before and still work."""
        names = args.get("draft_names")
        if names is None:
            return [f"{slug}.{self.test_domain}"]
        if not isinstance(names, list) or not 1 <= len(names) <= 10:
            raise HostingError("unknown", "Not a list of names.")
        return [_shape(DOMAIN, n, "domain") for n in names]

    def _put_draft(self, slug: str, args: dict, *, apart: bool) -> str:
        names = self._draft_names(slug, args)
        port = DRAFT_PORT if apart and args.get("source") != "git" else args.get("port")
        host = self._put_host(slug, {**args, "port": port}, names, self._own_hosts(slug)[0])
        self.m.db.set_setting(f"hosting_draft:{slug}", host)
        return f"https://{names[0]}"

    def _keep_draft(self, slug: str, args: dict) -> None:
        """On a server from before, the draft address shows the website. What it shows now stays there."""
        if args.get("source") != "git" and self.m.docker.volume_exists(volume_name(slug)):
            self.m.docker.keep_draft(volume_name(slug))

    def _move_draft(self, slug: str, args: dict) -> None:
        """The website is online by now, so nothing about the draft may fail the job."""
        try:
            test, _ = self._own_hosts(slug)
            if args.get("draft_on") is False:
                if test:
                    self.proxy.disable_host(test)
            elif test and test.get("enabled") and args.get("source") != "git" and test.get("forward_port") != DRAFT_PORT:
                self._put_draft(slug, args, apart=True)
        except HostingError as e:
            self.m.event("warning", "hosting.draft", f"Website {slug}: the address of the draft could not be changed: {e}")

    def draft(self, slug: str, args: dict) -> dict:
        """Another address for the draft, or none for now."""
        if args.get("draft_on") is False:
            if test := self._own_hosts(slug)[0]:
                self.proxy.disable_host(test)
            return {}
        # A website from before shows its draft on the port of the website.
        self._keep_draft(slug, args)
        if args.get("source") != "git":
            self._put_settings(slug)
            self.portainer.put_file(stack_name(slug), self._compose(slug))
            self._connect(slug, args)
        return {"address": self._put_draft(slug, args, apart=True)}

    def _compose(self, slug: str) -> str:
        return COMPOSE % {"stack": stack_name(slug), "volume": volume_name(slug), "network": self.network,
                          # A changed Caddyfile needs a new container.
                          "settings": hashlib.sha256(self._caddyfile().encode()).hexdigest()[:12]}

    def _caddyfile(self) -> str:
        return CADDYFILE % {"test_domain": self.test_domain}

    def _put_files(self, slug: str, args: dict, shown: str) -> None:
        number, volume = args.get("number"), volume_name(slug)
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            raise HostingError("unknown", "Not a valid release.")
        # Apart from each other also when both show the same release, because only one may have the script.
        folder = f"draft-{number}" if shown == "draft" else str(number)
        script = self._script(args.get("script"))
        data = self._download(args.get("url"))
        with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as f:
            zip_to_tar(data, f"releases/{folder}", f, script)
            f.seek(0)
            if not self.m.docker.volume_exists(volume):
                self.m.docker.create_volume(volume)
            self.m.docker.restore_archive(volume, iter(lambda: f.read(256 * 1024), b""), clear=False)
        self._put_settings(slug)
        # In one step, so nobody gets half of each. The one before stays until next time.
        self.m.docker.switch_release(volume, folder, shown)

    def _put_settings(self, slug: str) -> None:
        settings = io.BytesIO()
        with tarfile.open(fileobj=settings, mode="w") as tar:
            _add(tar, "Caddyfile", self._caddyfile().encode())
        self.m.docker.restore_archive(volume_name(slug), iter([settings.getvalue()]), clear=False)

    def _script(self, url) -> str:
        """What Muffin wants in every page, such as for the visitor numbers. Only its own script."""
        if not url:
            return ""
        ours = urlsplit(self.muffin.url)
        if not isinstance(url, str) or not re.fullmatch(re.escape(f"{ours.scheme}://{ours.netloc}/") + r"[A-Za-z0-9/_-]{1,300}\.js", url):
            raise HostingError("files", "The script is not where Muffin is.")
        return url

    def _download(self, url) -> bytes:
        ours, theirs = urlsplit(self.muffin.url), urlsplit(url if isinstance(url, str) else "")
        if (theirs.scheme, theirs.netloc) != (ours.scheme, ours.netloc):
            raise HostingError("files", "The files are not where Muffin is.")
        try:
            with requests.get(url, stream=True, timeout=60, allow_redirects=False) as r:
                if r.status_code != 200:
                    raise HostingError("files", f"The files cannot be loaded: {r.status_code}")
                data = bytearray()
                for chunk in r.iter_content(256 * 1024):
                    data += chunk
                    if len(data) > MAX_ZIP:
                        raise HostingError("files", f"More than {MAX_ZIP // 1024 // 1024} MB.")
                return bytes(data)
        except requests.RequestException as e:
            raise HostingError("files", f"The files cannot be loaded: {e.__class__.__name__}") from e

    def _connect(self, slug: str, args: dict, wait: float = 60) -> None:
        """Wait for the container that answers and let the proxy reach it under the name of the stack."""
        service = _shape(SERVICE, args.get("service") or "web", "service")
        until, first, up = time.time() + wait, {}, {}
        while True:
            found = [c for c in self.m.docker.site_containers(stack_name(slug)) if c["service"] == service]
            if not found and self.m.docker.site_containers(stack_name(slug)):
                raise HostingError("service", f"The Compose file has no service “{service}”.")
            # One that crashes and starts again is "running" now and then, so one look is not enough.
            steady = []
            for c in found:
                run = self.m.docker.container_run(c["id"])
                first.setdefault(c["id"], run["restarts"])
                if c["state"] == "running" and run["running"]:
                    if up.get(c["id"], (None,))[0] != run["started"]:
                        up[c["id"]] = (run["started"], time.time())
                    if time.time() - up[c["id"]][1] >= self.steady:
                        steady.append(c)
                else:
                    up.pop(c["id"], None)
                if run["restarts"] - first[c["id"]] >= MAX_RESTARTS:
                    raise HostingError("service", self._crash(service, c["id"], run))
            if steady:
                break
            if time.time() > until:
                raise HostingError("service", self._crash(service, found[0]["id"], self.m.docker.container_run(found[0]["id"])) if found
                                   else f"The container “{service}” is not running.")
            self._stop.wait(self.pause)
        for c in steady:
            self.m.docker.connect_network(c["id"], self.network, stack_name(slug))

    def _crash(self, service: str, cid: str, run: dict) -> str:
        """With the last lines of its log, which say more than any code."""
        text = f"The container “{service}” does not stay up (exit code {run['exit_code']}, {run['restarts']} restarts)."
        if run["error"]:
            text += f" {run['error'][:200]}"
        try:
            lines = [t[:250] for _, t in self.m.docker.container_logs(cid, tail=5)]
        except DockerError:
            lines = []
        return "\n".join([text, *lines])[:1000]

    def _own_hosts(self, slug: str) -> tuple[dict | None, dict | None]:
        """The one of the draft and the real one, as far as they are there."""
        test, real = None, None
        draft = self.m.db.get_setting(f"hosting_draft:{slug}")
        for h in self.proxy.hosts():
            if h.get("forward_host") == stack_name(slug):
                if h["id"] == draft or f"{slug}.{self.test_domain}" in (h.get("domain_names") or []):
                    test = h
                else:
                    real = h
        return test, real

    def _put_host(self, slug: str, args: dict, names: list[str], old: dict | None) -> int:
        port = args.get("port")
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            raise HostingError("unknown", "Not a valid port.")
        self._look_up(names, f"{slug}.{self.test_domain}")
        host = self.proxy.put_host(names, stack_name(slug), port, old=old)
        if old and set(old.get("domain_names") or []) != set(names):
            self.proxy.drop_certificate(old.get("certificate_id"))
        return host

    def _look_up(self, names: list[str], test: str) -> None:
        """Let's Encrypt only allows a few failures an hour, so look first whether it can work."""
        if not self.check_dns:
            return
        here = _addresses(test)
        if not here:
            raise HostingError("dns", f"{test} has no address. The entry *.{self.test_domain} is missing.")
        for name in names:
            there = _addresses(name)
            if not there & here:
                raise HostingError("dns", f"{name}: {', '.join(sorted(there)) or '-'} → {', '.join(sorted(here))}")

    def _names(self, names) -> list[str]:
        if not isinstance(names, list) or len(names) > 10:
            raise HostingError("unknown", "Not a list of names.")
        names = [_shape(DOMAIN, n, "domain") for n in names]
        if any(n == self.test_domain or n.endswith("." + self.test_domain) for n in names):
            raise HostingError("taken", f"Names below {self.test_domain} are for the test addresses.")
        return names

    def domain(self, slug: str, args: dict) -> dict:
        names = self._names(args.get("domains"))
        _, real = self._own_hosts(slug)
        if not names:
            if real:
                self.proxy.delete_host(real)
            self._watch(slug, None)
            self._unprotect(slug)
            return {}
        self._put_host(slug, args, names, real)
        return self.services(slug, args)

    def services(self, slug: str, args: dict) -> dict:
        """The check from outside and the daily backup. Both are on unless Muffin says otherwise."""
        names = self._names(args.get("domains"))
        if not names:
            raise HostingError("unknown", "Not without a domain.")
        service = self._watch(slug, names[0] if args.get("watch") is not False else None)
        if args.get("backup") is not False:
            self._protect(slug, args)
        else:
            self._unprotect(slug)
        return {"service": service}

    # --- the check from outside, which also tells the client how the website is
    def _watch(self, slug: str, name: str | None) -> str | None:
        setting = f"hosting_check:{slug}"
        cid = self.m.db.get_setting(setting)
        if cid and not self.m.uptime.get_check(cid):
            cid = None
        if name is None:
            if cid:
                self.m.uptime.delete_check(cid)
            self.m.db.set_setting(setting, "")
            return None
        cid = self.m.uptime.save_check({"name": name, "url": f"https://{name}/", "enabled": True}, cid)["id"]
        self.m.db.set_setting(setting, cid)
        return CHECK_PREFIX + cid

    def _watch_on(self, slug: str, on: bool) -> None:
        cid = self.m.db.get_setting(f"hosting_check:{slug}")
        c = self.m.uptime.get_check(cid) if cid else None
        if c and c["enabled"] != on:
            self.m.uptime.save_check({"enabled": on}, cid)

    # --- the daily backup. A website that only has its test address needs none.
    def _volumes(self, slug: str) -> dict:
        return self.m.stacks.projects(max_age=0).get(stack_name(slug)) or {"volumes": [], "engines": {}}

    def _protect(self, slug: str, args: dict) -> None:
        """Once for each website. What was changed or deleted in Dockbare afterwards stays that way."""
        name, setting = stack_name(slug), f"hosting_backup:{slug}"
        try:
            found = self._volumes(slug)
            volumes = found["volumes"]
            if self.m.db.get_setting(setting):
                # The first one failed, so it is made up for. The schedule itself is left as it is.
                if self.m.stacks.get(name) and not self.m.stacks.busy(name) and not any(b["volume"] in volumes for b in self.m.list_backups()):
                    self.m.stacks.run_now(name)
                return
            if not volumes or self.m.stacks.get(name) or any(self.m.stacks.covering(v) or self.m.get_schedule(v) for v in volumes):
                return
            git = args.get("source") == "git"
            self.m.stacks.save(name, {
                "project": name, "volumes": None, "mode": "daily", "time": BACKUP_AT,
                "remotes": [r["id"] for r in self.m.list_remotes() if r["enabled"]],
                # Finished files are only read, so the website stays online meanwhile.
                "stop_containers": git, "methods": {v: "dump" for v in volumes if v in found["engines"]}}, create=True)
            self.m.db.set_setting(setting, True)
            self.m.stacks.run_now(name)
        except (ManagerError, DockerError) as e:
            # The website is online all the same.
            self.m.event("warning", "hosting.backup", f"Website {slug}: the daily backup could not be set up: {e}")

    def _unprotect(self, slug: str) -> None:
        """Only the schedule. Backups that exist stay."""
        if self.m.db.get_setting(f"hosting_backup:{slug}"):
            if self.m.stacks.get(stack_name(slug)):
                self.m.stacks.delete(stack_name(slug))
            self.m.db.set_setting(f"hosting_backup:{slug}", False)

    def last_backups(self) -> dict[str, float]:
        """Key of the check of a website -> when all of its volumes that get backups were last saved."""
        latest: dict[str, float] = {}
        for b in self.m.list_backups():
            latest[b["volume"]] = max(latest.get(b["volume"], 0), b["created_at"])
        if not latest:
            return {}
        out = {}
        try:
            projects = self.m.stacks.projects()
        except DockerError as e:
            log.debug("No volumes of the websites: %s", e)
            return {}
        for row in self.m.db.query("SELECT key FROM settings WHERE key LIKE 'hosting_check:%'"):
            cid = self.m.db.get_setting(row["key"])
            volumes = (projects.get(stack_name(row["key"].split(":", 1)[1])) or {}).get("volumes") or []
            if cid and (at := [latest[v] for v in volumes if v in latest]):
                out[CHECK_PREFIX + cid] = min(at)
        return out

    # --- switching
    def _stack(self, slug: str) -> dict:
        if s := self.portainer.stacks().get(stack_name(slug)):
            return s
        raise HostingError("portainer", f"There is no stack {stack_name(slug)} in Portainer.")

    def start_site(self, slug: str, args: dict) -> None:
        self.portainer.switch(self._stack(slug), on=True)
        self._connect(slug, args)
        self._watch_on(slug, True)

    def stop_site(self, slug: str, args: dict) -> None:
        self._watch_on(slug, False)  # it is meant to be gone
        self.portainer.switch(self._stack(slug), on=False)

    def restart(self, slug: str, args: dict) -> None:
        found = self.m.docker.site_containers(stack_name(slug))
        if not found:
            raise HostingError("docker", "There are no containers. Start the website instead.")
        for c in found:
            # One that finished its work, such as a migration, does not start again.
            if c["state"] != "exited" and not self.m.docker.restart_container(c["id"]):
                raise HostingError("docker", f"{c['name']} did not restart.")
        self._connect(slug, args)

    def logs(self, slug: str, args: dict) -> dict:
        found = self.m.docker.site_containers(stack_name(slug))
        lines = sorted((at, f"{c['service']}: " if len(found) > 1 else "", text)
                       for c in found for at, text in self.m.docker.container_logs(c["id"], tail=LOG_LINES))[-LOG_LINES:]
        return {"output": "\n".join(f"{time.strftime('%d.%m. %H:%M:%S', time.localtime(at))} {who}{text[:500]}" for at, who, text in lines)}

    def remove(self, slug: str, args: dict) -> None:
        for h in self._own_hosts(slug):
            if h:
                self.proxy.delete_host(h)
        self.m.db.set_setting(f"hosting_draft:{slug}", None)
        self._watch(slug, None)
        self._unprotect(slug)
        if s := self.portainer.stacks().get(stack_name(slug)):
            self.portainer.delete(s)
        # The files came from Muffin. Volumes of a stack from a repository are never touched.
        if self.m.docker.volume_exists(volume_name(slug)):
            self.m.docker.remove_volume(volume_name(slug))

    ACTIONS = {"publish": publish, "live": live, "draft": draft, "domain": domain, "services": services, "start": start_site, "stop": stop_site, "restart": restart, "logs": logs, "remove": remove}

    # ------------------------------------------------------------ how they are
    def states(self) -> dict[str, str] | None:
        """None when it cannot be found out, which is something else than down."""
        try:
            stacks = self.portainer.stacks()
            containers = self.m.docker.site_containers(None)
        except (HostingError, DockerError) as e:
            log.warning("The state of the websites is not known: %s", e)
            return None
        up = {c["project"] for c in containers if c["state"] == "running"}
        # 3 is a new version on its way up.
        return {n.removeprefix("muffin-"): "running" if n in up or s.get("Status") == 3 else "stopped" if s.get("Status") == 2 else "down" for n, s in stacks.items()}


def _addresses(name: str) -> set[str]:
    try:
        return {str(a[4][0]) for a in socket.getaddrinfo(name, 443, proto=socket.IPPROTO_TCP)}
    except (OSError, UnicodeError):
        return set()
