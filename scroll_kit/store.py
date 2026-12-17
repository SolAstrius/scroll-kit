# SPDX-License-Identifier: Apache-2.0
"""Object storage: one interface, the S3 implementation, and a resumable spool.

Every write returns its digests (size, sha256, md5, sha1), because library-svc
keys files by sha256 and a digest computed while the bytes pass through costs
nothing, while one computed later costs reading the object back.

The S3 store is boto3 in a thread pool of its own. boto3 is synchronous: called
from an async handler it stops the event loop, and every other request with it.
asyncio's default executor is shared and small, so a few slow uploads used to
queue the cheap HEADs behind them. contextvars are copied into the worker so
botocore spans stay under the request that caused them.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import io
import json
import logging
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .settings import KitSettings

log = logging.getLogger("scroll_kit.store")

CHUNK = 1024 * 1024
#: Read size when hashing a stored object back: fewer, larger reads.
DIGEST_CHUNK = 8 * 1024 * 1024

#: Bytes held in memory before a multipart part goes up: the whole memory cost
#: of a spooled download, whatever the file's size. Fixed for every non-final
#: part, because a resume reconstructs its offset by summing stored parts.
PART_BYTES = 16 * 1024 * 1024
HEAD_BYTES = 64 * 1024


class Missing(KeyError):
    """No object at that key."""


@dataclass(frozen=True)
class Digests:
    size: int
    sha256: str
    md5: str
    sha1: str


class Hasher:
    def __init__(self) -> None:
        self._sha256 = hashlib.sha256()
        self._md5 = hashlib.md5(usedforsecurity=False)
        self._sha1 = hashlib.sha1(usedforsecurity=False)
        self.size = 0

    def update(self, chunk: bytes) -> None:
        self._sha256.update(chunk)
        self._md5.update(chunk)
        self._sha1.update(chunk)
        self.size += len(chunk)

    def digests(self) -> Digests:
        return Digests(self.size, self._sha256.hexdigest(), self._md5.hexdigest(), self._sha1.hexdigest())

    @classmethod
    def of(cls, data: bytes) -> Digests:
        h = cls()
        h.update(data)
        return h.digests()


@dataclass(frozen=True)
class ObjectInfo:
    key: str
    size: int
    content_type: str | None = None
    etag: str | None = None


class Spool(ABC):
    """A resumable writer for one object. Memory is one part, whatever the size.

    ``open()`` returns the offset to resume from (0 for a fresh object); the
    caller asks its upstream for the rest with a Range header. ``digests`` is
    known only when this process saw the stream from byte 0.
    """

    key: str
    head: bytes

    @abstractmethod
    async def open(self) -> int: ...

    @abstractmethod
    async def write(self, chunk: bytes) -> None: ...

    @abstractmethod
    async def finish(self) -> int: ...

    @abstractmethod
    async def abort(self) -> None: ...

    @property
    @abstractmethod
    def digests(self) -> Digests | None: ...


class Store(ABC):
    presign_expiry: int = 7 * 86400

    @abstractmethod
    async def head(self, key: str) -> ObjectInfo | None: ...

    @abstractmethod
    async def get(self, key: str) -> bytes:
        """Raises Missing."""

    @abstractmethod
    async def get_range(self, key: str, start: int, end: int | None = None) -> bytes: ...

    @abstractmethod
    async def put(self, key: str, data: bytes, content_type: str | None = None) -> Digests: ...

    @abstractmethod
    async def put_file(self, key: str, path: Path, content_type: str | None = None) -> Digests: ...

    @abstractmethod
    async def delete(self, key: str) -> None: ...

    @abstractmethod
    async def copy(self, src: str, dst: str, content_type: str | None = None) -> None: ...

    @abstractmethod
    def keys(self, prefix: str) -> AsyncIterator[str]: ...

    @abstractmethod
    def chunks(self, key: str, size: int = CHUNK) -> AsyncIterator[bytes]: ...

    @abstractmethod
    def presign(self, key: str, filename: str | None = None, expires: int | None = None) -> str: ...

    @abstractmethod
    def spool(self, key: str, content_type: str | None = None) -> Spool: ...

    async def aclose(self) -> None:  # noqa: B027 -- optional hook
        pass

    # -- derived ------------------------------------------------------------------

    async def exists(self, key: str) -> bool:
        return await self.head(key) is not None

    async def get_json(self, key: str) -> Any | None:
        """The parsed object, or None when absent or unreadable."""
        try:
            return json.loads(await self.get(key))
        except Missing:
            return None
        except ValueError:
            log.warning("unreadable JSON at %s", key)
            return None

    async def put_json(self, key: str, obj: Any) -> Digests:
        return await self.put(key, json.dumps(obj, ensure_ascii=False).encode(), "application/json")

    async def digest(self, key: str) -> Digests:
        """Hash a stored object as it streams. Raises Missing."""
        h = Hasher()
        async for chunk in self.chunks(key):
            h.update(chunk)
        return h.digests()


# =============================================================================
# S3
# =============================================================================


class S3Store(Store):
    def __init__(self, client: Any, bucket: str, *, presign_expiry: int = 7 * 86400, workers: int = 16):
        self._client = client
        self.bucket = bucket
        self.presign_expiry = presign_expiry
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="s3")

    @classmethod
    def from_settings(cls, s: KitSettings) -> S3Store:
        import boto3
        from botocore.config import Config

        kw: dict[str, Any] = dict(
            region_name=s.s3_region,
            signature_version="s3v4",
            retries={"max_attempts": 5, "mode": "adaptive"},
            connect_timeout=15,
            # The store is reached over the mesh at ~1 MB/s under load; the 60 s
            # default cut large uploads off mid-body (Garage answers 499).
            read_timeout=300,
            # Ten pooled connections by default; one multipart upload takes four.
            max_pool_connections=s.s3_pool_workers,
        )
        try:
            # botocore >=1.36 adds CRC32 by default and Garage rejects the
            # resulting CompleteMultipartUpload with InvalidDigest.
            config = Config(**kw, request_checksum_calculation="when_required",
                            response_checksum_validation="when_required")
        except TypeError:
            config = Config(**kw)
        client = boto3.client("s3", config=config, endpoint_url=s.s3_endpoint)
        return cls(client, s.s3_bucket, presign_expiry=s.s3_presign_expiry, workers=s.s3_pool_workers)

    async def _run(self, fn, *args, **kw):
        ctx = contextvars.copy_context()
        return await asyncio.get_running_loop().run_in_executor(self._pool, lambda: ctx.run(fn, *args, **kw))

    @staticmethod
    def _is_missing(exc: Exception) -> bool:
        code = getattr(exc, "response", {}).get("Error", {}).get("Code")
        return code in ("404", "NoSuchKey", "NotFound")

    async def head(self, key: str) -> ObjectInfo | None:
        def run():
            try:
                r = self._client.head_object(Bucket=self.bucket, Key=key)
            except Exception as exc:
                if self._is_missing(exc):
                    return None
                raise
            return ObjectInfo(key, int(r["ContentLength"]), r.get("ContentType"), r.get("ETag"))
        return await self._run(run)

    async def get(self, key: str) -> bytes:
        def run():
            try:
                return self._client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
            except Exception as exc:
                if self._is_missing(exc):
                    raise Missing(key) from exc
                raise
        return await self._run(run)

    async def get_range(self, key: str, start: int, end: int | None = None) -> bytes:
        rng = f"bytes={start}-" if end is None else f"bytes={start}-{end}"

        def run():
            try:
                return self._client.get_object(Bucket=self.bucket, Key=key, Range=rng)["Body"].read()
            except Exception as exc:
                if self._is_missing(exc):
                    raise Missing(key) from exc
                raise
        return await self._run(run)

    def _transfer(self, size: int):
        from boto3.s3.transfer import TransferConfig
        return TransferConfig(multipart_threshold=8 * 1024 * 1024, multipart_chunksize=8 * 1024 * 1024,
                              max_concurrency=4, use_threads=size >= 8 * 1024 * 1024)

    async def put(self, key: str, data: bytes, content_type: str | None = None) -> Digests:
        extra = {"ContentType": content_type} if content_type else None
        await self._run(self._client.upload_fileobj, io.BytesIO(data), self.bucket, key,
                        ExtraArgs=extra, Config=self._transfer(len(data)))
        return Hasher.of(data)

    async def put_file(self, key: str, path: Path, content_type: str | None = None) -> Digests:
        def run():
            h = Hasher()
            with open(path, "rb") as fh:
                while block := fh.read(CHUNK):
                    h.update(block)
            extra = {"ContentType": content_type} if content_type else None
            self._client.upload_file(str(path), self.bucket, key, ExtraArgs=extra,
                                     Config=self._transfer(h.size))
            return h.digests()
        return await self._run(run)

    async def delete(self, key: str) -> None:
        await self._run(self._client.delete_object, Bucket=self.bucket, Key=key)

    async def copy(self, src: str, dst: str, content_type: str | None = None) -> None:
        extra = {"ContentType": content_type, "MetadataDirective": "REPLACE"} if content_type else {}
        await self._run(self._client.copy_object, Bucket=self.bucket, Key=dst,
                        CopySource={"Bucket": self.bucket, "Key": src}, **extra)

    async def keys(self, prefix: str) -> AsyncIterator[str]:
        token: str | None = None
        while True:
            kw: dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix, "MaxKeys": 1000}
            if token:
                kw["ContinuationToken"] = token
            page = await self._run(self._client.list_objects_v2, **kw)
            for obj in page.get("Contents", []):
                yield obj["Key"]
            if not page.get("IsTruncated"):
                return
            token = page.get("NextContinuationToken")

    async def chunks(self, key: str, size: int = CHUNK) -> AsyncIterator[bytes]:
        def open_body():
            try:
                return self._client.get_object(Bucket=self.bucket, Key=key)["Body"]
            except Exception as exc:
                if self._is_missing(exc):
                    raise Missing(key) from exc
                raise
        body = await self._run(open_body)
        try:
            while block := await self._run(body.read, size):
                yield block
        finally:
            body.close()

    async def digest(self, key: str) -> Digests:
        """Read and hash in one worker thread: no event-loop hop per chunk, and the
        hashing (which releases the GIL) never stalls the loop."""
        def run() -> Digests:
            try:
                body = self._client.get_object(Bucket=self.bucket, Key=key)["Body"]
            except Exception as exc:
                if self._is_missing(exc):
                    raise Missing(key) from exc
                raise
            h = Hasher()
            try:
                while block := body.read(DIGEST_CHUNK):
                    h.update(block)
            finally:
                body.close()
            return h.digests()
        return await self._run(run)

    def presign(self, key: str, filename: str | None = None, expires: int | None = None) -> str:
        params: dict[str, Any] = {"Bucket": self.bucket, "Key": key}
        if filename:
            params["ResponseContentDisposition"] = f'attachment; filename="{filename.replace(chr(34), "")}"'
        return self._client.generate_presigned_url("get_object", Params=params,
                                                   ExpiresIn=expires or self.presign_expiry)

    def spool(self, key: str, content_type: str | None = None) -> S3Spool:
        return S3Spool(self, key, content_type)

    async def aclose(self) -> None:
        self._pool.shutdown(wait=False)


class S3Spool(Spool):
    """A resumable multipart upload whose bookkeeping lives in the store itself.

    A pod rescheduled onto the other node reopens the same key, asks the store
    which parts it holds, and continues; nothing about a half-finished transfer
    is tied to the machine that began it.
    """

    def __init__(self, store: S3Store, key: str, content_type: str | None = None):
        self._s = store
        self.key = key
        self.content_type = content_type
        self.upload_id = ""
        self._parts: list[dict] = []
        self._buf = bytearray()
        self._head = bytearray()
        self._resumed = 0
        self._streamed = 0
        self._hasher: Hasher | None = None

    @property
    def head(self) -> bytes:
        return bytes(self._head)

    @property
    def digests(self) -> Digests | None:
        return self._hasher.digests() if self._hasher else None

    def _open(self) -> int:
        c, b = self._s._client, self._s.bucket
        self._parts.clear()
        self._buf.clear()
        self._resumed = self._streamed = 0
        self.upload_id = ""
        for up in c.list_multipart_uploads(Bucket=b, Prefix=self.key).get("Uploads", []):
            if up["Key"] == self.key:
                self.upload_id = up["UploadId"]
                break
        if not self.upload_id:
            kw = {"ContentType": self.content_type} if self.content_type else {}
            self.upload_id = c.create_multipart_upload(Bucket=b, Key=self.key, **kw)["UploadId"]
            self._hasher = Hasher()
            return 0
        stored = {p["PartNumber"]: p for p in
                  c.list_parts(Bucket=b, Key=self.key, UploadId=self.upload_id).get("Parts", [])}
        # Only an unbroken run of full parts from 1: a gap or a short part means
        # the sum no longer tracks the stream offset.
        for n in range(1, len(stored) + 1):
            part = stored.get(n)
            if part is None or part["Size"] != PART_BYTES:
                break
            self._parts.append({"PartNumber": n, "ETag": part["ETag"]})
            self._resumed += part["Size"]
        self._hasher = Hasher() if self._resumed == 0 else None
        if self._resumed:
            log.info("resuming %s from %d bytes (%d parts)", self.key, self._resumed, len(self._parts))
        return self._resumed

    async def open(self) -> int:
        return await self._s._run(self._open)

    def _flush(self, body: bytes) -> None:
        n = len(self._parts) + 1
        r = self._s._client.upload_part(Bucket=self._s.bucket, Key=self.key, PartNumber=n,
                                        UploadId=self.upload_id, Body=body)
        self._parts.append({"PartNumber": n, "ETag": r["ETag"]})

    async def write(self, chunk: bytes) -> None:
        if self._resumed == 0 and len(self._head) < HEAD_BYTES:
            self._head.extend(chunk[: HEAD_BYTES - len(self._head)])
        if self._hasher is not None:
            self._hasher.update(chunk)
        self._streamed += len(chunk)
        self._buf.extend(chunk)
        while len(self._buf) >= PART_BYTES:
            body = bytes(self._buf[:PART_BYTES])
            del self._buf[:PART_BYTES]
            await self._s._run(self._flush, body)

    def _finish(self) -> int:
        if self._buf:
            self._flush(bytes(self._buf))
            self._buf.clear()
        if not self._parts:
            self._abort()
            return 0
        self._s._client.complete_multipart_upload(Bucket=self._s.bucket, Key=self.key, UploadId=self.upload_id,
                                                  MultipartUpload={"Parts": self._parts})
        self.upload_id = ""
        return self._resumed + self._streamed

    async def finish(self) -> int:
        size = await self._s._run(self._finish)
        if not self._head and size:
            self._head.extend(await self._s.get_range(self.key, 0, HEAD_BYTES - 1))
        return size

    def _abort(self) -> None:
        if self.upload_id:
            try:
                self._s._client.abort_multipart_upload(Bucket=self._s.bucket, Key=self.key, UploadId=self.upload_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("could not abort upload of %s: %s", self.key, exc)
        self.upload_id = ""
        self._parts.clear()
        self._buf.clear()
        self._resumed = self._streamed = 0

    async def abort(self) -> None:
        await self._s._run(self._abort)
