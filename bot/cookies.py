"""Read and save YouTube cookies from the owner's messages."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path


MAX_COOKIE_FILE_BYTES = 64 * 1024
NETSCAPE_HEADER = "# Netscape HTTP Cookie File"
COOKIE_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
COOKIE_VALUE = re.compile(r"[\x21\x23-\x2B\x2D-\x3A\x3C-\x5B\x5D-\x7E]*")
COOKIE_DOMAIN = re.compile(r"\.?[a-z0-9-]+(?:\.[a-z0-9-]+)*")
NETSCAPE_ERROR = "Invalid Netscape cookie file format."


class CookieInputError(ValueError):
    """A cookie input or storage error that omits cookie values."""


def _valid_pair(name: str, value: str) -> bool:
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    return COOKIE_NAME.fullmatch(name) is not None and COOKIE_VALUE.fullmatch(value) is not None


def _parse_cookie_header(text: str) -> list[str]:
    error = "Enter cookies in the format `NAME=value; OTHER=value`."
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise CookieInputError(error)
    if text[:7].lower() == "cookie:":
        text = text[7:].strip()

    rows = []
    for pair in text.rstrip(";").split(";"):
        name, separator, value = pair.strip().partition("=")
        name, value = name.strip(), value.strip()
        if not separator or not _valid_pair(name, value):
            raise CookieInputError(error)
        rows.append(f".youtube.com\tTRUE\t/\tTRUE\t0\t{name}\t{value}")
    return rows


def _parse_netscape_rows(lines: list[str]) -> list[str]:
    rows = []
    for line in lines:
        if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        fields = line.split("\t")
        if len(fields) != 7:
            raise CookieInputError(NETSCAPE_ERROR)
        domain, subdomains, path, secure, expires, name, value = fields
        cookie_domain = domain.removeprefix("#HttpOnly_").lower()
        host = cookie_domain.removeprefix(".")
        if host not in {"youtube.com", "youtu.be"} and not host.endswith(".youtube.com"):
            continue
        if (
            COOKIE_DOMAIN.fullmatch(cookie_domain) is None
            or subdomains != ("TRUE" if cookie_domain.startswith(".") else "FALSE")
            or not path.startswith("/")
            or secure not in {"TRUE", "FALSE"}
            or re.fullmatch(r"[0-9]{0,20}", expires) is None
            or not _valid_pair(name, value)
        ):
            raise CookieInputError(NETSCAPE_ERROR)
        rows.append(line)

    if not rows:
        raise CookieInputError("The Netscape file contains no YouTube cookies.")
    return rows


def parse_youtube_cookies(text: str) -> str:
    """Normalize a Cookie header or Netscape file into a YouTube cookie jar."""
    try:
        size = len(text.encode("utf-8"))
    except UnicodeError:
        raise CookieInputError("Invalid cookie text.") from None
    if size > MAX_COOKIE_FILE_BYTES:
        raise CookieInputError("The cookie file exceeds 64 KiB.")

    text = text.removeprefix("\ufeff").strip(" ")
    normalized = text.replace("\r\n", "\n")
    header, _, rows = normalized.partition("\n")
    if header in {NETSCAPE_HEADER, "# HTTP Cookie File"}:
        if re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]", normalized):
            raise CookieInputError(NETSCAPE_ERROR)
        lines = _parse_netscape_rows(rows.split("\n"))
    else:
        lines = _parse_cookie_header(text)
    return "\n".join([NETSCAPE_HEADER, *lines, ""])


def write_youtube_cookies(path: Path, text: str, *, download_dir: Path) -> None:
    """Replace the cookie jar atomically using a temporary file in the same directory."""
    temporary_path = None
    try:
        directory = path.parent.resolve()
        if directory.is_relative_to(download_dir.resolve()):
            raise CookieInputError("Set DATA_DIR outside the download folder to save cookies.")
        directory.mkdir(parents=True, exist_ok=True)
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="\n", dir=directory,
                prefix=".youtube-cookies-", suffix=".secret", delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(text)
                temporary.flush()
                os.fsync(temporary.fileno())
            temporary_path.replace(directory / path.name)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
    except (OSError, RuntimeError):
        raise CookieInputError("Could not save YouTube cookies in DATA_DIR.") from None
