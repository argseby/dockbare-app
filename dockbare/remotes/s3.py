"""S3-compatible object storage (AWS, Backblaze B2, Cloudflare R2, Wasabi, MinIO, ...).

Plain HTTPS with AWS Signature V4, so no extra SDK is needed. Large files use multipart uploads. With
``lock_days`` every object is written with an Object Lock retention date: until then nobody holding
these credentials can destroy it (deleting only hides the current version). The bucket must have been
created with Object Lock enabled for that.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import posixpath
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

import requests

from .base import ProgressFn, Remote, RemoteError

PART = 32 * 1024 * 1024
MAX_PARTS = 9000
EMPTY_SHA = hashlib.sha256(b"").hexdigest()
TEST_OBJECT = ".dockbare-write-test"


def _hm(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def sign(method: str, host: str, path: str, query: dict, headers: dict, payload_sha: str, *, region: str, key: str, secret: str,
         now: datetime) -> dict:
    """Return ``headers`` plus the SigV4 ``Authorization`` header. ``path`` must already be URL-encoded."""
    amz = now.strftime("%Y%m%dT%H%M%SZ")
    day = amz[:8]
    h = {k.lower(): str(v).strip() for k, v in headers.items()}
    h.update({"host": host, "x-amz-date": amz, "x-amz-content-sha256": payload_sha})
    names = sorted(h)
    canon_query = "&".join(f"{quote(k, safe='-_.~')}={quote(str(v), safe='-_.~')}" for k, v in sorted(query.items()))
    canon = "\n".join([method, path, canon_query, "".join(f"{n}:{h[n]}\n" for n in names), ";".join(names), payload_sha])
    scope = f"{day}/{region}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz, scope, hashlib.sha256(canon.encode()).hexdigest()])
    k = _hm(_hm(_hm(_hm(b"AWS4" + secret.encode(), day), region), "s3"), "aws4_request")
    sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    h["authorization"] = f"AWS4-HMAC-SHA256 Credential={key}/{scope}, SignedHeaders={';'.join(names)}, Signature={sig}"
    del h["host"]
    return h


def _tag(el) -> str:
    return el.tag.rsplit("}", 1)[-1]


def _children(el) -> dict:
    return {_tag(c): (c.text or "") for c in el}


class S3Remote(Remote):
    type = "s3"
    retries = 3

    def __init__(self, info):
        super().__init__(info)
        c = self.config
        self.bucket = (c.get("bucket") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{1,62}", self.bucket):
            raise RemoteError("A valid bucket name is required.")
        endpoint = (c.get("host") or "").strip().rstrip("/")
        if "://" not in endpoint:
            endpoint = "https://" + endpoint
        u = urlsplit(endpoint)
        if u.scheme not in ("http", "https") or not u.hostname or u.path or u.query or u.username:
            raise RemoteError("The endpoint must look like https://s3.example.com (without the bucket).")
        self.region = (c.get("region") or "").strip() or self._guess_region(u.hostname)
        aws = u.hostname.endswith("amazonaws.com")
        self.path_style = bool(c.get("path_style")) if c.get("path_style") is not None else not aws
        netloc = u.netloc
        self.host = netloc if self.path_style else f"{self.bucket}.{netloc}"
        self.root = f"{u.scheme}://{self.host}"
        self.lock_days = max(0, int(c.get("lock_days") or 0))
        self.lock_mode = "COMPLIANCE" if str(c.get("lock_mode") or "").upper() == "COMPLIANCE" else "GOVERNANCE"

    @staticmethod
    def _guess_region(host: str) -> str:
        m = re.search(r"s3[.-]([a-z]{2}-[a-z]+-\d+|[a-z]{2}-[a-z]+-\d{3})\.", host)
        return m.group(1) if m else ("auto" if host.endswith("r2.cloudflarestorage.com") else "us-east-1")

    # ------------------------------------------------------------------ http
    def _open(self):
        if not self.config.get("username") or not self.config.get("password"):
            raise RemoteError("Access key and secret key are required.")
        s = requests.Session()
        s.trust_env = False
        s.verify = self.config.get("verify_tls", True) is not False
        return s

    def _close(self, conn) -> None:
        conn.close()

    def _key(self, path: str) -> str:
        return posixpath.normpath(path).strip("/")

    def _request(self, method: str, key: str = "", query: dict | None = None, body: bytes = b"", headers: dict | None = None,
                 ok=(200,), stream: bool = False) -> requests.Response:
        query, headers = query or {}, headers or {}
        path = ("/" + self.bucket if self.path_style else "") + ("/" + quote(key, safe="/-_.~") if key else "")
        path = path or "/"
        qs = "&".join(f"{quote(k, safe='-_.~')}={quote(str(v), safe='-_.~')}" for k, v in sorted(query.items()))
        sha = hashlib.sha256(body).hexdigest() if body else EMPTY_SHA
        timeout = int(self.config.get("timeout") or 30)
        last = ""
        for attempt in range(self.retries):
            if attempt:
                time.sleep(min(8, 1.5 ** attempt))
            signed = sign(method, self.host, path, query, headers, sha, region=self.region, key=self.config["username"],
                          secret=self.config["password"], now=datetime.now(timezone.utc))
            try:
                r = self.conn.request(method, self.root + path + ("?" + qs if qs else ""), data=body or None, headers=signed,
                                      timeout=(timeout, max(120, timeout * 4)), allow_redirects=False, stream=stream)
            except requests.RequestException as e:
                last = f"{e.__class__.__name__}: {e}"
                continue
            if r.status_code in ok:
                return r
            last = self._error(r)
            if r.status_code not in (408, 429) and r.status_code < 500:
                break
        raise RemoteError(f"S3 {method} failed: {last}")

    def _error(self, r: requests.Response) -> str:
        code = msg = region = ""
        try:
            d = _children(ET.fromstring(r.content[:65536]))
            code, msg, region = d.get("Code", ""), d.get("Message", ""), d.get("Region", "")
        except ET.ParseError:
            pass
        region = region or r.headers.get("x-amz-bucket-region", "")
        hint = f" (the bucket is in region {region}, configured is {self.region})" if region and region != self.region else ""
        return f"HTTP {r.status_code} {code} {msg}".strip() + hint

    # ------------------------------------------------------------ primitives
    def _test(self) -> str:
        self._request("GET", query={"list-type": "2", "max-keys": "1", "prefix": self._key(self.base_path) + "/"})
        out = f"Connected to bucket {self.bucket} ({self.region})."
        if self.test_write:
            if self.lock_days:
                r = self._request("GET", query={"object-lock": ""}, ok=(200, 400, 403, 404, 501))
                if r.status_code != 200 or b"Enabled" not in r.content:
                    raise RemoteError("Deletion protection needs a bucket with Object Lock enabled; this one does not report it.")
                out += f" Object Lock is available; files are protected for {self.lock_days} days."
            key = posixpath.join(self._key(self.base_path), TEST_OBJECT)
            self._request("PUT", key, body=b"ok")
            self._request("DELETE", key, ok=(200, 204))
            out += " Writing works."
        return out

    def _ensure_dir(self, path: str) -> None:
        pass  # object storage has no folders

    def _object_headers(self) -> dict:
        h = {"content-type": "application/octet-stream"}
        if self.config.get("storage_class"):
            h["x-amz-storage-class"] = str(self.config["storage_class"]).strip()
        if self.lock_days:
            until = datetime.now(timezone.utc) + timedelta(days=self.lock_days)
            h["x-amz-object-lock-mode"] = self.lock_mode
            h["x-amz-object-lock-retain-until-date"] = until.strftime("%Y-%m-%dT%H:%M:%SZ")
        return h

    @staticmethod
    def _md5(body: bytes) -> str:
        return base64.b64encode(hashlib.md5(body, usedforsecurity=False).digest()).decode()

    def _upload(self, local_path: str, remote_path: str, progress: ProgressFn | None) -> None:
        key, size = self._key(remote_path), os.path.getsize(local_path)
        headers = self._object_headers()
        with open(local_path, "rb") as f:
            if size <= PART:
                body = f.read()
                self._request("PUT", key, body=body, headers={**headers, "content-md5": self._md5(body)})
                if progress:
                    progress(len(body))
                return
            r = self._request("POST", key, query={"uploads": ""}, headers=headers)
            upload_id = _children(ET.fromstring(r.content)).get("UploadId")
            if not upload_id:
                raise RemoteError("S3 did not return an upload id.")
            part_size = max(PART, -(-size // MAX_PARTS))
            try:
                etags, sent = [], 0
                while True:
                    body = f.read(part_size)
                    if not body:
                        break
                    r = self._request("PUT", key, query={"partNumber": len(etags) + 1, "uploadId": upload_id}, body=body,
                                      headers={"content-md5": self._md5(body)})
                    etags.append(r.headers.get("ETag", ""))
                    sent += len(body)
                    if progress:
                        progress(sent)
                doc = "<CompleteMultipartUpload>" + "".join(
                    f"<Part><PartNumber>{i}</PartNumber><ETag>{e.replace('&', '&amp;').replace('<', '&lt;')}</ETag></Part>" for i, e in enumerate(etags, 1)
                ) + "</CompleteMultipartUpload>"
                r = self._request("POST", key, query={"uploadId": upload_id}, body=doc.encode())
                if b"<Error" in r.content[:4096]:  # S3 may answer 200 and still report a failure in the body
                    raise RemoteError(f"S3 could not complete the upload: {self._error(r)}")
            except BaseException:
                try:
                    self._request("DELETE", key, query={"uploadId": upload_id}, ok=(200, 204, 404))
                except RemoteError:
                    pass
                raise

    def _download(self, remote_path: str, local_path: str, progress: ProgressFn | None) -> None:
        tmp = local_path + ".part"
        r = self._request("GET", self._key(remote_path), stream=True)
        try:
            want, got = int(r.headers.get("Content-Length") or -1), 0
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(1024 * 1024):
                    f.write(chunk)
                    got += len(chunk)
                    if progress:
                        progress(got)
            if want >= 0 and got != want:
                raise RemoteError(f"S3 download incomplete: {got} of {want} bytes.")
            os.replace(tmp, local_path)
        except (OSError, requests.RequestException, RemoteError) as e:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise e if isinstance(e, RemoteError) else RemoteError(f"S3 download failed: {e}") from e
        finally:
            r.close()

    def _size(self, remote_path: str) -> int | None:
        r = self._request("HEAD", self._key(remote_path), ok=(200, 404))
        return int(r.headers.get("Content-Length") or 0) if r.status_code == 200 else None

    def _delete(self, remote_path: str) -> bool:
        if self._size(remote_path) is None:
            return False
        self._request("DELETE", self._key(remote_path), ok=(200, 204))
        return True

    def _listdir(self, path: str) -> list[tuple[str, bool, int | None]]:
        prefix = self._key(path) + "/"
        out: list[tuple[str, bool, int | None]] = []
        token = None
        while True:
            q = {"list-type": "2", "delimiter": "/", "prefix": prefix}
            if token:
                q["continuation-token"] = token
            try:
                doc = ET.fromstring(self._request("GET", query=q).content)
            except ET.ParseError as e:
                raise RemoteError(f"S3 returned an unreadable listing: {e}") from e
            token = None
            for el in doc:
                d = _children(el)
                if _tag(el) == "Contents":
                    name = d.get("Key", "")[len(prefix):]
                    if name and "/" not in name:
                        out.append((name, False, int(d.get("Size") or 0)))
                elif _tag(el) == "CommonPrefixes":
                    name = d.get("Prefix", "")[len(prefix):].rstrip("/")
                    if name:
                        out.append((name, True, None))
                elif _tag(el) == "NextContinuationToken":
                    token = el.text
            if not token:
                return out

    def _read_small(self, remote_path: str, limit: int) -> bytes | None:
        r = self._request("GET", self._key(remote_path), ok=(200, 404), stream=True)
        try:
            if r.status_code == 404 or int(r.headers.get("Content-Length") or 0) > limit:
                return None
            data = r.raw.read(limit + 1, decode_content=True)
            return data if len(data) <= limit else None
        finally:
            r.close()
