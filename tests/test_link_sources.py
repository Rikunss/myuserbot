"""Verify page discovery and delivery through the .link command."""

from __future__ import annotations

import asyncio
import socket
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot.config import Config
from bot.download_tasks import DownloadOutput, _remember
from bot.fileserver import FileServer, LinkStore
from bot.handlers import AppContext, dispatch_message
from bot.link_sources import LinkSource, LinkSourceError, resolve_http_source
from bot.queue import TaskQueue


class Response:
    def __init__(self, status: int, headers: dict[str, str] | None = None, html: str = "") -> None:
        self.status = status
        self.headers = headers or {}
        self.body = html.encode("utf-8")
        self.content = self
        self.charset = "utf-8"

    async def iter_chunked(self, size: int):
        for start in range(0, len(self.body), size):
            yield self.body[start:start + size]

    async def readexactly(self, size: int) -> bytes:
        prefix, self.body = self.body[:size], self.body[size:]
        if len(prefix) < size:
            raise asyncio.IncompleteReadError(prefix, size)
        return prefix


class LinkSourceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.responses: dict[tuple[str, str], Response] = {}
        self.requests: list[tuple[str, str, dict[str, str]]] = []

        @asynccontextmanager
        async def request(method: str, url: str, *, headers: dict[str, str], allow_redirects: bool):
            self.assertFalse(allow_redirects)
            self.requests.append((method, url, headers))
            yield self.responses[method, url]

        @asynccontextmanager
        async def client_session(**_kwargs):
            yield SimpleNamespace(request=request)

        http = SimpleNamespace(ClientError=ConnectionError, ClientSession=client_session, ClientTimeout=dict)
        patcher = patch("bot.link_sources.aiohttp", http)
        patcher.start()
        self.addCleanup(patcher.stop)

    def download_page(self, url: str, html: str) -> None:
        headers = {"Content-Type": "text/html; charset=utf-8"}
        self.responses["HEAD", url] = Response(200, headers)
        self.responses["GET", url] = Response(200, headers, html)

    async def start_bot(self) -> tuple[AppContext, TaskQueue, LinkStore]:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        config = Config.load(environ={
            "API_ID": "123", "API_HASH": "test", "DATA_DIR": str(root / "data"),
            "DOWNLOAD_DIR": str(root / "downloads"), "MIN_FREE_GB": "0",
        })
        config.download_dir.mkdir()
        queue = TaskQueue(config.db_path, config.temp_dir)
        await queue.start()
        self.addAsyncCleanup(queue.stop)
        store = LinkStore(config.db_path, config.download_dir)
        ctx = AppContext(
            config=config, owner_id=42, self_id=42, started_at=time.monotonic(), queue=queue, mirror=object(),
            fileserver=FileServer(store=store, port=8080, public_base_url="https://dl.example.test", ttl_hours=12),
        )
        return ctx, queue, store

    async def test_direct_file_redirect_keeps_the_original_url(self) -> None:
        url = "https://example.test/download"
        target = "https://example.test/download?signature=example"
        self.responses["HEAD", url] = Response(302, {"Location": target})
        self.responses["HEAD", target] = Response(200, {
            "Content-Type": "text/html", "Content-Disposition": 'attachment; filename="document.html"',
        })

        self.assertEqual(await resolve_http_source(url), LinkSource(url, attachment=True))
        self.assertEqual([method for method, _, _ in self.requests], ["HEAD", "HEAD"])

    async def test_prefers_download_links_and_verifies_a_public_cdn_redirect(self) -> None:
        page = "https://example.test/files/42?session=example"
        unavailable = "https://example.test/get/missing"
        download = "https://example.test/get/archive"
        cdn = "https://cdn.example.test/archive.zip?signature=example"
        self.download_page(page, """
            <base href="/get/">
            <a href="/manual.pdf">Manual</a>
            <a href="javascript:void(0)" download>Script action</a>
            <a href="missing" download>Missing</a>
            <a href="archive" download><strong>Download file</strong></a>
        """)
        self.responses["HEAD", unavailable] = Response(200, {"Content-Type": "text/html"})
        self.responses["HEAD", download] = Response(302, {"Location": cdn})
        self.responses["HEAD", cdn] = Response(200, {"Content-Type": "application/zip"})
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 443))]
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=addresses)):
            source = await resolve_http_source(page)

        self.assertEqual(source, LinkSource(cdn, referer="https://example.test/"))
        self.assertEqual(self.requests[-2:], [
            ("HEAD", download, {"Referer": page}), ("HEAD", cdn, {"Referer": "https://example.test/"}),
        ])

    async def test_embedded_stream_when_head_is_blocked(self) -> None:
        page = "https://example.test/video"
        stream = "https://example.test/files/stream.m3u8"
        self.download_page(page, '<video><source src="/files/stream.m3u8"></video>')
        self.responses["HEAD", page] = Response(403)
        self.responses["HEAD", stream] = Response(200, {"Content-Type": "application/vnd.apple.mpegurl"})

        self.assertEqual(await resolve_http_source(page), LinkSource(stream, media=True, referer=page))

    async def test_skips_private_page_links_and_leaves_media_extraction_to_ytdlp(self) -> None:
        page = "https://example.test/video"
        self.download_page(page, '<a href="http://127.0.0.1/file" download>Download file</a>')
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=addresses)):
            source = await resolve_http_source(page)

        self.assertEqual(source, LinkSource(page, media=True))
        self.assertEqual(self.requests, [("HEAD", page, {}), ("GET", page, {})])

    async def test_reports_a_page_that_refuses_normal_get(self) -> None:
        page = "https://example.test/blocked"
        self.download_page(page, "")
        self.responses["GET", page] = Response(403)

        with self.assertRaisesRegex(LinkSourceError, "returned HTTP 403"):
            await resolve_http_source(page)

    async def test_link_ignores_a_saved_landing_page_and_links_the_discovered_file(self) -> None:
        page = "https://example.test/archive"
        target = "https://example.test/download/42"
        self.download_page(page, '<a href="/download/42"><span>Download</span> archive</a>')
        self.responses["HEAD", target] = Response(200, {"Content-Type": "application/zip"})

        ctx, queue, store = await self.start_bot()
        legacy = ctx.config.download_dir / "old-download"
        legacy.write_text("<!doctype html><html>Landing page</html>", encoding="utf-8")

        async def save_legacy(task):
            task.download_output = _remember(DownloadOutput(legacy), ctx.config.download_dir)
            return "Saved before download-page detection"

        queue.submit("link", page, save_legacy, download_format="file")
        await asyncio.wait_for(queue._queue.join(), timeout=5)

        async def download(_mirror, *, download_dir, **_kwargs):
            path = download_dir / "archive.zip"
            path.write_bytes(b"archive")
            return path

        event = SimpleNamespace(sender_id=42, chat_id=42, raw_text=f".link {page} --ttl 2h", edit=AsyncMock())
        with patch("bot.handlers.download_via_aria2", side_effect=download) as aria2:
            self.assertTrue(await dispatch_message(event, ctx))
            await asyncio.wait_for(queue._queue.join(), timeout=5)

        self.assertEqual(aria2.await_args.kwargs["uri"], target)
        self.assertEqual(aria2.await_args.kwargs["referer"], page)
        entry, = store.list_active(limit=5)
        self.assertEqual(entry.file_path.read_bytes(), b"archive")
        self.assertIn("/archive.zip", event.edit.await_args.args[0])
        row = queue.list_history(1)[0]
        self.assertEqual(row["source"], page)
        self.assertEqual(row["retry_cmd"], f"{page} --ttl 2h")

    async def test_link_uses_ytdlp_for_accessible_media_pages_without_a_file_link(self) -> None:
        page = "https://example.test/watch"
        self.download_page(page, "<html><iframe src='/embedded'></iframe></html>")
        ctx, queue, store = await self.start_bot()

        async def download(_url, *, download_dir, **_kwargs):
            path = download_dir / "video.mp4"
            path.write_bytes(b"video")
            return path

        event = SimpleNamespace(sender_id=42, chat_id=42, raw_text=f".link {page}", edit=AsyncMock())
        with (
            patch("bot.handlers.download_media", side_effect=download) as ytdlp,
            patch("bot.handlers.download_via_aria2") as aria2,
        ):
            self.assertTrue(await dispatch_message(event, ctx))
            await asyncio.wait_for(queue._queue.join(), timeout=5)

        aria2.assert_not_awaited()
        self.assertEqual(ytdlp.await_args.args, (page,))
        self.assertIsNone(ytdlp.await_args.kwargs["cookies_file"])
        entry, = store.list_active(limit=5)
        self.assertEqual(entry.filename, "video.mp4")

    async def test_link_rejects_html_returned_in_place_of_the_file(self) -> None:
        url = "https://example.test/payload.zip"
        self.responses["HEAD", url] = Response(200, {"Content-Type": "application/zip"})
        ctx, queue, store = await self.start_bot()
        html = ctx.config.download_dir / "payload.zip"

        async def download(_mirror, **_kwargs):
            html.write_text("<!doctype html><html>Download page</html>", encoding="utf-8")
            return html

        event = SimpleNamespace(sender_id=42, chat_id=42, raw_text=f".link {url}", edit=AsyncMock())
        with (
            self.assertLogs("userbot.queue", level="ERROR"),
            patch("bot.handlers.download_via_aria2", side_effect=download),
        ):
            self.assertTrue(await dispatch_message(event, ctx))
            await asyncio.wait_for(queue._queue.join(), timeout=5)

        self.assertEqual(store.list_active(limit=5), [])
        self.assertFalse(html.exists())
        self.assertIn("The download server returned a web page", event.edit.await_args.args[0])
