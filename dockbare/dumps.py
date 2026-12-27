"""Application-aware backups: PostgreSQL and MySQL/MariaDB dumps, and live copies of SQLite files.

A *dump* backup is a normal archive whose tar holds ``dockbare-dump.json`` (first entry) and one SQL
script per database, cut into 32 MiB parts (``db-01.sql.000``, ``db-01.sql.001``, ...), so
``cat db-01.sql.* | psql`` works without Dockbare. The database tools run inside the database's own
container, which means matching versions, and passwords never leave that container.

*SQLite mode* copies the whole volume while the app keeps running, but takes every SQLite database
through SQLite's online backup API. The result is an ordinary volume archive.
"""
from __future__ import annotations

import io
import itertools
import json
import re
import tarfile
import time
from typing import Iterable, Iterator

MANIFEST = "dockbare-dump.json"
FORMAT = "dockbare-dump"
PART = 32 * 1024 * 1024
ENGINES = {"postgres": "PostgreSQL", "mysql": "MySQL / MariaDB"}


class DumpError(Exception):
    pass


def detect_engine(image: str, env: Iterable[str]) -> str | None:
    """Database engine of a container, from the variables its official image sets (names only)."""
    keys = {e.split("=", 1)[0] for e in env or []}
    name = (image or "").rsplit("/", 1)[-1].lower()
    if "PG_MAJOR" in keys or re.match(r"(postgres|postgis|pgvector|timescaledb)", name):
        return "postgres"
    if keys & {"MYSQL_MAJOR", "MARIADB_VERSION", "MARIADB_MAJOR"} or re.match(r"(mysql|mariadb|percona)", name):
        return "mysql"
    return None


def holds_database(destination: str, env: Iterable[str]) -> bool:
    """Is this mount point where a database keeps its data (and not some other folder of its container)?"""
    pgdata = next((e.split("=", 1)[1] for e in env if e.startswith("PGDATA=")), "")
    homes = [p.rstrip("/") for p in ("/var/lib/postgresql", "/var/lib/mysql", "/bitnami", "/home/postgres", pgdata) if p]
    d = destination.rstrip("/")
    return any(d == h or d.startswith(h + "/") or h.startswith(d + "/") for h in homes) if d else False


# --------------------------------------------------------------- shell snippets (run in the database container)
_PG = 'export PGPASSWORD="${POSTGRES_PASSWORD:-}"; U="${POSTGRES_USER:-postgres}"; '
PG_LIST = _PG + 'exec psql -U "$U" -d template1 -Atc "select datname from pg_database where datallowconn and not datistemplate order by 1"'
PG_VERSION = _PG + 'exec psql -U "$U" -d template1 -Atc "show server_version_num"'
PG_GLOBALS = _PG + 'exec pg_dumpall -U "$U" -l template1 --globals-only'
PG_DUMP = _PG + 'exec pg_dump -U "$U" --clean --if-exists --create -- "$1"'
PG_RESTORE = _PG + 'exec psql -U "$U" -d template1 -q -v ON_ERROR_STOP=1 -o /dev/null'
PG_RESTORE_GLOBALS = _PG + 'exec psql -U "$U" -d template1 -q -v ON_ERROR_STOP=0 -o /dev/null'

_MY = (
    'rd() { eval "v=\\${$1:-}; f=\\${$1_FILE:-}"; if [ -z "$v" ] && [ -n "$f" ] && [ -r "$f" ]; then v=$(cat "$f"); fi; printf %s "$v"; }; '
    'P=$(rd MARIADB_ROOT_PASSWORD); [ -n "$P" ] || P=$(rd MYSQL_ROOT_PASSWORD); U=root; '
    'if [ -z "$P" ] && [ -z "${MYSQL_ALLOW_EMPTY_PASSWORD:-}${MARIADB_ALLOW_EMPTY_ROOT_PASSWORD:-}" ]; then '
    'U=$(rd MARIADB_USER); [ -n "$U" ] || U=$(rd MYSQL_USER); P=$(rd MARIADB_PASSWORD); [ -n "$P" ] || P=$(rd MYSQL_PASSWORD); fi; '
    '[ -n "$U" ] || { echo "no usable account in the container environment (MYSQL_ROOT_PASSWORD or MYSQL_USER)" >&2; exit 3; }; '
    'export MYSQL_PWD="$P"; pick() { for c in "$@"; do command -v "$c" && return; done; echo "$1 not found" >&2; exit 127; }; '
)
MY_LIST = _MY + 'C=$(pick mariadb mysql) || exit; exec "$C" -u"$U" -N -B -e "show databases"'
MY_DUMP = _MY + (
    'C=$(pick mariadb-dump mysqldump) || exit; X=""; "$C" --help 2>/dev/null | grep -q set-gtid-purged && X="--set-gtid-purged=OFF"; '
    '[ "$U" = root ] && X="$X --events --add-drop-database"; '
    'exec "$C" -u"$U" $X --single-transaction --quick --routines --triggers --hex-blob --no-tablespaces --databases -- "$1"'
)
MY_RESTORE = _MY + 'C=$(pick mariadb mysql) || exit; exec "$C" -u"$U"'
MY_SYSTEM = {"information_schema", "performance_schema", "mysql", "sys"}


def _sh(script: str, *args: str) -> list[str]:
    return ["sh", "-c", script, "sh", *args]


# ------------------------------------------------------------------------ dump
def _member(name: str, size: int, now: int) -> bytes:
    ti = tarfile.TarInfo("./" + name)
    ti.size, ti.mtime, ti.mode = size, now, 0o600
    return ti.tobuf(tarfile.PAX_FORMAT)


def _file(name: str, data: bytes, now: int) -> Iterator[bytes]:
    yield _member(name, len(data), now)
    yield data
    if len(data) % 512:
        yield b"\0" * (512 - len(data) % 512)


def dump_stream(docker, container: dict, engine: str, log=None) -> Iterator[bytes]:
    """Tar stream with the manifest and all databases of one container."""
    cid, now = container["id"], int(time.time())
    say = log or (lambda _m: None)

    def run(script: str, *args: str) -> str:
        return b"".join(docker.exec_stream(cid, _sh(script, *args))).decode("utf-8", "replace")

    items: list[dict] = []
    if engine == "postgres":
        names = [n for n in run(PG_LIST).splitlines() if n]
        items.append({"file": "globals.sql", "kind": "globals"})
        script = PG_DUMP
    elif engine == "mysql":
        names = [n for n in run(MY_LIST).splitlines() if n and n not in MY_SYSTEM]
        script = MY_DUMP
    else:
        raise DumpError(f"Unsupported database engine: {engine}")
    if not names:
        raise DumpError(f"No databases found in container {container['name']}.")
    items += [{"file": f"db-{i:02d}.sql", "kind": "database", "database": n} for i, n in enumerate(names, 1)]
    manifest = {"format": FORMAT, "version": 1, "engine": engine, "container": container["name"], "image": container.get("image"),
                "created_at": now, "items": items}
    yield from _file(MANIFEST, json.dumps(manifest, indent=2).encode(), now)
    for it in items:
        say(f"Dumping {it.get('database') or 'roles'} ({ENGINES[engine]})")
        cmd = _sh(PG_GLOBALS) if it["kind"] == "globals" else _sh(script, it["database"])
        buf, part = bytearray(), 0
        for chunk in docker.exec_stream(cid, cmd):   # raises when the tool exits with an error
            buf.extend(chunk)
            while len(buf) >= PART:
                yield from _file(f"{it['file']}.{part:03d}", bytes(buf[:PART]), now)
                del buf[:PART]
                part += 1
        if part == 0 and not buf:
            raise DumpError(f"The dump of {it.get('database') or 'roles'} is empty.")
        if buf:
            yield from _file(f"{it['file']}.{part:03d}", bytes(buf), now)
    yield b"\0" * 1024


def read_manifest(tar: tarfile.TarFile, first: tarfile.TarInfo | None) -> dict | None:
    """The manifest when ``first`` (first tar entry) says this is a dump, else None."""
    if first is None or first.name.removeprefix("./") != MANIFEST or not first.isfile() or first.size > 4 * 1024 * 1024:
        return None
    try:
        doc = json.loads(tar.extractfile(first).read())
    except (ValueError, AttributeError):
        return None
    return doc if isinstance(doc, dict) and doc.get("format") == FORMAT else None


# --------------------------------------------------------------------- restore
def _pg_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def restore_stream(docker, container: dict, tar_stream, log=None) -> dict:
    """Feed a dump archive into a running database container. Existing databases of the same name are replaced."""
    cid = container["id"]
    say = log or (lambda _m: None)
    with tarfile.open(fileobj=tar_stream, mode="r|") as tar:
        manifest = read_manifest(tar, tar.next())
        if manifest is None:
            raise DumpError("This backup is not a database dump.")
        engine = manifest["engine"]
        if container.get("engine") != engine:
            raise DumpError(f"The dump is from {ENGINES.get(engine, engine)}, but container {container['name']} is not.")
        if manifest.get("version") != 1:
            raise DumpError("Unsupported dump version; update Dockbare.")
        by_file = {it["file"]: it for it in manifest["items"]}
        pg_version = 0
        if engine == "postgres":
            pg_version = int(b"".join(docker.exec_stream(cid, _sh(PG_VERSION))).strip() or 0)
        done = []
        members = (m for i, m in enumerate(tar) if i)   # iterating starts over at the manifest
        for fname, parts in itertools.groupby(members, key=lambda m: m.name.removeprefix("./").rsplit(".", 1)[0]):
            it = by_file.get(fname)
            if it is None:
                raise DumpError(f"Unexpected file in the dump: {fname}")

            def feed() -> Iterator[bytes]:
                for m in parts:
                    f = tar.extractfile(m)
                    while f is not None:
                        data = f.read(1024 * 1024)
                        if not data:
                            break
                        yield data

            say(f"Loading {it.get('database') or 'roles'}")
            if engine == "mysql":
                docker.exec_feed(cid, _sh(MY_RESTORE), feed())
            elif it["kind"] == "globals":
                docker.exec_feed(cid, _sh(PG_RESTORE_GLOBALS), feed())   # "role already exists" is expected here
            else:
                ident = _pg_ident(it["database"])
                literal = "'" + it["database"].replace("'", "''") + "'"
                drop = (f"DROP DATABASE IF EXISTS {ident} WITH (FORCE);\n" if pg_version >= 130000 else
                        f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = {literal} AND pid <> pg_backend_pid();\nDROP DATABASE IF EXISTS {ident};\n")
                docker.exec_feed(cid, _sh(PG_RESTORE), iter([drop.encode()]))
                docker.exec_feed(cid, _sh(PG_RESTORE), feed())
            done.append(fname)
        missing = [f for f in by_file if f not in done]
        if missing:
            raise DumpError(f"The dump is incomplete, missing: {', '.join(missing)}")
    return manifest


# ---------------------------------------------------------------------- SQLite
# Runs with ``python -c`` in a helper container that has the volume at /data. Writes a tar to stdout.
SQLITE_SCRIPT = r'''
import os, sqlite3, stat, sys, tarfile, tempfile
from urllib.parse import quote
ROOT = "/data"
def warn(m): print(m, file=sys.stderr, flush=True)
def is_db(p):
    try:
        with open(p, "rb") as f: return f.read(16) == b"SQLite format 3\0"
    except OSError: return False
class Padded:
    """Reads exactly size bytes even when the file shrinks meanwhile."""
    def __init__(self, f, size, name): self.f, self.left, self.name = f, size, name
    def read(self, n=-1):
        n = self.left if n < 0 else min(n, self.left)
        b = self.f.read(n)
        if len(b) < n:
            warn("changed while reading: " + self.name); b += b"\0" * (n - len(b))
        self.left -= len(b)
        return b
out = tarfile.open(fileobj=sys.stdout.buffer, mode="w|", format=tarfile.PAX_FORMAT)
def info(path, arc):
    ti = out.gettarinfo(path, arcname=arc)
    if ti is not None: ti.uname = ti.gname = ""
    return ti
count = 0
for base, dirs, files in os.walk(ROOT):
    dirs.sort(); files.sort()
    rel = os.path.relpath(base, ROOT)
    pre = "./" if rel == "." else "./" + rel + "/"
    out.addfile(info(base, pre))
    for d in list(dirs):
        if os.path.islink(os.path.join(base, d)):
            out.addfile(info(os.path.join(base, d), pre + d))
    dbs = {f for f in files if stat.S_ISREG(os.lstat(os.path.join(base, f)).st_mode) and is_db(os.path.join(base, f))} if files else set()
    skip = {d + s for d in dbs for s in ("-wal", "-shm", "-journal")}
    for f in files:
        if f in skip: continue
        p = os.path.join(base, f)
        try: ti = info(p, pre + f)
        except FileNotFoundError: continue
        if ti is None: continue
        if f in dbs:
            fd, tmp = tempfile.mkstemp(); os.close(fd)
            try:
                src = sqlite3.connect("file:" + quote(p) + "?mode=rw", uri=True, timeout=60)
                dst = sqlite3.connect(tmp)
                try: src.backup(dst)
                finally: dst.close(); src.close()
                ti.size = os.path.getsize(tmp); ti.type = tarfile.REGTYPE; ti.linkname = ""
                with open(tmp, "rb") as fh: out.addfile(ti, fh)
                count += 1
            finally: os.unlink(tmp)
        elif ti.isreg():
            try: fh = open(p, "rb")
            except FileNotFoundError: continue
            with fh: out.addfile(ti, Padded(fh, ti.size, f))
        else: out.addfile(ti)
out.close()
sys.stdout.buffer.flush()
warn("sqlite databases: %d" % count)
'''


class ReaderAdapter(io.RawIOBase):
    """Iterator of bytes as a readable file (for tarfile)."""

    def __init__(self, it: Iterable[bytes]):
        self._it, self._buf = iter(it), b""

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        while not self._buf:
            try:
                self._buf = next(self._it)
            except StopIteration:
                return 0
        n = min(len(b), len(self._buf))
        b[:n] = self._buf[:n]
        self._buf = self._buf[n:]
        return n
