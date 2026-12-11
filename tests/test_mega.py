"""Exercise public MEGA share parsing, folder metadata, and file integrity."""

from __future__ import annotations

import asyncio
import base64
import json
import tempfile
import unittest
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlsplit

from bot.mega import AES, MegaError, MegaShare, _encrypted_chunks, download_mega_file, list_mega_folder, parse_mega_share


def encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


FOLDER_URL = f"https://mega.nz/folder/Folder01#{encode(bytes(16))}"


class MegaShareTests(unittest.TestCase):
    def test_public_file_folder_and_subfolder_urls(self) -> None:
        folder = parse_mega_share(FOLDER_URL)
        self.assertIsNotNone(folder)
        self.assertTrue(folder.is_folder)
        self.assertEqual(folder.handle, "Folder01")
        nested = parse_mega_share(f"{FOLDER_URL}/folder/Nested01")
        self.assertTrue(nested.is_folder)
        self.assertEqual(nested.node, "Nested01")
        child = parse_mega_share(folder.file_url("File0001"))
        self.assertFalse(child.is_folder)
        self.assertEqual((child.kind, child.handle, child.node), ("folder", "Folder01", "File0001"))

        key = encode(bytes(32))
        direct = parse_mega_share(f"https://mega.nz/file/File0001#{key}")
        self.assertEqual(direct, parse_mega_share(f"https://mega.co.nz/#!File0001!{key}"))
        self.assertEqual(folder, parse_mega_share(f"https://mega.nz/#F!Folder01!{encode(bytes(16))}"))
        self.assertIsNone(parse_mega_share(f"https://mega.nz.example.test/file/File0001#{key}"))

    def test_recognized_megalinks_require_the_share_key(self) -> None:
        with self.assertRaisesRegex(MegaError, "complete share key"):
            parse_mega_share("https://mega.nz/folder/Folder01")
        with self.assertRaisesRegex(MegaError, "invalid file or folder ID"):
            parse_mega_share(f"{FOLDER_URL}/file/bad")


class MegaRangeTests(unittest.IsolatedAsyncioTestCase):
    async def test_quota_failure_closes_pending_requests(self) -> None:
        all_started = asyncio.Event()
        active = set()

        @asynccontextmanager
        async def get(url: str):
            active.add(url)
            if len(active) == 4:
                all_started.set()
            try:
                await all_started.wait()
                if "/0-" in url:
                    yield SimpleNamespace(status=509)
                else:
                    await asyncio.Future()
            finally:
                active.remove(url)

        session = SimpleNamespace(get=get)
        async with aclosing(_encrypted_chunks(session, "https://download.example.test/id", 8 * 1024 * 1024)) as chunks:
            with self.assertRaisesRegex(MegaError, "transfer quota"):
                await asyncio.wait_for(anext(chunks), timeout=5)
            self.assertFalse(active)


@unittest.skipUnless(AES is not None, "PyCryptodome is optional for MEGA downloads")
class MegaDownloadTests(unittest.IsolatedAsyncioTestCase):
    def attributes(self, name: str, key: bytes) -> str:
        raw = b"MEGA" + json.dumps({"n": name}).encode()
        return encode(AES.new(key, AES.MODE_CBC, iv=bytes(16)).encrypt(raw + bytes(-len(raw) % 16)))

    def node(self, handle: str, name: str, node_type: int, key: bytes, *, parent: str = "") -> dict:
        wrapping = AES.new(bytes(16), AES.MODE_ECB)
        return {
            "h": handle, "p": parent, "t": node_type, "s": 11, "k": f"Folder01:{encode(wrapping.encrypt(key))}",
            "a": self.attributes(name, key[:16]),
        }

    async def test_public_folder_decodes_paths_and_lists_a_selected_subfolder(self) -> None:
        nodes = [
            self.node("Root0001", "Shared folder", 1, bytes(range(16))),
            self.node("Nested01", "Videos", 1, bytes(range(1, 17)), parent="Root0001"),
            self.node("File0001", "video.mp4", 0, bytes(32), parent="Nested01"),
            self.node("File0002", "notes.txt", 0, bytes(32), parent="Root0001"),
        ]

        @asynccontextmanager
        async def session():
            yield object()

        with patch("bot.mega._session", session), patch("bot.mega._api", return_value={"f": nodes}) as api:
            folder = await list_mega_folder(parse_mega_share(FOLDER_URL))
            subfolder = await list_mega_folder(parse_mega_share(f"{FOLDER_URL}/folder/Nested01"))

        self.assertEqual(folder.name, "Shared folder")
        self.assertEqual([file.display_path for file in folder.files], ["notes.txt", "Videos/video.mp4"])
        self.assertEqual(subfolder.name, "Videos")
        self.assertEqual([file.display_path for file in subfolder.files], ["video.mp4"])
        self.assertEqual(api.await_args.args[1], {"a": "f", "c": 1, "r": 1})
        self.assertEqual(api.await_args.kwargs, {"folder": "Folder01"})

    def encrypted_file(self, chunks: list[bytes]) -> tuple[MegaShare, dict, bytes]:
        plaintext = b"".join(chunks)
        file_key = bytes(range(16))
        nonce = b"testiv01"
        cipher = AES.new(file_key, AES.MODE_ECB)

        def xor(left: bytes, right: bytes) -> bytes:
            return bytes(x ^ y for x, y in zip(left, right))

        tag = bytes(16)
        for chunk in chunks:
            padded = chunk.ljust((len(chunk) + 15) // 16 * 16, b"\0")
            block_tag = nonce * 2
            for offset in range(0, len(padded), 16):
                block_tag = cipher.encrypt(xor(block_tag, padded[offset:offset + 16]))
            tag = cipher.encrypt(xor(tag, block_tag))
        suffix = nonce + xor(tag[:4], tag[4:8]) + xor(tag[8:12], tag[12:])
        share = MegaShare("file", "File0001", xor(file_key, suffix) + suffix)
        encrypted = AES.new(file_key, AES.MODE_CTR, nonce=nonce).encrypt(plaintext)
        meta = {"at": self.attributes("clip.mp4", file_key), "g": "https://download.example.test/id", "s": len(plaintext)}
        return share, meta, encrypted

    async def test_stream_decrypts_two_chunks_and_rejects_corrupted_data(self) -> None:
        chunks = [b"x" * 131072, b"Last block with partial bytes"]
        share, meta, encrypted = self.encrypted_file(chunks)

        for corrupt in (False, True):
            with self.subTest(corrupt=corrupt), tempfile.TemporaryDirectory() as tmp:
                remaining = encrypted[:-1] + bytes([encrypted[-1] ^ 1]) if corrupt else encrypted

                async def readexactly(size: int) -> bytes:
                    nonlocal remaining
                    block, remaining = remaining[:size], remaining[size:]
                    if len(block) != size:
                        raise asyncio.IncompleteReadError(block, size)
                    return block

                @asynccontextmanager
                async def get(url: str):
                    self.assertEqual(url, meta["g"])
                    yield SimpleNamespace(status=200, raise_for_status=Mock(), content=SimpleNamespace(readexactly=readexactly))

                @asynccontextmanager
                async def session():
                    yield SimpleNamespace(get=get)

                reporter = SimpleNamespace(update=AsyncMock())
                with patch("bot.mega._session", session), patch("bot.mega._api", return_value=meta) as api:
                    if corrupt:
                        with self.assertRaisesRegex(MegaError, "failed its integrity check"):
                            await download_mega_file(share, Path(tmp), reporter, asyncio.Event())
                    else:
                        path = await download_mega_file(share, Path(tmp), reporter, asyncio.Event())
                        self.assertEqual(path.name, "clip.mp4")
                        self.assertEqual(path.read_bytes(), b"".join(chunks))
                        self.assertEqual(reporter.update.await_count, 2)
                self.assertEqual(api.await_args.args[1], {"a": "g", "g": 1, "ssl": 2, "p": "File0001"})

    async def test_parallel_download_verifies_chunks_received_out_of_order(self) -> None:
        sizes = [16, 32, 48, 64, 64, 64, 64, 5]
        plaintext = [bytes([index]) * size for index, size in enumerate(sizes)]
        share, meta, encrypted = self.encrypted_file(plaintext)
        meta["g"] += "?ticket=example"
        initial_requests_started = asyncio.Event()
        second_request_finished = asyncio.Event()
        ranges = []
        active = 0
        peak = 0

        @asynccontextmanager
        async def get(url: str):
            nonlocal active, peak
            parts = urlsplit(url)
            self.assertEqual(parts.query, "ticket=example")
            start, end = map(int, parts.path.removeprefix("/id/").split("-"))
            ranges.append((start, end))
            active += 1
            peak = max(peak, active)
            if active == 4:
                initial_requests_started.set()
            try:
                await initial_requests_started.wait()
                if start == 0:
                    await second_request_finished.wait()
                yield SimpleNamespace(
                    status=200, content_length=end - start + 1, raise_for_status=Mock(),
                    content=SimpleNamespace(readexactly=AsyncMock(return_value=encrypted[start:end + 1])),
                )
                if start == 16:
                    second_request_finished.set()
            finally:
                active -= 1

        @asynccontextmanager
        async def session():
            yield SimpleNamespace(get=get)

        reporter = SimpleNamespace(update=AsyncMock())
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.multiple("bot.mega", CHUNK_STEP=16, MAX_CHUNK_SIZE=64, SINGLE_STREAM_MAX_SIZE=256),
            patch("bot.mega._session", session),
            patch("bot.mega._api", return_value=meta),
        ):
            path = await asyncio.wait_for(download_mega_file(share, Path(tmp), reporter, asyncio.Event()), timeout=5)
            self.assertEqual(path.read_bytes(), b"".join(plaintext))

        self.assertEqual(peak, 4)
        self.assertEqual(active, 0)
        self.assertCountEqual(
            ranges, [(0, 15), (16, 47), (48, 95), (96, 159), (160, 223), (224, 287), (288, 351), (352, 356)],
        )
