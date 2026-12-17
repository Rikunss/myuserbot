"""Asynchronous aria2 JSON-RPC client for direct links, .torrent files, and magnet links."""

from __future__ import annotations

import asyncio
import base64
import logging
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from .progress import ProgressReporter, ProgressSnapshot

try:
    import aiohttp
except ImportError:  # pragma: no cover - fallback for tests without aiohttp
    aiohttp = None

logger = logging.getLogger("userbot.mirror")
MAGNET_METADATA_TIMEOUT = 120.0


class Aria2Error(RuntimeError):
    """An aria2 communication or download error."""


@dataclass(frozen=True)
class TorrentFile:
    index: int
    path: Path
    size: int


class Aria2Client:
    """JSON-RPC client for the local aria2c daemon on 127.0.0.1."""

    def __init__(
        self,
        *,
        port: int,
        secret: str,
        download_dir: Path,
        conf_path: Path | None = None,
    ) -> None:
        self.port = port
        self.secret = secret
        self.download_dir = download_dir
        self.conf_path = conf_path
        self.rpc_url = f"http://127.0.0.1:{port}/jsonrpc"
        self._session: Any = None
        self._daemon_proc: asyncio.subprocess.Process | None = None

    async def _get_session(self) -> Any:
        if aiohttp is None:
            raise Aria2Error("aiohttp is required to connect to aria2.")
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=15)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        """Close the HTTP session and stop aria2c if the bot started it."""
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

        if self._daemon_proc is not None and self._daemon_proc.returncode is None:
            try:
                self._daemon_proc.terminate()
                await asyncio.wait_for(self._daemon_proc.wait(), timeout=3.0)
            except (ProcessLookupError, asyncio.TimeoutError):
                try:
                    self._daemon_proc.kill()
                except ProcessLookupError:
                    pass
                await self._daemon_proc.wait()
        self._daemon_proc = None

    async def rpc_call(self, method: str, params: list[Any] | None = None) -> Any:
        """Send a JSON-RPC 2.0 request to local aria2c using the secret token."""
        session = await self._get_session()
        full_params: list[Any] = [f"token:{self.secret}"]
        if params:
            full_params.extend(params)

        payload = {
            "jsonrpc": "2.0",
            "id": uuid.uuid4().hex[:8],
            "method": method,
            "params": full_params,
        }
        try:
            async with session.post(self.rpc_url, json=payload) as resp:
                data = await resp.json(content_type=None)
        except Exception as exc:
            raise Aria2Error(f"Could not connect to aria2 RPC at {self.rpc_url} ({exc}).") from exc

        if "error" in data and data["error"] is not None:
            err = data["error"]
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise Aria2Error(f"aria2 returned an error ({msg}).")
        return data.get("result")

    async def is_alive(self) -> bool:
        """Check whether the aria2c daemon responds to JSON-RPC."""
        try:
            await self.rpc_call("aria2.getVersion")
            return True
        except Aria2Error:
            return False

    async def ensure_daemon(self) -> bool:
        """Start the aria2c daemon as a subprocess if needed."""
        if await self.is_alive():
            return True

        aria2_bin = shutil.which("aria2c")
        if not aria2_bin:
            logger.warning("Could not find aria2c on PATH.")
            return False

        self.download_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            aria2_bin,
            f"--rpc-listen-port={self.port}",
            "--rpc-listen-all=false",
            f"--rpc-secret={self.secret}",
            "--file-allocation=none",
            "--seed-time=0",
            f"--dir={self.download_dir}",
        ]
        if self.conf_path is not None and self.conf_path.is_file():
            cmd.insert(1, f"--conf-path={self.conf_path}")

        logger.info("Starting the aria2c daemon on 127.0.0.1:%d...", self.port)
        self._daemon_proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )

        for _ in range(15):
            await asyncio.sleep(0.2)
            if await self.is_alive():
                return True
            if self._daemon_proc.returncode is not None:
                break

        logger.error("Could not start the aria2c daemon.")
        return False

    async def add_uri(
        self, uri: str, download_dir: Path, *, pause_metadata: bool = False,
        referer: str | None = None, headers: dict[str, str] | None = None,
    ) -> str:
        """Add a direct link or magnet link to aria2."""
        options = {
            "dir": str(download_dir),
            "file-allocation": "none",
            "seed-time": "0",
        }
        if pause_metadata:
            options["pause-metadata"] = "true"
        if referer is not None:
            options["referer"] = referer
        if headers:
            options["header"] = [f"{name}: {value}" for name, value in headers.items()]
        gid = await self.rpc_call("aria2.addUri", [[uri], options])
        return str(gid)

    async def add_torrent(self, torrent_bytes: bytes, download_dir: Path) -> str:
        """Add a .torrent file to aria2 from its bytes."""
        b64 = base64.b64encode(torrent_bytes).decode("ascii")
        options = {
            "dir": str(download_dir),
            "file-allocation": "none",
            "seed-time": "0",
        }
        gid = await self.rpc_call("aria2.addTorrent", [b64, [], options])
        return str(gid)

    async def tell_status(self, gid: str, *, include_files: bool = True) -> dict[str, Any]:
        """Get the download status by GID."""
        keys = [
            "gid",
            "status",
            "totalLength",
            "completedLength",
            "downloadSpeed",
            "errorCode",
            "errorMessage",
            "followedBy",
            "bittorrent",
        ]
        if include_files:
            keys.append("files")
        res = await self.rpc_call("aria2.tellStatus", [gid, keys])
        return dict(res or {})

    async def start_selected_files(self, gid: str, indices: set[int]) -> None:
        selection = ",".join(str(index) for index in sorted(indices))
        await self.rpc_call("aria2.changeOption", [gid, {"select-file": selection}])
        await self.rpc_call("aria2.unpause", [gid])

    async def force_remove(self, gid: str) -> None:
        """Force the download to stop and remove the result from aria2's memory."""
        try:
            await self.rpc_call("aria2.forceRemove", [gid])
        except Aria2Error:
            pass
        try:
            await self.rpc_call("aria2.removeDownloadResult", [gid])
        except Aria2Error:
            pass


def _extract_display_name(status: dict[str, Any], fallback: str = "aria2-download") -> str:
    bt_info = status.get("bittorrent") or {}
    info = bt_info.get("info") if isinstance(bt_info, dict) else None
    if isinstance(info, dict) and info.get("name"):
        return str(info["name"])
    files = status.get("files") or []
    for item in files:
        raw_path = item.get("path") or ""
        if raw_path and not raw_path.startswith("[METADATA]"):
            return Path(raw_path).name
    return fallback


def _collect_partial_paths(status: dict[str, Any]) -> list[Path]:
    paths: list[Path] = []
    for item in status.get("files") or []:
        raw_path = item.get("path") or ""
        if not raw_path or raw_path.startswith("[METADATA]"):
            continue
        p = Path(raw_path)
        paths.append(p)
        paths.append(Path(f"{raw_path}.aria2"))
    return paths


def _resolve_completed_output(status: dict[str, Any], download_dir: Path) -> Path:
    file_paths: list[Path] = []
    for item in status.get("files") or []:
        raw_path = item.get("path") or ""
        if raw_path and not raw_path.startswith("[METADATA]"):
            p = Path(raw_path)
            if p.exists():
                file_paths.append(p)

    if not file_paths:
        raise Aria2Error("Could not find the files downloaded by aria2.")

    if len(file_paths) == 1:
        return file_paths[0]

    # For a multi-file torrent, check the top-level folder in download_dir.
    try:
        rel_parts = file_paths[0].resolve().relative_to(download_dir.resolve()).parts
        if len(rel_parts) > 1:
            top_dir = download_dir / rel_parts[0]
            if top_dir.is_dir():
                return top_dir
    except ValueError:
        pass
    return file_paths[0]


def _list_torrent_files(status: dict[str, Any], download_dir: Path) -> list[TorrentFile]:
    root = download_dir.resolve()
    files = []
    for item in status.get("files") or []:
        raw_path = item.get("path")
        if not raw_path:
            raise Aria2Error("The magnet metadata contains an invalid file path.")
        path = root / Path(raw_path)
        if path == root or ".." in path.parts or not path.is_relative_to(root):
            raise Aria2Error("The magnet metadata contains a path outside the task folder.")
        files.append(TorrentFile(int(item["index"]), path, int(item.get("length") or 0)))
    if not files:
        raise Aria2Error("The magnet metadata contains no files.")
    return files


async def download_via_aria2(
    client: Aria2Client,
    *,
    uri: str | None = None,
    torrent_bytes: bytes | None = None,
    download_dir: Path,
    reporter: ProgressReporter | None = None,
    cancel_event: asyncio.Event | None = None,
    register_cancel_hook: Callable[[Callable[[], Awaitable[None]]], None] | None = None,
    track_path: Callable[[Path], None] | None = None,
    choose_files: Callable[[list[TorrentFile]], Awaitable[set[int]]] | None = None,
    referer: str | None = None,
    headers: dict[str, str] | None = None,
    poll_interval: float = 1.5,
) -> Path:
    """Run a mirror download through aria2 RPC until it completes or is cancelled."""
    if not await client.ensure_daemon():
        raise Aria2Error("The aria2c daemon is unavailable.")

    download_dir.mkdir(parents=True, exist_ok=True)
    if torrent_bytes is not None:
        gid = await client.add_torrent(torrent_bytes, download_dir)
    elif uri and choose_files is not None:
        options: dict[str, Any] = {"pause_metadata": True}
        if headers:
            options["headers"] = headers
        gid = await client.add_uri(uri, download_dir, **options)
    elif uri:
        options = {}
        if referer is not None:
            options["referer"] = referer
        if headers:
            options["headers"] = headers
        gid = await client.add_uri(uri, download_dir, **options) if options else await client.add_uri(uri, download_dir)
    else:
        raise Aria2Error("Specify a source for the mirror download.")

    current_gid = gid
    waiting_metadata = choose_files is not None
    metadata_deadline = asyncio.get_running_loop().time() + MAGNET_METADATA_TIMEOUT
    selected_files: list[TorrentFile] = []
    cleanup_lock = asyncio.Lock()
    removed = False

    async def _cancel_aria2() -> None:
        nonlocal removed
        async with cleanup_lock:
            if removed:
                return
            followed_by = []
            try:
                st = await client.tell_status(current_gid, include_files=track_path is not None)
                if track_path is not None:
                    for p in _collect_partial_paths(st):
                        track_path(p)
                followed_by = st.get("followedBy") or []
            except Aria2Error:
                pass
            await client.force_remove(current_gid)
            for child in followed_by:
                await client.force_remove(str(child))
            removed = True

    if register_cancel_hook is not None:
        register_cancel_hook(_cancel_aria2)

    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError("Mirror download cancelled by the user.")
            if waiting_metadata and asyncio.get_running_loop().time() >= metadata_deadline:
                raise Aria2Error("Magnet metadata is still unavailable after 2 minutes. Try again when peers are available.")

            if choose_files is None:
                status = await client.tell_status(current_gid)
            else:
                status = await client.tell_status(current_gid, include_files=False)
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError("Mirror download cancelled by the user.")
            if track_path is not None:
                for p in _collect_partial_paths(status):
                    track_path(p)

            state = status.get("status", "")
            followed_by = status.get("followedBy") or []
            if state == "complete" and followed_by:
                metadata_gid = current_gid
                current_gid = str(followed_by[0])
                await client.force_remove(metadata_gid)
                if waiting_metadata and choose_files is not None:
                    paused = await client.tell_status(current_gid)
                    if paused.get("status") != "paused":
                        raise Aria2Error("aria2 could not pause the magnet download before file selection.")
                    choices = _list_torrent_files(paused, download_dir)
                    indices = await choose_files(choices)
                    if cancel_event is not None and cancel_event.is_set():
                        raise asyncio.CancelledError("Mirror download cancelled by the user.")
                    selected_files = [item for item in choices if item.index in indices]
                    if not selected_files or {item.index for item in selected_files} != indices:
                        raise Aria2Error("Invalid magnet file selection.")
                    await client.start_selected_files(current_gid, indices)
                    waiting_metadata = False
                continue

            total = int(status.get("totalLength") or 0)
            completed = int(status.get("completedLength") or 0)
            speed = float(status.get("downloadSpeed") or 0)
            eta = ((total - completed) / speed) if speed > 0 and total >= completed else None
            name = _extract_display_name(status)

            if reporter is not None:
                await reporter.update(
                    ProgressSnapshot(
                        stage="fetching magnet metadata" if waiting_metadata else "download",
                        filename=name,
                        downloaded=completed,
                        total=total,
                        speed=speed,
                        eta=eta,
                    )
                )

            if state == "complete":
                if waiting_metadata:
                    raise Aria2Error("Downloading the magnet metadata did not produce a file list.")
                if selected_files:
                    root = download_dir.resolve()
                    for item in selected_files:
                        if not item.path.is_file() or not item.path.resolve().is_relative_to(root):
                            raise Aria2Error("One of the selected magnet files could not be found.")
                    output = download_dir
                else:
                    output = _resolve_completed_output(status, download_dir)
                try:
                    await client.rpc_call("aria2.removeDownloadResult", [current_gid])
                except Aria2Error:
                    pass
                return output

            if state == "error":
                err_msg = status.get("errorMessage") or f"Error code {status.get('errorCode')}"
                raise Aria2Error(f"Download failed ({err_msg}).")

            if state == "removed":
                raise asyncio.CancelledError("The task was removed from aria2.")

            await asyncio.sleep(poll_interval)
    except (asyncio.CancelledError, Exception):
        await _cancel_aria2()
        raise
