"""Backup archive pipeline: tar stream → gzip → (encrypt) → file, and back."""
from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import time
import zlib
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator

from . import chunks, crypto, dumps
from .dockerctl import DockerCtl

TS_FORMAT = "%Y-%m-%d_%H-%M-%S"
PLAIN_EXT = ".tar.gz"
ENC_EXT = ".tar.gz.enc"
META_EXT = ".meta.json"
CHUNK = 1024 * 1024

ProgressFn = Callable[[int], None]


class ArchiveError(Exception):
    pass


# extension -> encrypted; longest first so ".tar.gz.enc" is not mistaken for something else
EXTENSIONS = ((chunks.IDX_ENC_EXT, True), (ENC_EXT, True), (chunks.IDX_EXT, False), (PLAIN_EXT, False))


def is_backup_filename(name: str) -> bool:
    return any(name.endswith(ext) for ext, _ in EXTENSIONS)


def is_incremental(path: str | Path) -> bool:
    return chunks.is_index_name(str(path))


def parse_backup_filename(name: str) -> tuple[datetime | None, bool]:
    """Return (timestamp UTC, encrypted) for a backup filename."""
    for ext, encrypted in EXTENSIONS:
        if name.endswith(ext):
            try:
                return datetime.strptime(name[: -len(ext)], TS_FORMAT).replace(tzinfo=timezone.utc), encrypted
            except ValueError:
                return None, encrypted
    return None, False


def make_filename(ts: datetime | None = None, encrypted: bool = False, incremental: bool = False) -> str:
    ts = ts or datetime.now(timezone.utc)
    if incremental:
        return ts.strftime(TS_FORMAT) + (chunks.IDX_ENC_EXT if encrypted else chunks.IDX_EXT)
    return ts.strftime(TS_FORMAT) + (ENC_EXT if encrypted else PLAIN_EXT)


def tarball_name(name: str) -> str:
    """Name for the plain ``.tar.gz`` made from any backup."""
    for ext, _ in EXTENSIONS:
        if name.endswith(ext):
            return name[: -len(ext)] + PLAIN_EXT
    return name + PLAIN_EXT


def meta_path_for(path: str | Path) -> str:
    return str(path) + META_EXT


@dataclass
class BackupResult:
    path: str
    filename: str
    volume: str
    size: int
    sha256: str
    raw_bytes: int
    encrypted: bool
    created_at: float
    duration: float
    kind: str = "files"          # files | dump
    format: str = "full"         # full | incremental
    added_bytes: int = 0         # incremental: size of the packs this backup added
    reused_bytes: int = 0        # incremental: raw bytes that were already stored
    packs: list | None = None    # incremental: every pack it needs


def _gzip_stream(source: Iterable[bytes], level: int) -> Iterator[bytes]:
    comp = zlib.compressobj(level, zlib.DEFLATED, 31)
    for chunk in source:
        if not chunk:
            continue
        out = comp.compress(chunk)
        if out:
            yield out
    out = comp.flush()
    if out:
        yield out


def _gunzip_stream(source: Iterable[bytes]) -> Iterator[bytes]:
    dec = zlib.decompressobj(31)
    for chunk in source:
        if not chunk:
            continue
        try:
            out = dec.decompress(chunk)
        except zlib.error as e:
            raise ArchiveError(f"Corrupt gzip data: {e}") from e
        if out:
            yield out
    try:
        out = dec.flush()
    except zlib.error as e:
        raise ArchiveError(f"Corrupt gzip data: {e}") from e
    if out:
        yield out
    if not dec.eof:
        raise ArchiveError("Archive is truncated (incomplete gzip data).")


def _counting(source: Iterable[bytes], counter: dict, key: str, progress: ProgressFn | None = None) -> Iterator[bytes]:
    for chunk in source:
        counter[key] = counter.get(key, 0) + len(chunk)
        if progress:
            progress(counter[key])
        yield chunk


def _file_chunks(path: str | Path, chunk: int = CHUNK) -> Iterator[bytes]:
    with open(path, "rb") as f:
        while True:
            data = f.read(chunk)
            if not data:
                break
            yield data


def write_backup(dockerctl: DockerCtl, keyring: crypto.Keyring, volume: str, dest_dir: Path, *,
                 encrypt: bool, compression_level: int = 6, progress: ProgressFn | None = None,
                 ts: datetime | None = None, stream: Iterable[bytes] | None = None, kind: str = "files",
                 incremental: bool = False, full: bool = False) -> BackupResult:
    """Write one backup. ``stream`` replaces the default tar of the volume (dumps, SQLite mode)."""
    if encrypt and not keyring.available:
        raise ArchiveError("Encryption requested but no encryption key is configured.")
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    ts = ts or datetime.now(timezone.utc)
    filename = make_filename(ts, encrypt, incremental)
    final_path = dest_dir / filename
    tmp_path = dest_dir / (filename + ".part")
    counters: dict[str, int] = {}
    started = time.time()

    source = stream if stream is not None else dockerctl.volume_archive_stream(volume)
    if incremental:
        r = chunks.write(source, dest_dir, final_path, keyring=keyring if encrypt else None, level=compression_level, full=full, progress=progress)
        return BackupResult(
            path=str(final_path), filename=filename, volume=volume, size=r["size"], sha256=r["sha256"], raw_bytes=r["raw_bytes"],
            encrypted=encrypt, created_at=ts.timestamp(), duration=time.time() - started, kind=kind, format="incremental",
            added_bytes=r["added_bytes"], reused_bytes=r["reused_bytes"], packs=r["packs"])
    stream = _counting(source, counters, "raw")
    stream = _gzip_stream(stream, compression_level)
    if encrypt:
        stream = crypto.encrypt_stream(stream, keyring)

    sha = hashlib.sha256()
    size = 0
    try:
        with open(tmp_path, "wb") as f:
            for chunk in stream:
                f.write(chunk)
                sha.update(chunk)
                size += len(chunk)
                if progress:
                    progress(size)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, final_path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise
    return BackupResult(
        path=str(final_path), filename=filename, volume=volume, size=size, sha256=sha.hexdigest(),
        raw_bytes=counters.get("raw", 0), encrypted=encrypt, created_at=ts.timestamp(),
        duration=time.time() - started, kind=kind,
    )


def is_encrypted_file(path: str | Path) -> bool:
    try:
        with open(path, "rb") as f:
            return crypto.is_encrypted_header(f.read(4))
    except OSError:
        return False


def open_backup_stream(path: str | Path, keyring: crypto.Keyring, progress: ProgressFn | None = None) -> Iterator[bytes]:
    """Yield raw tar bytes from a (possibly encrypted, possibly incremental) backup file."""
    if is_incremental(path):
        return _incremental_stream(path, keyring, progress)
    counters: dict[str, int] = {}
    src: Iterable[bytes] = _counting(_file_chunks(path), counters, "read", progress)
    if is_encrypted_file(path):
        src = crypto.decrypt_stream(src, keyring)
    return _gunzip_stream(src)


def _incremental_stream(path: str | Path, keyring: crypto.Keyring, progress: ProgressFn | None = None) -> Iterator[bytes]:
    try:
        yield from chunks.stream(path, keyring, progress)
    except chunks.ChunkError as e:
        raise ArchiveError(str(e)) from e


def progress_total(path: str | Path) -> int:
    """What ``progress`` counts up to while reading: file size, or raw size for incremental backups."""
    if is_incremental(path):
        return int((read_meta(path) or {}).get("raw_bytes") or 0) or os.path.getsize(path)
    return os.path.getsize(path)


def required_packs(path: str | Path, keyring: crypto.Keyring | None = None) -> list[str]:
    """Pack files an incremental backup needs. Taken from the sidecar, else from the index itself."""
    if not is_incremental(path):
        return []
    packs = (read_meta(path) or {}).get("packs")
    if not isinstance(packs, list):
        try:
            packs = [n for n, _size in chunks.read_index(path, keyring)["packs"]]
        except chunks.ChunkError as e:
            raise ArchiveError(str(e)) from e
    if not all(isinstance(n, str) and chunks.is_pack_name(n) for n in packs):
        raise ArchiveError("The backup metadata lists invalid file names.")
    return packs


def export_stream(path: str | Path, keyring: crypto.Keyring, *, decrypt: bool) -> Iterator[bytes]:
    """An incremental backup as one self-contained archive (.tar.gz, or .tar.gz.enc)."""
    out = _gzip_stream(open_backup_stream(path, keyring), 6)
    return out if decrypt or not is_encrypted_file(path) else crypto.encrypt_stream(out, keyring)


def open_decrypted_stream(path: str | Path, keyring: crypto.Keyring) -> Iterator[bytes]:
    """Yield the plain ``.tar.gz`` bytes of a backup file (decrypting if needed)."""
    src: Iterable[bytes] = _file_chunks(path)
    if is_encrypted_file(path):
        src = crypto.decrypt_stream(src, keyring)
    return iter(src)


class _StreamReader(io.RawIOBase):
    def __init__(self, it: Iterable[bytes]):
        self._it = iter(it)
        self._buf = b""

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        n = len(b)
        while len(self._buf) < n:
            try:
                self._buf += next(self._it)
            except StopIteration:
                break
        data, self._buf = self._buf[:n], self._buf[n:]
        b[: len(data)] = data
        return len(data)


def verify_backup(path: str | Path, keyring: crypto.Keyring, progress: ProgressFn | None = None) -> dict:
    """Decrypt, decompress and walk the whole backup; returns file statistics."""
    files = dirs = links = 0
    total = 0
    kind = "files"
    dump = None
    raw: Iterator[bytes] | None = None
    try:
        raw = open_backup_stream(path, keyring, progress)
        with tarfile.open(fileobj=io.BufferedReader(_StreamReader(raw), CHUNK), mode="r|") as tar:
            seen = set()
            for i, m in enumerate(tar):
                if i == 0:
                    dump = dumps.read_manifest(tar, m)
                    if dump:
                        kind = "dump"
                        continue
                if dump:
                    seen.add(m.name.removeprefix("./").rsplit(".", 1)[0])
                if m.isdir():
                    dirs += 1
                elif m.issym() or m.islnk():
                    links += 1
                else:
                    files += 1
                    total += m.size
        for _ in raw:   # tarfile stops at its end marker; the rest carries the final checksum
            pass
        if dump and any(it["file"] not in seen for it in dump["items"]):
            raise ArchiveError("The database dump is incomplete.")
    except (tarfile.TarError, crypto.CryptoError, ArchiveError, OSError) as e:
        return {"ok": False, "error": str(e), "files": files, "dirs": dirs, "links": links, "bytes": total, "kind": kind}
    out = {"ok": True, "files": files, "dirs": dirs, "links": links, "bytes": total, "kind": kind}
    if dump:
        out["databases"] = [it["database"] for it in dump["items"] if it.get("database")]
        out["engine"] = dump["engine"]
    return out


def is_dump(path: str | Path, keyring: crypto.Keyring) -> bool:
    """Look at the first entry of the archive (for files whose sidecar is missing)."""
    with tarfile.open(fileobj=io.BufferedReader(_StreamReader(open_backup_stream(path, keyring)), CHUNK), mode="r|") as tar:
        return dumps.read_manifest(tar, tar.next()) is not None


def restore_backup(dockerctl: DockerCtl, keyring: crypto.Keyring, volume: str, path: str | Path, *,
                   clear: bool = True, progress: ProgressFn | None = None) -> None:
    if not Path(path).is_file():
        raise ArchiveError(f"Backup file not found: {path}")
    dockerctl.restore_archive(volume, open_backup_stream(path, keyring, progress), clear=clear)


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    for chunk in _file_chunks(path):
        h.update(chunk)
    return h.hexdigest()


def write_meta(result: BackupResult, extra: dict | None = None) -> str:
    data = {"format": "dockbare-backup-meta", "version": 1, "app": "dockbare", **asdict(result)}
    if extra:
        data.update(extra)
    p = meta_path_for(result.path)
    tmp = p + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, p)
    return p


def read_meta(path: str | Path) -> dict | None:
    p = meta_path_for(path)
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None
