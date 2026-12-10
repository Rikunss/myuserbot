"""Resolve direct files and files exposed by HTTP download pages."""

from __future__ import annotations

import asyncio
import ipaddress
import mimetypes
import re
import socket
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlsplit, urlunsplit

try:
    import aiohttp
except ImportError:  # pragma: no cover - fallback for tests without aiohttp
    aiohttp = None

HTML_TYPES = {"text/html", "application/xhtml+xml"}
STREAM_TYPES = {"application/vnd.apple.mpegurl", "application/x-mpegurl", "application/dash+xml", "audio/mpegurl"}
REDIRECTS = {301, 302, 303, 307, 308}
HEAD_RETRY_STATUSES = {403, 405, 501}
MEDIA_META = {"og:video", "og:video:url", "og:video:secure_url", "og:audio", "og:audio:url", "twitter:player:stream"}
MAX_PAGE_BYTES = 512 * 1024
MAX_FILE_LINKS = 6
HTML_PREFIX = re.compile(rb"\s*(?:\xef\xbb\xbf\s*)?(?:<!doctype\s+html\b|<html\b|<head\b|<body\b)", re.I)


class LinkSourceError(RuntimeError):
    """A download page could not provide a file."""


@dataclass(frozen=True)
class LinkSource:
    url: str
    media: bool = False
    referer: str | None = None
    attachment: bool = False


@dataclass(frozen=True)
class _Response:
    url: str
    status: int
    kind: str | None
    html: str = ""

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


def _http_url(reference: str, base: str = "") -> str | None:
    reference = reference.strip()
    if not reference or any(ord(char) < 32 for char in reference):
        return None
    try:
        candidate = urldefrag(urljoin(base, reference))[0].replace(" ", "%20")
        parts = urlsplit(candidate)
        if parts.scheme in {"http", "https"} and parts.hostname and parts.username is None:
            if parts.port is None or parts.port > 0:
                return candidate
    except ValueError:
        pass
    return None


class _DownloadPage(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.base: str | None = None
        self.links: list[tuple[int, str]] = []
        self.anchor: tuple[str, list[str]] | None = None
        self.media_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        if tag == "base" and self.base is None:
            self.base = fields.get("href")
        elif tag == "a":
            self._finish_anchor()
            href = fields.get("href")
            if href:
                if "download" in fields or "download" in (fields.get("rel") or "").lower().split():
                    self.links.append((0, href))
                else:
                    self.anchor = (href, [fields.get("aria-label") or "", fields.get("title") or ""])
        elif tag == "button" and (url := fields.get("data-download-url")):
            self.links.append((0, url))
        elif tag in {"video", "audio"}:
            self.media_depth += 1
            if url := fields.get("src"):
                self.links.append((2, url))
        elif tag == "source" and self.media_depth and (url := fields.get("src")):
            self.links.append((2, url))
        elif tag == "meta" and (fields.get("property") or fields.get("name") or "").lower() in MEDIA_META:
            if url := fields.get("content"):
                self.links.append((2, url))

    def handle_data(self, data: str) -> None:
        if self.anchor is not None:
            self.anchor[1].append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._finish_anchor()
        elif tag in {"video", "audio"}:
            self.media_depth = max(0, self.media_depth - 1)

    def close(self) -> None:
        super().close()
        self._finish_anchor()

    def _finish_anchor(self) -> None:
        if self.anchor is None:
            return
        href, labels = self.anchor
        self.anchor = None
        priority = 1 if re.search(r"\bdownload\b", " ".join(labels), re.I) else 3
        self.links.append((priority, href))


def _published_links(page: _Response) -> list[str]:
    parser = _DownloadPage()
    parser.feed(page.html)
    parser.close()
    base = (_http_url(parser.base, page.url) if parser.base else None) or page.url
    urls = {}
    for priority, reference in sorted(parser.links, key=lambda link: link[0]):
        url = _http_url(reference, base)
        if url is None or url == page.url or url in urls:
            continue
        if priority == 3:
            file_type, encoding = mimetypes.guess_type(urlsplit(url).path)
            if not encoding and (not file_type or file_type in HTML_TYPES):
                continue
        urls[url] = None
        if len(urls) == MAX_FILE_LINKS:
            break
    return list(urls)


def _origin(url: str) -> tuple[str, str | None, int]:
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def _referer(page_url: str, target: str) -> str | None:
    if _origin(page_url) == _origin(target):
        return page_url
    page = urlsplit(page_url)
    if page.scheme == "https" and urlsplit(target).scheme == "http":
        return None
    return urlunsplit((page.scheme, page.netloc, "/", "", ""))


async def _can_follow_page_link(page_url: str, target: str) -> bool:
    # Skip cross-origin links that resolve to private addresses during discovery.
    if _origin(page_url) == _origin(target):
        return True
    _, host, port = _origin(target)
    try:
        addresses = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    ips = [ipaddress.ip_address(address[4][0]) for address in addresses]
    return bool(ips) and all(ip.is_global and not ip.is_multicast for ip in ips)


def _response_kind(url: str, headers) -> str | None:
    disposition = headers.get("Content-Disposition", "").split(";", 1)[0].strip().lower()
    content_type = headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if disposition == "attachment":
        return "attachment"
    if content_type in HTML_TYPES:
        return "page"
    if content_type in STREAM_TYPES or urlsplit(url).path.lower().endswith((".m3u8", ".mpd")):
        return "media"
    return "file" if content_type else None


async def _inspect_url(session, url: str, method: str, *, page_url: str | None = None) -> _Response | None:
    try:
        for _ in range(6):
            headers = {}
            if page_url is not None:
                if not await _can_follow_page_link(page_url, url):
                    return None
                if referer := _referer(page_url, url):
                    headers["Referer"] = referer
            async with session.request(method, url, headers=headers, allow_redirects=False) as response:
                if response.status in REDIRECTS and (location := response.headers.get("Location")):
                    resolved = _http_url(location, url)
                    if resolved is None or resolved == url:
                        return None
                    url = resolved
                    continue
                kind = _response_kind(url, response.headers)
                if method == "HEAD" or not 200 <= response.status < 300:
                    return _Response(url, response.status, kind)

                prefix = b""
                if kind is None:
                    try:
                        prefix = await response.content.readexactly(512)
                    except asyncio.IncompleteReadError as exc:
                        prefix = exc.partial
                    kind = "page" if HTML_PREFIX.match(prefix) else "file"
                if kind != "page" or page_url is not None:
                    return _Response(url, response.status, kind)
                data = bytearray(prefix)
                async for chunk in response.content.iter_chunked(16 * 1024):
                    data.extend(chunk[:MAX_PAGE_BYTES - len(data)])
                    if len(data) >= MAX_PAGE_BYTES:
                        break
                try:
                    html = data.decode(response.charset or "utf-8", errors="replace")
                except LookupError:
                    html = data.decode("utf-8", errors="replace")
                return _Response(url, response.status, kind, html)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        pass
    return None


async def _find_page_file(session, page: _Response) -> LinkSource | None:
    for url in _published_links(page):
        response = await _inspect_url(session, url, "HEAD", page_url=page.url)
        if response is not None and (response.status in HEAD_RETRY_STATUSES or (response.ok and response.kind is None)):
            response = await _inspect_url(session, url, "GET", page_url=page.url)
        if response is not None and response.ok and response.kind in {"file", "attachment", "media"}:
            return LinkSource(
                response.url, media=response.kind == "media", referer=_referer(page.url, response.url),
                attachment=response.kind == "attachment",
            )
    return None


async def resolve_http_source(url: str) -> LinkSource:
    """Keep direct URLs on aria2 and look for a file or media on HTML pages."""
    if aiohttp is None or _http_url(url) is None:
        return LinkSource(url)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as session:
        try:
            head = await asyncio.wait_for(_inspect_url(session, url, "HEAD"), timeout=8)
        except asyncio.TimeoutError:
            return LinkSource(url)
        if head is None or (not head.ok and head.status not in HEAD_RETRY_STATUSES):
            return LinkSource(url)
        if head.ok and head.kind in {"file", "attachment", "media"}:
            return LinkSource(url, media=head.kind == "media", attachment=head.kind == "attachment")

        try:
            page = await asyncio.wait_for(_inspect_url(session, url, "GET"), timeout=8)
        except asyncio.TimeoutError:
            page = None
        if page is None or not page.ok:
            if head.kind == "page" or (page is not None and page.kind == "page"):
                detail = f" returned HTTP {page.status}" if page is not None else " could not be read"
                raise LinkSourceError(f"The download page{detail}. Try a direct file URL.")
            return LinkSource(url)
        if page.kind != "page":
            return LinkSource(url, media=page.kind == "media", attachment=page.kind == "attachment")
        try:
            found = await asyncio.wait_for(_find_page_file(session, page), timeout=12)
        except asyncio.TimeoutError:
            found = None
        return found or LinkSource(page.url, media=True)


def is_html_page(path: Path) -> bool:
    """Recognize an HTML page saved where a file download was expected."""
    if not path.is_file():
        return False
    with path.open("rb") as file:
        return bool(HTML_PREFIX.match(file.read(4096)))
