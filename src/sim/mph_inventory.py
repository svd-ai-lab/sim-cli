"""Inventory version-pinned MPH files and archive members over HTTPS ranges."""
from __future__ import annotations

import gzip
import hashlib
import http.client
import ipaddress
import json
import re
import socket
import tarfile
import zipfile
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
DIGEST = re.compile(r"[0-9a-f]{64}")
CHUNK = 1024 * 1024
FIELDS = {"mph_inventory", "uncompressed_bytes", "sha256", "archive_sha256"}


class InventoryError(ValueError):
    pass


class ReadBudgetExceeded(EOFError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _https_opener(connect_ip):
    handlers = [ProxyHandler({}), _NoRedirect()]
    if connect_ip is not None:
        destination = str(ipaddress.ip_address(connect_ip))

        class RoutedConnection(http.client.HTTPSConnection):
            def __init__(self, host, **kwargs):
                super().__init__(host, **kwargs)
                self._create_connection = self._connect

            def _connect(self, address, timeout, source_address=None):
                return socket.create_connection((destination, address[1]), timeout, source_address)

        class RoutedHTTPS(HTTPSHandler):
            def https_open(self, request):
                return self.do_open(RoutedConnection, request, context=self._context)

        handlers.append(RoutedHTTPS())
    return build_opener(*handlers).open


class RangeReader:
    """Seekable reader using the #6 bounded RangeReader's read-ahead and byte budget."""

    def __init__(self, read_range, size, cap):
        self.read_range = read_range
        self.size = size
        self.position = 0
        self.read_bytes = 0
        self.cap = cap
        self.cache_at = 0
        self.cache = b""

    def tell(self):
        return self.position

    def seekable(self):
        return True

    def seek(self, offset, whence=0):
        position = (0, self.position, self.size)[whence] + offset
        if position < 0:
            raise InventoryError("negative_seek")
        self.position = position
        return position

    def read(self, count=-1):
        amount = min(self.size - self.position, self.size if count < 0 else count)
        if amount <= 0:
            return b""
        at = self.position
        end = at + amount
        if not self.cache_at <= at <= end <= self.cache_at + len(self.cache):
            requested = min(self.size - at, max(amount, 8192), self.cap - self.read_bytes)
            if requested < amount:
                raise ReadBudgetExceeded
            self.cache = self.read_range(at, requested, self._count_bytes)
            if len(self.cache) != requested:
                raise InventoryError("short_range_response")
            self.cache_at = at
        self.position = end
        return self.cache[at - self.cache_at:end - self.cache_at]

    def _count_bytes(self, amount):
        self.read_bytes += amount


def _path(value):
    return (isinstance(value, str) and value and all(part not in {"", ".", ".."}
            for part in value.split("/")) and not re.search(r"[\x00-\x1f?#\\]", value))


def _origin(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise InventoryError("invalid_https_origin")
    return parsed.scheme, parsed.hostname, parsed.port or 443


def _range(row, origin, open_url):
    url = row.get("url", "")
    if _origin(url) != origin:
        raise InventoryError("unexpected_https_origin")
    parsed = urlsplit(url)
    # IO uses path-style S3 URLs. A signed URL for another key must not be
    # accepted as evidence for this row even when its size happens to match.
    if unquote(parsed.path) != "/" + row["bucket"] + "/" + row["key"]:
        raise InventoryError("url_object_key_mismatch")

    def read(start, amount, count_bytes):
        end = start + amount - 1
        headers = {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
        if row.get("etag"):
            headers["If-Match"] = row["etag"]
        try:
            with open_url(Request(url, headers=headers), timeout=30) as response:
                if response.status != 206 or response.headers.get("Content-Range") != (
                    f"bytes {start}-{end}/{row['bytes']}"
                ) or response.headers.get("Content-Length") != str(amount):
                    raise InventoryError("invalid_range_response")
                if any(row.get(field) and response.headers.get(header) != row[field] for field, header in (
                    ("etag", "ETag"), ("version_id", "x-amz-version-id"),
                )):
                    raise InventoryError("object_version_changed")
                chunks = []
                remaining = amount
                while remaining:
                    chunk = response.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    count_bytes(len(chunk))
                    chunks.append(chunk)
                    remaining -= len(chunk)
                return b"".join(chunks)
        except HTTPError as error:
            error.close()
            raise InventoryError("object_version_changed" if error.code == 412 else f"http_{error.code}") from None

    return read


def _sha256(stream, amount=None):
    digest = hashlib.sha256()
    remaining = amount
    while remaining != 0:
        chunk = stream.read(CHUNK if remaining is None else min(CHUNK, remaining))
        if not chunk:
            if remaining:
                raise InventoryError("truncated_payload")
            break
        digest.update(chunk)
        if remaining is not None:
            remaining -= len(chunk)
    return digest.hexdigest()


def _mph_names(names):
    names = list(names)
    definition = sum(name == "dmodel.xml" for name in names)
    if definition > 1:
        raise InventoryError("duplicate_model_definition")
    if not definition:
        return None
    return {
        "mesh_resources": sorted(name for name in names if re.fullmatch(r"x?mesh\d*\.mphbin", name, re.IGNORECASE)),
        "solution_resources": sorted(name for name in names if re.fullmatch(
            r"solution(?:static|block)?\d*\.mphbin", name, re.IGNORECASE)),
    }


def _members(archive, entries, member, missing, *, streamed):
    found = []
    for entry in entries:
        name = (entry.name if streamed else entry.filename).removeprefix("./")
        regular = entry.isfile() if streamed else not entry.is_dir()
        if not regular or not _path(name) or (name != member if member is not None else not name.casefold().endswith(".mph")):
            continue
        if any(row["path"] == name for row in found):
            raise InventoryError("duplicate_member_path")
        size = entry.size if streamed else entry.file_size
        record = {"path": name, "uncompressed_bytes": size, "size_source": "archive_member_header"}
        if member is not None and "sha256" in missing:
            stream = archive.extractfile(entry) if streamed else archive.open(entry)
            with stream:
                record.update(sha256=_sha256(stream, size), sha256_source="full_member_readback")
                if stream.read(1):
                    raise InventoryError("member_size_mismatch")
        found.append(record)
    return found


def _inspect(reader, member, missing):
    prefix = reader.read(4)
    reader.seek(0)
    if prefix.startswith(b"PK"):
        with zipfile.ZipFile(reader) as archive:
            entries = archive.infolist()
            mph = _mph_names(entry.filename for entry in entries)
            if member is None and mph is not None:
                return {"kind": "comsol_mph", "mph_inventory": mph}
            if member is None:
                return {"kind": "zip", "members": _members(archive, entries, member, missing, streamed=False)}
            found = _members(archive, entries, member, missing, streamed=False)
            kind = "zip"
    elif prefix.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=reader) as stream:
            with tarfile.open(fileobj=stream, mode="r|") as archive:
                found = _members(archive, archive, member, missing, streamed=True)
            # Reaching tar's end marker alone does not validate the gzip trailer.
            while stream.read(CHUNK):
                pass
        kind = "tar.gz"
    else:
        raise InventoryError("unrecognized_archive")
    if member is None:
        return {"kind": kind, "members": found}
    if not found:
        raise InventoryError("member_missing")
    return {"kind": kind, **{name: value for name, value in found[0].items() if name != "path"}}


def _trusted_index(receipts):
    index = {}
    for receipt in receipts:
        key = _identity(receipt)
        if (not isinstance(key[0], str) or not BUCKET.fullmatch(key[0]) or not _path(key[1])
                or not (key[2] or key[3]) or any(value is not None and not _path(value) for value in key[2:4])
                or type(key[4]) is not int or key[4] <= 0 or (key[5] is not None and not _path(key[5]))):
            raise InventoryError("invalid_receipt_identity")
        source = receipt.get("evidence")
        if not _path(source):
            raise InventoryError("invalid_receipt_evidence")
        for name in ("sha256", "archive_sha256", "uncompressed_bytes"):
            if name not in receipt:
                continue
            value = receipt[name]
            if name == "uncompressed_bytes":
                valid = type(value) is int and value >= 0 and key[-1] is not None
            else:
                valid = isinstance(value, str) and DIGEST.fullmatch(value)
            if not valid:
                raise InventoryError("invalid_receipt_value")
            # The archive digest is evidence about the outer object and can be
            # reused by any member request for the same version.
            target = (*key[:-1], None) if name == "archive_sha256" else key
            fields = index.setdefault(target, {})
            source_field = "size_source" if name == "uncompressed_bytes" else name + "_source"
            if name in fields and fields[name] != value:
                raise InventoryError("conflicting_receipt_evidence")
            fields.setdefault(name, value)
            fields.setdefault(source_field, {"type": "verified_receipt", "reference": source})
    return index


def _identity(row):
    return tuple(row.get(key) for key in ("bucket", "key", "version_id", "etag", "bytes", "member"))


def _one(row, trusted, budget, origin, open_url):
    result = {"read_bytes": 0, "scan_complete": False}
    if not isinstance(row, dict):
        return {**result, "status": "invalid", "reason": "invalid_object_or_member"}
    for key in ("bucket", "key", "version_id", "etag", "member"):
        value = row.get(key)
        result[key] = value if _path(value) else None
    result["bytes"] = row.get("bytes") if type(row.get("bytes")) is int else None
    if (not result["bucket"] or not BUCKET.fullmatch(result["bucket"]) or not result["key"]
            or (row.get("member") is not None and not result["member"])):
        return {**result, "status": "invalid", "reason": "invalid_object_or_member"}
    if (result["bytes"] is None or result["bytes"] <= 0 or not (result["etag"] or result["version_id"])
            or any(row.get(key) is not None and not result[key] for key in ("version_id", "etag"))):
        return {**result, "status": "invalid", "reason": "missing_or_invalid_object_version"}
    identity = _identity(row)
    member = row.get("member")
    default = ["uncompressed_bytes", "sha256", "archive_sha256"] if member else ["mph_inventory", "sha256"]
    missing = row.get("missing", default)
    if (not isinstance(missing, list) or any(not isinstance(field, str) or field not in FIELDS for field in missing)
            or (member is None and "uncompressed_bytes" in missing) or (member and "mph_inventory" in missing)):
        return {**result, "status": "invalid", "reason": "invalid_missing_fields"}
    missing = set(missing)
    outer = trusted.get((*identity[:-1], None), {})
    result.update({name: value for name, value in outer.items() if name.startswith("archive_sha256")})
    result.update(trusted.get(identity, {}))
    needed = missing - result.keys()
    reader = None
    try:
        if needed:
            if budget == 0:
                raise ReadBudgetExceeded
            reader = RangeReader(_range(row, origin, open_url), row["bytes"], budget)
            if needed & {"mph_inventory", "uncompressed_bytes"} or (member and "sha256" in needed):
                verified = _inspect(reader, member, needed)
                for key, value in verified.items():
                    if key in result and result[key] != value and key not in {"size_source", "sha256_source"}:
                        raise InventoryError("receipt_readback_conflict")
                    result.setdefault(key, value)
            if (not member and "sha256" in needed) or "archive_sha256" in needed:
                reader.seek(0)
                digest = _sha256(reader, row["bytes"])
                for key in ("archive_sha256",) if member else ("sha256", "archive_sha256"):
                    if key in result and result[key] != digest:
                        raise InventoryError("receipt_readback_conflict")
                    if key in needed or (key == "archive_sha256" and result.get("kind") in {"zip", "tar.gz"}):
                        result.update({key: digest, key + "_source": "full_object_readback"})
        if "mph_inventory" in missing and "members" in result:
            result.setdefault("mph_inventory", {"member_paths": [item["path"] for item in result["members"]]})
        if missing - result.keys():
            raise InventoryError("requested_evidence_missing")
        result["status"] = "complete"
        result["scan_complete"] = True
    except ReadBudgetExceeded:
        result.update(status="partial", reason="read_budget_exhausted")
    except InventoryError as error:
        result.update(status="unverified", reason=str(error))
    except (OSError, EOFError, ValueError, zipfile.BadZipFile, tarfile.TarError) as error:
        result.update(status="unverified", reason=type(error).__name__)
    finally:
        if reader is not None:
            result["read_bytes"] = reader.read_bytes
    result["missing"] = sorted(missing - result.keys())
    return result


def inventory(rows, *, receipts=(), origin, row_budget, batch_budget, open_url=None, connect_ip=None):
    """Yield one JSON-serializable result per input. Openers can preserve worker routing."""
    origin = _origin(origin)
    trusted = _trusted_index(receipts)
    if open_url is None:
        open_url = _https_opener(connect_ip)
    remaining = batch_budget
    for row in rows:
        if isinstance(row, str):
            try:
                row = json.loads(row)
            except ValueError:
                row = None
        result = _one(row, trusted, min(row_budget, remaining), origin, open_url)
        remaining -= result.get("read_bytes", 0)
        yield result
