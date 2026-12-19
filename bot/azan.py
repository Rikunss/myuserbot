"""Prayer times lookup for Indonesian places using free public HTTP APIs."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger("userbot.azan")
MYQURAN_SEARCH_URL = "https://api.myquran.com/v3/sholat/kabkota/cari"
MYQURAN_SCHEDULE_URL = "https://api.myquran.com/v3/sholat/jadwal/{location_id}/today"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
ALADHAN_URL = "https://api.aladhan.com/v1/timings/{date}"
USER_AGENT = "TelegramMirrorUserbot/1.0 (prayer times command)"
REQUEST_TIMEOUT = 15.0
MAX_RESPONSE_BYTES = 256 * 1024
WIB = timezone(timedelta(hours=7))
MAX_PLACE_CHARS = 80
PRAYER_ORDER = (
    ("imsak", "Imsak"),
    ("subuh", "Subuh"),
    ("terbit", "Terbit"),
    ("dhuha", "Dhuha"),
    ("dzuhur", "Dzuhur"),
    ("ashar", "Ashar"),
    ("maghrib", "Maghrib"),
    ("isya", "Isya"),
)
ALADHAN_KEYS = (
    ("Imsak", "imsak"),
    ("Fajr", "subuh"),
    ("Sunrise", "terbit"),
    ("Dhuhr", "dzuhur"),
    ("Asr", "ashar"),
    ("Maghrib", "maghrib"),
    ("Isha", "isya"),
)
HIJRI_MONTHS = (
    "Muharram", "Safar", "Rabiul Awal", "Rabiul Akhir", "Jumadil Awal", "Jumadil Akhir",
    "Rajab", "Syaban", "Ramadhan", "Syawal", "Zulkaidah", "Zulhijjah",
)
WEEKDAYS = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")
PREFERRED_ADDRESS_TYPES = {
    "municipality", "city", "town", "village", "county", "state", "administrative",
    "suburb", "city_district", "district", "region", "hamlet", "quarter", "neighbourhood",
}
TIME_PATTERN = re.compile(r"^(\d{1,2}):(\d{2})")


class AzanError(ValueError):
    """Raised for user-facing prayer time lookup errors."""


def _now_wib() -> datetime:
    return datetime.now(WIB)


def _date_label(when: datetime) -> str:
    return f"{WEEKDAYS[when.weekday()]}, {when.strftime('%d/%m/%Y')}"


def _fetch_json_sync(url: str) -> Any:
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise AzanError("Respons jadwal sholat terlalu besar.")
    return json.loads(raw.decode("utf-8"))


def _pretty_name(value: Any) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        return ""
    words = []
    for word in text.split():
        upper = word.upper().strip(".")
        if upper in {"DKI", "DIY", "NTB", "NTT"}:
            words.append(upper)
        else:
            words.append(word[:1].upper() + word[1:].lower())
    return " ".join(words)


def _clean_time(value: Any) -> str | None:
    match = TIME_PATTERN.match(str(value or "").strip())
    if match is None:
        return None
    hours, minutes = int(match.group(1)), int(match.group(2))
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        return None
    return f"{hours:02d}:{minutes:02d}"


def _bare_place(name: str) -> str:
    cleaned = " ".join(str(name or "").lower().replace(".", " ").split())
    for prefix in ("kabupaten ", "kab ", "kota ", "kodya "):
        if cleaned.startswith(prefix):
            return cleaned[len(prefix):].strip()
    return cleaned


def choose_location(results: list[dict[str, Any]], keyword: str) -> dict[str, Any] | None:
    """Pick the best myQuran city match for a keyword."""
    items = [
        item for item in results
        if isinstance(item, dict) and item.get("id") and item.get("lokasi")
    ]
    if not items:
        return None
    key = " ".join(keyword.lower().replace(".", " ").split())
    for item in items:
        if str(item["lokasi"]).strip().lower().replace(".", " ") == key:
            return item
    key_bare = _bare_place(key)
    matches = [item for item in items if _bare_place(str(item["lokasi"])) == key_bare]
    if not matches:
        matches = [item for item in items if key_bare in _bare_place(str(item["lokasi"]))]
    if not matches:
        matches = items
    tokens = key.split()
    wants_kab = "kab" in tokens or "kabupaten" in tokens
    wants_kota = "kota" in tokens or "kodya" in tokens
    if wants_kab and not wants_kota:
        for item in matches:
            if "kab" in str(item["lokasi"]).lower():
                return item
    else:
        for item in matches:
            if "kota" in str(item["lokasi"]).lower():
                return item
    return matches[0]


def _parse_myquran_payload(
    payload: Any, *, fallback_name: str, today: datetime | None = None,
) -> dict[str, Any]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise AzanError("Jadwal sholat tidak ditemukan.")
    schedule = data.get("jadwal")
    entry = None
    current = today or _now_wib()
    if isinstance(schedule, dict) and schedule:
        candidate = schedule.get(current.strftime("%Y-%m-%d"))
        if isinstance(candidate, dict):
            entry = candidate
        else:
            entry = next((value for value in schedule.values() if isinstance(value, dict)), None)
    if not isinstance(entry, dict):
        raise AzanError("Jadwal sholat hari ini tidak ditemukan.")
    times: dict[str, str] = {}
    for key, _label in PRAYER_ORDER:
        cleaned = _clean_time(entry.get(key))
        if cleaned is not None:
            times[key] = cleaned
    if not times:
        raise AzanError("Jadwal sholat hari ini tidak lengkap.")
    kabko = _pretty_name(data.get("kabko")) or _pretty_name(fallback_name) or "Indonesia"
    prov = _pretty_name(data.get("prov"))
    place = f"{kabko}, {prov}" if prov else kabko
    date_label = str(entry.get("tanggal") or "").strip() or _date_label(current)
    return {
        "place": place,
        "date_label": date_label,
        "hijri": None,
        "times": times,
        "source": "Kemenag RI (myQuran)",
    }


def _search_myquran_sync(keyword: str) -> list[dict[str, Any]]:
    url = f"{MYQURAN_SEARCH_URL}/{urllib.parse.quote(keyword, safe='')}"
    try:
        payload = _fetch_json_sync(url)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return []
        raise
    if not isinstance(payload, dict) or not payload.get("status"):
        return []
    return [item for item in payload.get("data") or [] if isinstance(item, dict)]


async def _myquran_search(keyword: str) -> list[dict[str, Any]]:
    return await asyncio.wait_for(
        asyncio.to_thread(_search_myquran_sync, keyword), timeout=REQUEST_TIMEOUT + 5,
    )


def _myquran_schedule_sync(location_id: str) -> Any:
    url = MYQURAN_SCHEDULE_URL.format(
        location_id=urllib.parse.quote(str(location_id), safe=""),
    ) + "?tz=Asia%2FJakarta"
    return _fetch_json_sync(url)


async def _myquran_schedule(location_id: str, fallback_name: str) -> dict[str, Any]:
    payload = await asyncio.wait_for(
        asyncio.to_thread(_myquran_schedule_sync, location_id), timeout=REQUEST_TIMEOUT + 5,
    )
    return _parse_myquran_payload(payload, fallback_name=fallback_name)


def _short_display(value: Any) -> str:
    parts = [part.strip() for part in str(value or "").split(",") if part.strip()]
    kept = [part for part in parts if part.lower() != "indonesia" and not part.isdigit()]
    return ", ".join(kept[:4])


def _choose_geocode(results: Any) -> dict[str, Any] | None:
    candidates: list[tuple[int, int, float, float, str]] = []
    values = results if isinstance(results, list) else []
    for index, item in enumerate(values):
        if not isinstance(item, dict):
            continue
        try:
            latitude = float(item["lat"])
            longitude = float(item["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        address_type = str(item.get("addresstype") or item.get("type") or "").lower()
        category = str(item.get("class") or "").lower()
        preferred = address_type in PREFERRED_ADDRESS_TYPES or category in {"boundary", "place"}
        candidates.append((
            0 if preferred else 1, index, latitude, longitude, str(item.get("display_name") or ""),
        ))
    if not candidates:
        return None
    candidates.sort(key=lambda entry: (entry[0], entry[1]))
    _rank, _index, latitude, longitude, display_name = candidates[0]
    return {"latitude": latitude, "longitude": longitude, "display": _short_display(display_name)}


def _geocode_sync(keyword: str) -> dict[str, Any] | None:
    query = urllib.parse.urlencode({
        "q": keyword, "format": "jsonv2", "limit": 5,
        "countrycodes": "id", "accept-language": "id",
    })
    payload = _fetch_json_sync(f"{NOMINATIM_URL}?{query}")
    return _choose_geocode(payload)


def _hijri_label(hijri: Any) -> str | None:
    if not isinstance(hijri, dict):
        return None
    month_info = hijri.get("month") if isinstance(hijri.get("month"), dict) else {}
    month = ""
    try:
        number = int(month_info.get("number"))
    except (TypeError, ValueError):
        number = 0
    if 1 <= number <= len(HIJRI_MONTHS):
        month = HIJRI_MONTHS[number - 1]
    else:
        month = str(month_info.get("en") or "").strip()
    day = str(hijri.get("day") or "").strip()
    year = str(hijri.get("year") or "").strip()
    if day and month and year:
        return f"{day} {month} {year} H"
    return None


def _parse_aladhan_payload(
    payload: Any, place: str, *, today: datetime | None = None,
) -> dict[str, Any]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise AzanError("Jadwal sholat tidak dapat diambil sekarang. Coba lagi nanti.")
    raw_timings = data.get("timings")
    if not isinstance(raw_timings, dict):
        raise AzanError("Jadwal sholat tidak dapat diambil sekarang. Coba lagi nanti.")
    times: dict[str, str] = {}
    for source_key, key in ALADHAN_KEYS:
        cleaned = _clean_time(raw_timings.get(source_key))
        if cleaned is not None:
            times[key] = cleaned
    if not times:
        raise AzanError("Jadwal sholat tidak dapat diambil sekarang. Coba lagi nanti.")
    date_data = data.get("date") if isinstance(data.get("date"), dict) else {}
    current = today or _now_wib()
    return {
        "place": place,
        "date_label": _date_label(current),
        "hijri": _hijri_label(date_data.get("hijri")),
        "times": times,
        "source": "Aladhan (metode Kemenag, koordinat OpenStreetMap)",
    }


def _aladhan_place_sync(keyword: str) -> dict[str, Any]:
    location = _geocode_sync(keyword)
    if location is None:
        raise AzanError(
            f"Tempat `{keyword}` tidak ditemukan. Coba nama kota atau kecamatan lain, "
            "misalnya `tangerang` atau `tigaraksa`."
        )
    current = _now_wib()
    query = urllib.parse.urlencode({
        "latitude": f"{location['latitude']:.6f}",
        "longitude": f"{location['longitude']:.6f}",
        "method": 20,
    })
    url = ALADHAN_URL.format(date=current.strftime("%d-%m-%Y")) + "?" + query
    payload = _fetch_json_sync(url)
    place = location.get("display") or _pretty_name(keyword) or "Indonesia"
    return _parse_aladhan_payload(payload, place, today=current)


async def _aladhan_place(keyword: str) -> dict[str, Any]:
    return await asyncio.wait_for(
        asyncio.to_thread(_aladhan_place_sync, keyword), timeout=REQUEST_TIMEOUT * 2 + 5,
    )


async def fetch_prayer_times(place: str) -> dict[str, Any]:
    """Look up today's prayer schedule for a place name in Indonesia."""
    keyword = " ".join(str(place or "").split()).strip()
    if not keyword:
        raise AzanError("Nama tempat tidak boleh kosong.")
    if len(keyword) > MAX_PLACE_CHARS:
        raise AzanError(f"Nama tempat terlalu panjang (maksimal {MAX_PLACE_CHARS} karakter).")
    results: list[dict[str, Any]] = []
    try:
        results = await _myquran_search(keyword)
    except Exception as exc:
        logger.warning("myQuran city search failed for %s (%s).", keyword, type(exc).__name__)
    location = choose_location(results, keyword)
    if location is not None:
        try:
            return await _myquran_schedule(str(location["id"]), str(location.get("lokasi") or keyword))
        except Exception as exc:
            logger.warning(
                "myQuran schedule failed for %s (%s); using the coordinate fallback.",
                keyword, type(exc).__name__,
            )
    try:
        return await _aladhan_place(keyword)
    except AzanError:
        raise
    except Exception as exc:
        logger.warning("Prayer times lookup failed for %s (%s).", keyword, type(exc).__name__)
        raise AzanError("Jadwal sholat tidak dapat diambil sekarang. Coba lagi nanti.") from exc


def format_prayer_times(info: dict[str, Any]) -> str:
    """Format one prayer schedule as a Telegram HTML/Markdown message."""
    lines = [f"**Jadwal Sholat — {info.get('place') or 'Indonesia'}**"]
    date_label = str(info.get("date_label") or "").strip()
    hijri = str(info.get("hijri") or "").strip()
    date_bits = []
    if date_label:
        date_bits.append(f"`{date_label}`")
    if hijri:
        date_bits.append(f"`{hijri}`")
    if date_bits:
        lines.append("• Tanggal: " + " · ".join(date_bits))
    times = info.get("times") if isinstance(info.get("times"), dict) else {}
    for key, label in PRAYER_ORDER:
        value = times.get(key)
        if value:
            lines.append(f"• {label}: `{value}`")
    source = str(info.get("source") or "").strip()
    if source:
        lines.append(f"Sumber: `{source}`")
    return "\n".join(lines)


async def handle_azan(event: Any, args: str, ctx: Any) -> None:
    """Handle the .azan <tempat> command."""
    from .activity_log import log_activity
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    place = " ".join(args.split()).strip()
    if not place:
        await safe_edit(
            event,
            f"Gunakan `{prefix}azan <tempat>`, contoh `{prefix}azan tangerang` "
            f"atau `{prefix}azan tigaraksa`.",
        )
        return
    await safe_edit(event, f"Mencari jadwal sholat untuk `{place[:MAX_PLACE_CHARS]}`...")
    try:
        info = await fetch_prayer_times(place)
    except AzanError as exc:
        await safe_edit(event, str(exc))
        return
    except Exception as exc:
        logger.warning("Prayer times command failed for %s (%s).", place, type(exc).__name__)
        await safe_edit(event, "Jadwal sholat tidak dapat diambil sekarang. Coba lagi nanti.")
        return
    await safe_edit(event, format_prayer_times(info))
    await log_activity(
        ctx,
        action="Jadwal sholat dilihat",
        detail=f"Tempat: `{info.get('place') or place}` · Sumber: `{info.get('source') or '-'}`",
    )
