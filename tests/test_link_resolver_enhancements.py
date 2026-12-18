"""Tests for stronger .link page discovery, cookies/headers, and known hosts."""

from __future__ import annotations

import asyncio
import socket
import sys
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot.config import Config
from bot.fileserver import FileServer, LinkStore
from bot.handlers import AppContext, _parse_link_args, dispatch_message
from bot.link_sources import LinkSource, resolve_http_source
from bot.queue import TaskQueue

DRIVE_URL = "https://drive.usercontent.google.com/download?" + urlencode(
    {"id": "FILEID123456789", "export": "download", "confirm": "t"},
)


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


class LinkEnhancementTests(unittest.IsolatedAsyncioTestCase):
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
            config=config, owner_id=42, self_id=42, started_at=time.monotonic(), queue=queue,
            mirror=object(),
            fileserver=FileServer(store=store, port=8080, public_base_url="https://dl.example.test", ttl_hours=12),
        )
        return ctx, queue, store

    async def test_jsonld_and_inline_script_files_are_found(self) -> None:
        page = "https://example.test/landing"
        clip = "https://example.test/media/clip.mp4"
        report = "https://example.test/files/report.pdf"
        self.download_page(page, """
            <script type="application/ld+json">
                {"@type": "VideoObject", "contentUrl": "https://example.test/media/clip.mp4"}
            </script>
            <script>
                window.cfg = {"downloadUrl": "https:\\/\\/example.test\\/files\\/report.pdf"};
                var extra = "https://example.test/files/archive.zip?token=1";
            </script>
        """)
        self.responses["HEAD", clip] = Response(404)
        self.responses["HEAD", report] = Response(200, {"Content-Type": "application/pdf"})

        source = await resolve_http_source(page)

        self.assertEqual(source, LinkSource(report, referer=page))
        self.assertEqual(self.requests, [
            ("HEAD", page, {}), ("GET", page, {}),
            ("HEAD", clip, {"Referer": page}), ("HEAD", report, {"Referer": page}),
        ])

    async def test_extra_headers_go_to_page_and_same_site_only(self) -> None:
        page = "https://example.test/files/1"
        link = "https://example.test/dl/1"
        cdn = "https://cdn.other.test/file.zip"
        self.download_page(page, '<a href="/dl/1" download>Download file</a>')
        self.responses["HEAD", link] = Response(302, {"Location": cdn})
        self.responses["HEAD", cdn] = Response(200, {"Content-Type": "application/zip"})
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 443))]
        extra = {"Cookie": "sid=1", "User-Agent": "Mozilla/5.0"}

        with patch.object(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=addresses)):
            source = await resolve_http_source(page, headers=extra)

        self.assertEqual(source, LinkSource(cdn, referer="https://example.test/"))
        page_requests = [headers for _, url, headers in self.requests if url in {page, link}]
        self.assertTrue(page_requests)
        for headers in page_requests:
            self.assertEqual(headers.get("Cookie"), "sid=1")
            self.assertEqual(headers.get("User-Agent"), "Mozilla/5.0")
        cdn_headers = [headers for _, url, headers in self.requests if url == cdn]
        self.assertEqual(cdn_headers, [{"Referer": "https://example.test/"}])

    async def test_dropbox_github_and_pixeldrain_rewrites(self) -> None:
        dropbox = "https://www.dropbox.com/s/abc/file.zip?dl=0"
        dropbox_direct = "https://www.dropbox.com/s/abc/file.zip?dl=1"
        self.responses["HEAD", dropbox_direct] = Response(200, {"Content-Type": "application/zip"})
        self.assertEqual(
            await resolve_http_source(dropbox), LinkSource(dropbox_direct),
        )

        self.requests.clear()
        blob = "https://github.com/user/repo/blob/main/src/app.zip"
        raw = "https://raw.githubusercontent.com/user/repo/main/src/app.zip"
        self.responses["HEAD", raw] = Response(200, {"Content-Type": "application/zip"})
        self.assertEqual(await resolve_http_source(blob), LinkSource(raw))

        self.requests.clear()
        pixel = "https://pixeldrain.com/u/AbC123"
        api = "https://pixeldrain.com/api/file/AbC123?download"
        self.responses["HEAD", api] = Response(200, {
            "Content-Type": "application/zip", "Content-Disposition": 'attachment; filename="a.zip"',
        })
        self.assertEqual(await resolve_http_source(pixel), LinkSource(api, attachment=True))

    async def test_google_drive_uses_confirm_form(self) -> None:
        page = "https://drive.google.com/file/d/FILEID123456789/view?usp=sharing"
        html = """
            <html><body>
            <form id="download-form" action="https://drive.usercontent.google.com/download" method="get">
                <input name="id" value="FILEID123456789">
                <input name="export" value="download">
                <input name="confirm" value="t">
                <input name="uuid" value="abc-123">
            </form>
            </body></html>
        """
        self.responses["GET", DRIVE_URL] = Response(200, {"Content-Type": "text/html"}, html)

        source = await resolve_http_source(page)

        self.assertEqual(
            source,
            LinkSource(DRIVE_URL + "&uuid=abc-123", attachment=True),
        )

    async def test_cookie_and_header_option_parsing(self) -> None:
        raw, ttl_hours, ttl_arg, share, max_downloads, headers = _parse_link_args(
            'https://example.test/a.zip --ttl 2h --cookie "sid=1; theme=dark" '
            '--header "User-Agent: Mozilla/5.0" --header "Accept-Language: id"',
            12,
        )
        self.assertEqual(raw, "https://example.test/a.zip")
        self.assertEqual((ttl_hours, ttl_arg, share, max_downloads), (2.0, "2h", False, None))
        self.assertEqual(headers, {
            "Cookie": "sid=1; theme=dark",
            "User-Agent": "Mozilla/5.0",
            "Accept-Language": "id",
        })
        with self.assertRaisesRegex(ValueError, "--cookie"):
            _parse_link_args("https://example.test/a --cookie bad", 12)
        with self.assertRaisesRegex(ValueError, "cannot be changed"):
            _parse_link_args('https://example.test/a --header "Host: evil.test"', 12)
        with self.assertRaisesRegex(ValueError, "more than once"):
            _parse_link_args(
                'https://example.test/a --header "User-Agent: A" --header "user-agent: B"', 12,
            )
        with self.assertRaisesRegex(ValueError, "once"):
            _parse_link_args(
                'https://example.test/a --cookie "a=1" --header "Cookie: b=2"', 12,
            )

    async def test_ytdlp_page_failure_reports_the_underlying_reason(self) -> None:
        from bot.ytdl import YtdlError

        page = "https://example.test/watch"
        self.download_page(page, "<html><iframe src='/embedded'></iframe></html>")
        ctx, queue, store = await self.start_bot()
        event = SimpleNamespace(
            sender_id=42, chat_id=42, raw_text=f".link {page}", edit=AsyncMock(),
        )
        with patch(
            "bot.handlers.download_media",
            AsyncMock(side_effect=YtdlError("Unsupported URL: this page needs JavaScript")),
        ):
            self.assertTrue(await dispatch_message(event, ctx))
            await asyncio.wait_for(queue._queue.join(), timeout=5)

        message = event.edit.await_args.args[0]
        self.assertIn("Could not download media from this page", message)
        self.assertIn("this page needs JavaScript", message)
        self.assertIn("--cookie/--header", message)
        self.assertEqual(store.list_active(limit=5), [])

    async def test_ytdlp_piracy_block_is_reported_clearly(self) -> None:
        from bot.ytdl import YtdlError

        page = "https://example.test/watch"
        self.download_page(page, "<html><iframe src='/embedded'></iframe></html>")
        ctx, queue, store = await self.start_bot()
        event = SimpleNamespace(
            sender_id=42, chat_id=42, raw_text=f".link {page}", edit=AsyncMock(),
        )
        with patch(
            "bot.handlers.download_media",
            AsyncMock(side_effect=YtdlError(
                "ERROR: [Piracy] This website is no longer supported since it has been "
                "determined to be primarily used for piracy."
            )),
        ):
            self.assertTrue(await dispatch_message(event, ctx))
            await asyncio.wait_for(queue._queue.join(), timeout=5)

        message = event.edit.await_args.args[0]
        self.assertIn("blocked by yt-dlp", message)
        self.assertIn("Use a direct file URL", message)
        self.assertNotIn("--cookie/--header", message)

    async def test_link_command_passes_cookie_and_headers_to_resolver_and_aria2(self) -> None:
        page = "https://example.test/landing"
        target = "https://example.test/file.zip"
        self.download_page(page, '<a href="/file.zip" download>Download archive</a>')
        self.responses["HEAD", target] = Response(200, {"Content-Type": "application/zip"})
        ctx, queue, store = await self.start_bot()

        async def download(_mirror, *, download_dir, **kwargs):
            path = Path(download_dir) / "file.zip"
            path.write_bytes(b"archive")
            return path

        event = SimpleNamespace(
            sender_id=42, chat_id=42,
            raw_text=f".link {page} --cookie \"sid=1\" --header \"User-Agent: TestUA\"",
            edit=AsyncMock(),
        )
        with patch("bot.handlers.download_via_aria2", side_effect=download) as aria2:
            self.assertTrue(await dispatch_message(event, ctx))
            await asyncio.wait_for(queue._queue.join(), timeout=5)

        kwargs = aria2.await_args.kwargs
        self.assertEqual(kwargs["uri"], target)
        self.assertEqual(kwargs["headers"], {"Cookie": "sid=1", "User-Agent": "TestUA"})
        page_headers = [headers for _, url, headers in self.requests if url == page]
        self.assertTrue(page_headers)
        self.assertTrue(all(headers.get("Cookie") == "sid=1" for headers in page_headers))
        entry, = store.list_active(limit=5)
        self.assertEqual(entry.filename, "file.zip")


if __name__ == "__main__":
    unittest.main()
