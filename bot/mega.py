"""List and download files from public MEGA shares."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import re
import secrets
import time
from collections import deque
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from hmac import compare_digest
from itertools import islice
from pathlib import Path
from typing import Any, AsyncIterator, Iterator
from urllib.parse import urlsplit

from .progress import ProgressReporter, ProgressSnapshot
from .storage import format_bytes, get_storage_info

try:
    import aiohttp
except ImportError:  # pragma: no cover - tests without HTTP dependencies
    aiohttp = None

try:
    from Crypto.Cipher import AES
except ImportError:  # optional dependency for MEGA links
    AES = None

MEGA_API = "https://g.api.mega.co.nz/cs"
MEGA_HOSTS = {"mega.nz", "www.mega.nz", "mega.co.nz", "www.mega.co.nz"}
HANDLE = re.compile(r"[A-Za-z0-9_-]{8}")
CHUNK_STEP = 128 * 1024
MAX_CHUNK_SIZE = 1024 * 1024
DOWNLOAD_CONNECTIONS = 4
SINGLE_STREAM_MAX_SIZE = 4 * 1024 * 1024
QUOTA_ERROR = "MEGA's transfer quota was reached. Try again after it resets."


class MegaError(RuntimeError):
    """The public MEGA share could not be read or downloaded."""


@dataclass(frozen=True)
class MegaShare:
    kind: str
    handle: str
    key: bytes = field(repr=False)
    node_kind: str | None = None
    node: str | None = None

    @property
    def is_folder(self) -> bool:
        return self.kind == "folder" and self.node_kind != "file"

    def file_url(self, handle: str) -> str:
        key = base64.urlsafe_b64encode(self.key).decode("ascii").rstrip("=")
        return f"https://mega.nz/folder/{self.handle}#{key}/file/{handle}"


@dataclass(frozen=True)
class MegaFile:
    handle: str
    name: str
    size: int
    folders: tuple[str, ...] = ()

    @property
    def display_path(self) -> str:
        return "/".join((*self.folders, self.name))


@dataclass(frozen=True)
class MegaFolder:
    name: str
    files: tuple[MegaFile, ...]


def _decode(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


def parse_mega_share(url: str) -> MegaShare | None:
    """Recognize file, folder, and folder-child URLs with their public share keys."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in MEGA_HOSTS:
        return None
    path = parsed.path.strip("/").split("/")
    fragment = parsed.fragment.split("/")
    node_kind = node = None
    if len(path) == 2 and path[0] in {"file", "folder"}:
        kind, handle = path
        key_text = fragment[0]
        if kind == "folder" and len(fragment) == 3 and fragment[1] in {"file", "folder"}:
            node_kind, node = fragment[1:]
        elif len(fragment) != 1:
            raise MegaError("Use a complete MEGA file or folder link.")
    elif not parsed.path.strip("/") and (legacy := re.fullmatch(r"(F?)!([^!]+)!([^!]+)", parsed.fragment)):
        folder, handle, key_text = legacy.groups()
        kind = "folder" if folder else "file"
    else:
        raise MegaError("Use a public MEGA file or folder link with its share key.")
    if not HANDLE.fullmatch(handle) or (node is not None and not HANDLE.fullmatch(node)):
        raise MegaError("The MEGA link has an invalid file or folder ID.")
    try:
        key = _decode(key_text)
    except (ValueError, binascii.Error):
        key = b""
    if len(key) != (16 if kind == "folder" else 32):
        raise MegaError("The MEGA link needs its complete share key.")
    return MegaShare(kind, handle, key, node_kind, node)


def _session() -> aiohttp.ClientSession:
    if AES is None:
        raise MegaError("Install pycryptodome in the userbot's Python environment to use MEGA links.")
    if aiohttp is None:
        raise MegaError("Install the userbot's HTTP dependencies to use MEGA links.")
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=10, sock_read=30))


async def _api(session: aiohttp.ClientSession, request: dict[str, Any], *, folder: str | None = None) -> dict:
    params = {"id": str(secrets.randbits(32))}
    if folder is not None:
        params["n"] = folder
    try:
        async with session.post(MEGA_API, params=params, json=[request]) as response:
            response.raise_for_status()
            result = await response.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        raise MegaError("Could not contact MEGA to read the share.") from None
    if isinstance(result, list) and len(result) == 1:
        result = result[0]
    if result == -17 or (isinstance(result, dict) and result.get("e") == -17):
        raise MegaError(QUOTA_ERROR)
    if isinstance(result, int):
        raise MegaError(f"MEGA could not open the share (error {result}).")
    if not isinstance(result, dict):
        raise MegaError("MEGA returned an invalid response.")
    return result


def _xor(left: bytes, right: bytes) -> bytes:
    return bytes(a ^ b for a, b in zip(left, right))


def _file_key(key: bytes) -> bytes:
    return _xor(key[:16], key[16:])


def _read_name(encoded: str, key: bytes) -> str:
    try:
        decoded = AES.new(key, AES.MODE_CBC, iv=bytes(16)).decrypt(_decode(encoded)).rstrip(b"\0")
        if decoded.startswith(b"MEGA{"):
            attrs = json.loads(decoded[4:])
            if isinstance(attrs, dict) and isinstance(attrs.get("n"), str) and attrs["n"]:
                return attrs["n"]
    except (ValueError, TypeError, binascii.Error):
        pass
    raise MegaError("Could not read the MEGA file or folder name with this share key.")


def _read_node(node: dict, folder_key: bytes) -> tuple[str, bytes]:
    cipher = AES.new(folder_key, AES.MODE_ECB)
    for wrapped in str(node.get("k") or "").split("/"):
        try:
            encrypted = _decode(wrapped.rsplit(":", 1)[-1])
            is_file = node["t"] == 0
            if len(encrypted) != (32 if is_file else 16):
                continue
            key = cipher.decrypt(encrypted)
            return _read_name(node.get("a", ""), _file_key(key) if is_file else key), key
        except (ValueError, binascii.Error, MegaError):
            continue
    raise MegaError("Could not read the MEGA folder with this share key.")


async def _folder_nodes(session: aiohttp.ClientSession, share: MegaShare) -> dict[str, dict]:
    result = await _api(session, {"a": "f", "c": 1, "r": 1}, folder=share.handle)
    nodes = result.get("f")
    if not isinstance(nodes, list):
        raise MegaError("MEGA did not return a folder listing.")
    return {
        node["h"]: node for node in nodes
        if isinstance(node, dict) and isinstance(node.get("h"), str)
        and HANDLE.fullmatch(node["h"]) and node.get("t") in (0, 1, 2)
    }


def _size(data: dict) -> int:
    size = data.get("s")
    if type(size) is not int or size < 0:
        raise MegaError("MEGA did not return a valid file size.")
    return size


async def list_mega_folder(share: MegaShare) -> MegaFolder:
    """Get the readable files beneath the share or its selected subfolder."""
    async with _session() as session:
        nodes = await _folder_nodes(session, share)
    root = share.node or next(
        (handle for handle, node in nodes.items() if node["t"] != 0 and node.get("p") not in nodes), "",
    )
    if root not in nodes or nodes[root]["t"] == 0:
        raise MegaError("The shared MEGA folder was not found.")
    folder_name, _ = _read_node(nodes[root], share.key)
    children: dict[str, list[dict]] = {}
    for node in nodes.values():
        if isinstance(parent := node.get("p"), str):
            children.setdefault(parent, []).append(node)

    files = []
    visited = {root}
    folders: list[tuple[str, tuple[str, ...]]] = [(root, ())]
    while folders:
        handle, parents = folders.pop()
        for node in children.get(handle, []):
            if node["h"] in visited:
                continue
            visited.add(node["h"])
            try:
                name, _ = _read_node(node, share.key)
                if node["t"] == 0:
                    files.append(MegaFile(node["h"], name, _size(node), parents))
                else:
                    folders.append((node["h"], (*parents, name)))
            except MegaError:
                continue
    files.sort(key=lambda file: (file.display_path.casefold(), file.handle))
    return MegaFolder(folder_name, tuple(files))


def _chunk_sizes(size: int) -> Iterator[int]:
    chunk_size = CHUNK_STEP
    while size:
        current = min(chunk_size, size)
        yield current
        size -= current
        chunk_size = min(chunk_size + CHUNK_STEP, MAX_CHUNK_SIZE)


@asynccontextmanager
async def _open_download(session: aiohttp.ClientSession, url: str) -> AsyncIterator[aiohttp.ClientResponse]:
    async with session.get(url) as response:
        if response.status == 509:
            raise MegaError(QUOTA_ERROR)
        response.raise_for_status()
        yield response


async def _encrypted_chunks(session: aiohttp.ClientSession, url: str, total: int) -> AsyncIterator[bytes]:
    """Fetch a bounded number of chunks and yield them in file order."""
    sizes = _chunk_sizes(total)
    if total <= SINGLE_STREAM_MAX_SIZE:
        async with _open_download(session, url) as response:
            for size in sizes:
                yield await response.content.readexactly(size)
        return

    base_url = urlsplit(url)
    base_path = base_url.path.rstrip("/")

    async def fetch(start: int, size: int) -> bytes:
        # MEGA expects inclusive byte offsets in the URL path.
        path = f"{base_path}/{start}-{start + size - 1}"
        async with _open_download(session, base_url._replace(path=path).geturl()) as response:
            if response.content_length is not None and response.content_length != size:
                raise MegaError("MEGA returned a download range with an unexpected size.")
            return await response.content.readexactly(size)

    def start_requests() -> Iterator[asyncio.Task[bytes]]:
        offset = 0
        for size in sizes:
            yield asyncio.create_task(fetch(offset, size))
            offset += size

    requests = start_requests()
    pending: deque[asyncio.Task[bytes]] = deque()
    try:
        pending.extend(islice(requests, DOWNLOAD_CONNECTIONS))
        while pending:
            chunk = await pending[0]
            pending.popleft()
            if (request := next(requests, None)) is not None:
                pending.append(request)
            yield chunk
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


def _filename(name: str, handle: str) -> str:
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", name).strip(" .")
    name = name.encode("utf-8", errors="replace")[:240].decode("utf-8", errors="ignore").rstrip(" .")
    if re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", name, re.I):
        name = "_" + name
    return name or f"mega-{handle}"


async def download_mega_file(
    share: MegaShare, download_dir: Path, reporter: ProgressReporter, cancel_event: asyncio.Event,
) -> Path:
    """Stream one file and verify its MEGA integrity tag before returning it."""
    async with _session() as session:
        request = {"a": "g", "g": 1, "ssl": 2}
        if share.kind == "folder":
            node = (await _folder_nodes(session, share)).get(share.node or "")
            if node is None or node["t"] != 0:
                raise MegaError("The selected file is no longer in the MEGA folder.")
            name, key = _read_node(node, share.key)
            request["n"] = node["h"]
            data = await _api(session, request, folder=share.handle)
        else:
            key = share.key
            request["p"] = share.handle
            data = await _api(session, request)
            name = _read_name(data.get("at", ""), _file_key(key))
        total = _size(data)
        info = get_storage_info(download_dir)
        if info is not None and total > info.free:
            raise MegaError("There is not enough free space for this MEGA file.")
        path = download_dir / _filename(name, share.node or share.handle)
        if total == 0 and key[24:] == bytes(8):
            with path.open("xb"):
                pass
            return path

        url = data.get("g")
        if not isinstance(url, str) or not url.startswith("https://"):
            raise MegaError("MEGA did not provide an HTTPS file URL.")
        aes_key = _file_key(key)
        nonce = key[16:24]
        decryptor = AES.new(aes_key, AES.MODE_CTR, nonce=nonce, initial_value=0)
        file_mac = AES.new(aes_key, AES.MODE_CBC, iv=bytes(16))
        tag = bytes(16)
        downloaded = 0
        started = time.monotonic()

        try:
            if cancel_event.is_set():
                raise asyncio.CancelledError
            async with aclosing(_encrypted_chunks(session, url, total)) as encrypted_chunks:
                with path.open("xb") as output:
                    async for encrypted in encrypted_chunks:
                        if cancel_event.is_set():
                            raise asyncio.CancelledError
                        chunk = decryptor.decrypt(encrypted)
                        chunk_mac = AES.new(aes_key, AES.MODE_CBC, iv=nonce + nonce)
                        tag = file_mac.encrypt(chunk_mac.encrypt(chunk + bytes(-len(chunk) % 16))[-16:])
                        output.write(chunk)
                        downloaded += len(chunk)
                        speed = downloaded / max(time.monotonic() - started, 0.01)
                        await reporter.update(ProgressSnapshot(
                            stage="download", filename=path.name, total=total, downloaded=downloaded,
                            speed=speed, eta=(total - downloaded) / speed,
                        ))
        except (aiohttp.ClientError, asyncio.TimeoutError, asyncio.IncompleteReadError) as exc:
            reason = type(exc).__name__
            if isinstance(exc, aiohttp.ClientResponseError) and exc.status:
                reason = f"HTTP {exc.status}"
            written = format_bytes(downloaded, iec_units=True)
            expected = format_bytes(total, iec_units=True)
            raise MegaError(f"MEGA file download failed ({reason}) after writing {written} of {expected}.") from None
        if not compare_digest(_xor(tag[:4], tag[4:8]) + _xor(tag[8:12], tag[12:]), key[24:]):
            raise MegaError("The MEGA file failed its integrity check.")
        return path
