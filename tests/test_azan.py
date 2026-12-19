"""Tests for the .azan prayer times command."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot.azan import (
    AzanError,
    _choose_geocode,
    _parse_aladhan_payload,
    _parse_myquran_payload,
    choose_location,
    fetch_prayer_times,
    format_prayer_times,
    handle_azan,
)
from bot.config import Config
from bot.handlers import AppContext, build_help_text, dispatch_message

MYQURAN_INFO = {
    "place": "Kota Tangerang, Banten",
    "date_label": "Sabtu, 19/12/2026",
    "hijri": None,
    "times": {
        "imsak": "04:00", "subuh": "04:10", "terbit": "05:36", "dhuha": "06:05",
        "dzuhur": "11:50", "ashar": "15:18", "maghrib": "18:05", "isya": "19:21",
    },
    "source": "Kemenag RI (myQuran)",
}
TIGARAKSA_INFO = {
    "place": "Tigaraksa, Kabupaten Tangerang, Banten",
    "date_label": "Sabtu, 19/12/2026",
    "hijri": "10 Rajab 1448 H",
    "times": {
        "imsak": "04:01", "subuh": "04:11", "terbit": "05:36",
        "dzuhur": "11:51", "ashar": "15:18", "maghrib": "18:06", "isya": "19:22",
    },
    "source": "Aladhan (metode Kemenag, koordinat OpenStreetMap)",
}


class FakeEvent:
    def __init__(self, text: str = "", *, chat_id: int = 42, message_id: int = 1, sender_id: int = 42) -> None:
        self.raw_text = text
        self.chat_id = chat_id
        self.id = message_id
        self.sender_id = sender_id
        self.sender = None
        self.chat = None
        self.message = self
        self.date = None
        self.edits: list[str] = []
        self.replies: list[str] = []

    async def edit(self, text: str, **_kwargs) -> None:
        self.edits.append(text)

    async def reply(self, text: str, **_kwargs):
        self.replies.append(text)
        return FakeEvent("", chat_id=self.chat_id, message_id=self.id + 1, sender_id=self.sender_id)

    async def delete(self) -> None:
        return None

    async def get_input_chat(self) -> int:
        return self.chat_id

    async def get_reply_message(self):
        return None


class AzanTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = Config.load(environ={
            "API_ID": "123", "API_HASH": "test",
            "DOWNLOAD_DIR": str(self.root / "downloads"),
            "DATA_DIR": str(self.root / "data"),
            "MIN_FREE_GB": "0",
        })
        self.config.download_dir.mkdir(parents=True, exist_ok=True)
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        self.client = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(id=900)))
        self.ctx = AppContext(
            config=self.config, owner_id=42, self_id=42, started_at=time.monotonic(),
            stop_event=asyncio.Event(), client=self.client,
        )

    def test_choose_location_prefers_requested_city_type(self) -> None:
        results = [
            {"id": "a", "lokasi": "KAB. TANGERANG"},
            {"id": "b", "lokasi": "KOTA TANGERANG"},
            {"id": "c", "lokasi": "KOTA TANGERANG SELATAN"},
        ]
        self.assertEqual(choose_location(results, "tangerang")["id"], "b")
        self.assertEqual(choose_location(results, "kota tangerang")["id"], "b")
        self.assertEqual(choose_location(results, "kab tangerang")["id"], "a")
        self.assertEqual(choose_location(results, "Kab. Tangerang")["id"], "a")
        self.assertIsNone(choose_location([], "tangerang"))

    def test_parse_myquran_and_format(self) -> None:
        payload = {
            "status": True,
            "data": {
                "kabko": "KOTA TANGERANG",
                "prov": "BANTEN",
                "jadwal": {"2026-12-19": {
                    "tanggal": "Sabtu, 19/12/2026",
                    "imsak": "04:00", "subuh": "04:10", "terbit": "05:36", "dhuha": "06:05",
                    "dzuhur": "11:50", "ashar": "15:18", "maghrib": "18:05", "isya": "19:21",
                }},
            },
        }
        info = _parse_myquran_payload(
            payload, fallback_name="tangerang", today=datetime(2026, 12, 19, 12, 0),
        )
        self.assertEqual(info["place"], "Kota Tangerang, Banten")
        self.assertEqual(info["times"]["subuh"], "04:10")
        self.assertEqual(info["source"], "Kemenag RI (myQuran)")
        text = format_prayer_times(info)
        self.assertIn("**Jadwal Sholat — Kota Tangerang, Banten**", text)
        self.assertIn("• Tanggal: `Sabtu, 19/12/2026`", text)
        self.assertIn("• Subuh: `04:10`", text)
        self.assertIn("• Dzuhur: `11:50`", text)
        self.assertIn("• Maghrib: `18:05`", text)
        self.assertIn("Sumber: `Kemenag RI (myQuran)`", text)
        with self.assertRaises(AzanError):
            _parse_myquran_payload({"status": False}, fallback_name="x")

    def test_parse_aladhan_and_geocode_choice(self) -> None:
        payload = {
            "code": 200,
            "status": "OK",
            "data": {
                "timings": {
                    "Imsak": "04:01", "Fajr": "04:11", "Sunrise": "05:36 (WIB)",
                    "Dhuhr": "11:51", "Asr": "15:18", "Maghrib": "18:06", "Isha": "19:22",
                },
                "date": {"hijri": {"day": "10", "month": {"number": 7, "en": "Rajab"}, "year": "1448"}},
            },
        }
        info = _parse_aladhan_payload(
            payload, "Tigaraksa, Kabupaten Tangerang, Banten", today=datetime(2026, 12, 19, 12, 0),
        )
        self.assertEqual(info["hijri"], "10 Rajab 1448 H")
        self.assertEqual(info["times"]["subuh"], "04:11")
        self.assertEqual(info["times"]["terbit"], "05:36")
        self.assertNotIn("dhuha", info["times"])
        text = format_prayer_times(info)
        self.assertIn("`10 Rajab 1448 H`", text)
        self.assertIn("Sumber: `Aladhan (metode Kemenag, koordinat OpenStreetMap)`", text)
        self.assertNotIn("Dhuha", text)

        geocode = [
            {
                "lat": "-6.3288", "lon": "106.4341", "class": "railway", "type": "station",
                "addresstype": "railway", "display_name": "Tigaraksa station, Indonesia",
            },
            {
                "lat": "-6.2597", "lon": "106.4761", "class": "boundary",
                "type": "administrative", "addresstype": "municipality",
                "display_name": "Tigaraksa, Kabupaten Tangerang, Banten, 15720, Indonesia",
            },
        ]
        chosen = _choose_geocode(geocode)
        self.assertIsNotNone(chosen)
        self.assertAlmostEqual(chosen["latitude"], -6.2597)
        self.assertEqual(chosen["display"], "Tigaraksa, Kabupaten Tangerang, Banten")
        self.assertIsNone(_choose_geocode([]))

    async def test_fetch_prefers_myquran_and_falls_back_to_coordinates(self) -> None:
        with (
            patch("bot.azan._myquran_search", AsyncMock(return_value=[{"id": "kab", "lokasi": "KAB. TANGERANG"}])) as search,
            patch("bot.azan._myquran_schedule", AsyncMock(return_value=MYQURAN_INFO)) as schedule,
            patch("bot.azan._aladhan_place", AsyncMock(return_value=TIGARAKSA_INFO)) as fallback,
        ):
            info = await fetch_prayer_times("kab tangerang")
        self.assertEqual(info, MYQURAN_INFO)
        search.assert_awaited_once_with("kab tangerang")
        schedule.assert_awaited_once_with("kab", "KAB. TANGERANG")
        fallback.assert_not_awaited()

        with (
            patch("bot.azan._myquran_search", AsyncMock(return_value=[])),
            patch("bot.azan._aladhan_place", AsyncMock(return_value=TIGARAKSA_INFO)) as fallback,
        ):
            info = await fetch_prayer_times("tigaraksa")
        self.assertEqual(info, TIGARAKSA_INFO)
        fallback.assert_awaited_once_with("tigaraksa")

        with (
            patch("bot.azan._myquran_search", AsyncMock(return_value=[{"id": "x", "lokasi": "KOTA TANGERANG"}])),
            patch("bot.azan._myquran_schedule", AsyncMock(side_effect=OSError("offline"))),
            patch("bot.azan._aladhan_place", AsyncMock(return_value=TIGARAKSA_INFO)) as fallback,
        ):
            info = await fetch_prayer_times("tangerang")
        self.assertEqual(info, TIGARAKSA_INFO)
        fallback.assert_awaited_once_with("tangerang")

        with (
            patch("bot.azan._myquran_search", AsyncMock(return_value=[])),
            patch("bot.azan._aladhan_place", AsyncMock(side_effect=AzanError("Tempat `x` tidak ditemukan."))),
        ):
            with self.assertRaises(AzanError):
                await fetch_prayer_times("x")

    async def test_handle_and_dispatch_azan_command(self) -> None:
        usage = FakeEvent(".azan")
        with patch("bot.azan.fetch_prayer_times", AsyncMock()) as fetch:
            await handle_azan(usage, "   ", self.ctx)
        fetch.assert_not_awaited()
        self.assertIn("`.azan <tempat>`", usage.edits[-1])

        with patch("bot.azan.fetch_prayer_times", AsyncMock(return_value=TIGARAKSA_INFO)) as fetch:
            command = FakeEvent(".azan tigaraksa")
            self.assertTrue(await dispatch_message(command, self.ctx))
        fetch.assert_awaited_once_with("tigaraksa")
        self.assertIn("**Jadwal Sholat — Tigaraksa, Kabupaten Tangerang, Banten**", command.edits[-1])
        self.assertIn("• Subuh: `04:11`", command.edits[-1])
        self.assertIn("• Isya: `19:22`", command.edits[-1])
        self.assertEqual(self.client.send_message.await_count, 0)

        with patch("bot.azan.fetch_prayer_times", AsyncMock(return_value=MYQURAN_INFO)):
            command = FakeEvent(".azan tangerang")
            self.assertTrue(await dispatch_message(command, self.ctx))
        self.assertIn("**Jadwal Sholat — Kota Tangerang, Banten**", command.edits[-1])
        self.assertIn("• Dzuhur: `11:50`", command.edits[-1])

        failure = FakeEvent(".azan tangerang")
        with patch("bot.azan.fetch_prayer_times", AsyncMock(side_effect=AzanError("Tempat `x` tidak ditemukan."))):
            await handle_azan(failure, "tangerang", self.ctx)
        self.assertEqual(failure.edits[-1], "Tempat `x` tidak ditemukan.")

        text = build_help_text(".")
        self.assertIn(".azan <tempat>", text)
        self.assertIn("Prayer Times", text)
        self.assertLess(len(text), 4096)


if __name__ == "__main__":
    unittest.main()
