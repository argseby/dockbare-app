"""Incremental backups: a volume's tar stream stored as deduplicated chunks.

A backup is an *index* (``<timestamp>.tar.idx[.enc]``) that lists the chunks making up the tar
stream, in order. The chunks live in *pack* files (``p-<random>.dkbp``) next to it. Unchanged data is
referenced from existing packs instead of being stored again, so there is no chain: every index is
complete on its own and any backup can be deleted without touching the others. A pack is removed when
the last index that refers to it is gone.

Chunk boundaries follow the files inside the tar: big files are cut into 1 MiB blocks counted from
their own start, small files are grouped. A database file changed in place, or a new file anywhere in
the volume, therefore only costs the blocks that really changed. The stream is stored byte for byte,
so what comes out is identical to what Docker handed in.

Pack layout: ``DKBP | version | flags | kdf_salt[16] | file_salt[16] | key_check[16]``, then blobs.
A blob is one flag byte (0 = stored, 1 = zlib) plus data; with encryption each blob is sealed with
AES-256-GCM under a per-pack key, the blob's number as nonce and the pack header as AAD.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import zlib
from collections import OrderedDict
from pathlib import Path
from typing import Callable, Iterable, Iterator

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import crypto

IDX_EXT = ".tar.idx"
IDX_ENC_EXT = ".tar.idx.enc"
PACK_PREFIX, PACK_EXT = "p-", ".dkbp"
FORMAT = "dockbare-incremental"
MAGIC = b"DKBP"
HEADER = 54
BLOCK = 1024 * 1024
SMALL = 256 * 1024          # files below this are grouped with their neighbours
GROUP_MIN, GROUP_MAX = 64 * 1024, 4 * 1024 * 1024
PACK_MAX = 64 * 1024 * 1024
REUSE_MIN = 0.5             # packs with less live data than this are rewritten instead of referenced

ProgressFn = Callable[[int], None]


class ChunkError(Exception):
    pass


def is_index_name(name: str) -> bool:
    return name.endswith(IDX_EXT) or name.endswith(IDX_ENC_EXT)


def is_pack_name(name: str) -> bool:
    return name.startswith(PACK_PREFIX) and name.endswith(PACK_EXT) and "/" not in name and "\\" not in name and ".." not in name


# ------------------------------------------------------------------ splitting
class _Buf:
    def __init__(self, source: Iterable[bytes]):
        self.it = iter(source)
        self.buf = bytearray()

    def read(self, n: int) -> bytes:
        while len(self.buf) < n:
            piece = next(self.it, None)
            if piece is None:
                break
            self.buf.extend(piece)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out


def _number(field: bytes) -> int | None:
    if field[:1] and field[0] & 0x80:  # GNU base-256
        return int.from_bytes(bytes([field[0] & 0x7F]) + field[1:], "big")
    s = field.strip(b" \0")
    try:
        return int(s, 8) if s else 0
    except ValueError:
        return None


def _is_header(h: bytes) -> bool:
    chk = _number(h[148:156])
    return chk is not None and chk == sum(h[:148]) + 256 + sum(h[156:])


def _pax_size(data: bytes) -> int | None:
    """The ``size`` record of a PAX header (used for files over 8 GiB)."""
    pos = 0
    while pos < len(data):
        sp = data.find(b" ", pos)
        if sp < 0:
            return None
        try:
            n = int(data[pos:sp])
        except ValueError:
            return None
        if n <= 0:
            return None
        rec = data[sp + 1:pos + n - 1]
        if rec.startswith(b"size="):
            try:
                return int(rec[5:])
            except ValueError:
                return None
        pos += n
    return None


def split_tar(source: Iterable[bytes]) -> Iterator[bytes]:
    """Cut a tar stream into chunks. Concatenating them always gives back the exact input."""
    r = _Buf(source)
    group = bytearray()
    override: int | None = None
    while True:
        h = r.read(512)
        if len(h) < 512 or not _is_header(h):
            # end-of-archive blocks, or something that is not a tar: store the rest in plain blocks
            group.extend(h)
            while True:
                data = r.read(BLOCK)
                if not data:
                    break
                group.extend(data)
                while len(group) >= BLOCK:
                    yield bytes(group[:BLOCK])
                    del group[:BLOCK]
            if group:
                yield bytes(group)
            return
        kind = h[156:157]
        size = _number(h[124:136]) or 0
        if kind in b"xgLK" and kind != b"":  # belongs to the member that follows: never cut in between
            data = r.read((size + 511) // 512 * 512)
            group.extend(h)
            group.extend(data)
            if kind == b"x":
                override = _pax_size(data[:size])
            continue
        if override is not None:
            size, override = override, None
        if kind in (b"1", b"2", b"3", b"4", b"5", b"6"):  # links, devices, folders carry no data
            size = 0
        padded = (size + 511) // 512 * 512
        group.extend(h)
        if size >= SMALL:
            yield bytes(group)
            group.clear()
            left = padded
            while left:
                data = r.read(min(BLOCK, left))
                if not data:
                    break
                left -= len(data)
                yield data
            continue
        group.extend(r.read(padded))
        # cut at names, not at sizes, so an added file does not shift every later group
        if len(group) >= GROUP_MAX or (len(group) >= GROUP_MIN and zlib.crc32(h[:100]) % 8 == 0):
            yield bytes(group)
            group.clear()


# ---------------------------------------------------------------------- packs
def _header(keyring: crypto.Keyring | None) -> tuple[bytes, AESGCM | None]:
    if keyring is None:
        return MAGIC + bytes([1, 0]) + b"\0" * 48, None
    kdf_salt, file_salt = keyring.app_salt, os.urandom(16)
    master = keyring.master_key(kdf_salt)
    return (MAGIC + bytes([1, 1]) + kdf_salt + file_salt + crypto._key_check(master)), AESGCM(crypto._file_key(master, file_salt))


class _PackWriter:
    def __init__(self, folder: Path, keyring: crypto.Keyring | None):
        self.name = f"{PACK_PREFIX}{secrets.token_hex(12)}{PACK_EXT}"
        self.final = folder / self.name
        self.part = folder / (self.name + ".part")
        self.header, self.aead = _header(keyring)
        self.f = open(self.part, "wb")
        self.f.write(self.header)
        self.size = HEADER
        self.n = 0

    def add(self, raw: bytes, level: int) -> tuple[int, int, int]:
        z = zlib.compress(raw, level)
        blob = b"\x01" + z if len(z) < len(raw) * 0.97 else b"\x00" + raw
        if self.aead:
            blob = self.aead.encrypt(self.n.to_bytes(12, "big"), blob, self.header)
        self.f.write(blob)
        out = (self.n, self.size, len(blob))
        self.n += 1
        self.size += len(blob)
        return out

    def finish(self) -> None:
        self.f.flush()
        os.fsync(self.f.fileno())
        self.f.close()


class PackReader:
    """Random access to the packs of one folder; keeps a few files open."""

    def __init__(self, folder: Path, keyring: crypto.Keyring | None, limit: int = 12):
        self.folder, self.keyring, self.limit = Path(folder), keyring, limit
        self.open: OrderedDict[str, tuple] = OrderedDict()

    def _pack(self, name: str) -> tuple:
        if name in self.open:
            self.open.move_to_end(name)
            return self.open[name]
        if not is_pack_name(name):
            raise ChunkError("Invalid pack name in the index.")
        try:
            f = open(self.folder / name, "rb")
        except FileNotFoundError as e:
            raise ChunkError(f"Data file {name} is missing; this incremental backup is incomplete.") from e
        h = f.read(HEADER)
        aead = None
        try:
            if len(h) < HEADER or h[:4] != MAGIC or h[4] != 1:
                raise ChunkError(f"Data file {name} is damaged (bad header).")
            if h[5] & 1:
                if self.keyring is None or not self.keyring.available:
                    raise crypto.CryptoError("No encryption key configured (DOCKBARE_ENCRYPTION_KEY).")
                master = self.keyring.master_key(h[6:22])
                if not hmac.compare_digest(crypto._key_check(master), h[38:54]):
                    raise crypto.WrongKeyError("The configured encryption key does not match this file.")
                aead = AESGCM(crypto._file_key(master, h[22:38]))
        except Exception:
            f.close()
            raise
        self.open[name] = (f, h, aead)
        while len(self.open) > self.limit:
            self.open.popitem(last=False)[1][0].close()
        return self.open[name]

    def read(self, name: str, blob_no: int, off: int, length: int, raw_len: int, digest: str) -> bytes:
        f, header, aead = self._pack(name)
        f.seek(off)
        blob = f.read(length)
        try:
            if len(blob) != length:
                raise ValueError("truncated")
            if aead:
                blob = aead.decrypt(blob_no.to_bytes(12, "big"), blob, header)
            raw = zlib.decompressobj().decompress(blob[1:], raw_len + 1) if blob[:1] == b"\x01" else blob[1:]
        except Exception as e:
            raise ChunkError(f"Data file {name} is damaged ({e.__class__.__name__}).") from e
        if len(raw) != raw_len or hashlib.sha256(raw).hexdigest() != digest:
            raise ChunkError(f"Data file {name} is damaged (checksum mismatch).")
        return raw

    def close(self) -> None:
        for f, _h, _a in self.open.values():
            f.close()
        self.open.clear()


# ---------------------------------------------------------------------- index
def read_index(path: str | Path, keyring: crypto.Keyring | None) -> dict:
    data = Path(path).read_bytes()
    if crypto.is_encrypted_header(data[:4]):
        if keyring is None or not keyring.available:
            raise crypto.CryptoError("No encryption key configured (DOCKBARE_ENCRYPTION_KEY).")
        data = crypto.decrypt_bytes(data, keyring)
    try:
        doc = json.loads(zlib.decompress(data, 31))
    except (zlib.error, ValueError) as e:
        raise ChunkError(f"The backup index is damaged: {e}") from e
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise ChunkError("Not a Dockbare backup index.")
    if doc.get("version") != 1:
        raise ChunkError(f"Unsupported index version {doc.get('version')}; update Dockbare.")
    return doc


def _reusable(folder: Path, keyring: crypto.Keyring | None) -> dict[str, tuple]:
    """Chunks of the newest readable index that are worth referencing: digest -> (pack, no, off, len, raw_len)."""
    want_enc = keyring is not None
    names = sorted((p for p in folder.iterdir() if is_index_name(p.name) and p.name.endswith(IDX_ENC_EXT) == want_enc),
                   key=lambda p: p.name, reverse=True)
    for p in names[:3]:
        try:
            doc = read_index(p, keyring)
        except (ChunkError, crypto.CryptoError, OSError):
            continue
        usable: dict[int, int] = {}
        for i, (name, size) in enumerate(doc["packs"]):
            f = folder / name
            if is_pack_name(name) and f.is_file() and f.stat().st_size == size:
                usable[i] = size
        live: dict[int, int] = {}
        chunks: dict[str, tuple] = {}
        for digest, pk, no, off, length, raw_len in doc["chunks"]:
            if digest not in chunks:
                chunks[digest] = (pk, no, off, length, raw_len)
                live[pk] = live.get(pk, 0) + length
        good = {i for i, size in usable.items() if live.get(i, 0) >= size * REUSE_MIN}
        return {d: (doc["packs"][c[0]][0], *c[1:]) for d, c in chunks.items() if c[0] in good}
    return {}


def write(source: Iterable[bytes], folder: Path, final: Path, *, keyring: crypto.Keyring | None, level: int = 6,
          full: bool = False, progress: ProgressFn | None = None) -> dict:
    """Store a tar stream. ``keyring`` None = unencrypted. Returns index size, packs and byte counts."""
    known = {} if full else _reusable(folder, keyring)
    packs: list[_PackWriter] = []
    cur: _PackWriter | None = None
    refs: list[tuple] = []       # (digest, pack name, no, off, len, raw_len)
    raw_total = reused = 0
    tmp = Path(str(final) + ".part")
    try:
        for raw in split_tar(source):
            digest = hashlib.sha256(raw).hexdigest()
            raw_total += len(raw)
            hit = known.get(digest)
            if hit is not None and hit[4] == len(raw):
                reused += len(raw)
            else:
                if cur is None or cur.size >= PACK_MAX:
                    if cur is not None:
                        cur.finish()
                    cur = _PackWriter(folder, keyring)
                    packs.append(cur)
                hit = known[digest] = (cur.name, *cur.add(raw, level), len(raw))
            refs.append((digest, *hit))
            if progress:
                progress(raw_total)
        if cur is not None:
            cur.finish()
        order: dict[str, int] = {}
        for ref in refs:
            order.setdefault(ref[1], len(order))
        sizes = {p.name: p.size for p in packs}
        doc = {"format": FORMAT, "version": 1, "raw_bytes": raw_total,
               "packs": [[n, sizes.get(n) or (folder / n).stat().st_size] for n in order],
               "chunks": [[d, order[n], no, off, ln, rl] for d, n, no, off, ln, rl in refs]}
        comp = zlib.compressobj(6, zlib.DEFLATED, 31)
        data = comp.compress(json.dumps(doc, separators=(",", ":")).encode()) + comp.flush()
        if keyring is not None:
            data = crypto.encrypt_bytes(data, keyring)
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        for p in packs:
            os.replace(p.part, p.final)
        os.replace(tmp, final)   # the index appears last: what is listed is complete
    except BaseException:
        for p in packs:
            try:
                p.f.close()
            except OSError:
                pass
            for q in (p.part, p.final):
                q.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)
        raise
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "raw_bytes": raw_total, "reused_bytes": reused,
            "added_bytes": sum(p.size for p in packs), "packs": [n for n, _ in doc["packs"]]}


def stream(path: str | Path, keyring: crypto.Keyring | None, progress: ProgressFn | None = None) -> Iterator[bytes]:
    """The original tar stream; every chunk is authenticated and checked against its SHA-256."""
    doc = read_index(path, keyring)
    reader = PackReader(Path(path).parent, keyring)
    done = 0
    try:
        for digest, pk, no, off, length, raw_len in doc["chunks"]:
            raw = reader.read(doc["packs"][pk][0], no, off, length, raw_len, digest)
            done += len(raw)
            if progress:
                progress(done)
            yield raw
    finally:
        reader.close()
