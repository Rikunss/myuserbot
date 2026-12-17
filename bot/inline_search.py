"""Inline search for files in DOWNLOAD_DIR and YouTube videos."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .storage import format_bytes, format_duration, list_downloads
from .ytdl import search_youtube

if TYPE_CHECKING:
    from .handlers import AppContext

FILE_RESULT_LIMIT = 8
YOUTUBE_RESULT_LIMIT = 5


def _display(value: str, limit: int = 80) -> str:
    clean = " ".join(value.replace("`", "'").split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


async def handle_file_query(event: Any, ctx: AppContext, keyword: str) -> None:
    """Answer an inline `file <keyword>` query with files in DOWNLOAD_DIR."""
    if event.sender_id != (ctx.self_id or ctx.owner_id):
        await event.answer([], cache_time=0, private=True)
        return
    from .preview import inline_preview_media

    entries, _info = list_downloads(ctx.config.download_dir, query=keyword)
    photo_builder = getattr(event.builder, "photo", None)
    results = []
    for name, size, is_dir in entries[:FILE_RESULT_LIMIT]:
        label = f"{name}/" if is_dir else name
        text = f"`{_display(label, 120)}` — `{format_bytes(size)}`"
        photo = None
        if not is_dir:
            try:
                photo = await inline_preview_media(ctx, ctx.config.download_dir / name)
            except Exception:
                photo = None
        if photo is not None and callable(photo_builder):
            try:
                results.append(await photo_builder(str(photo), text=text, link_preview=False))
                continue
            except Exception:
                pass
        results.append(event.builder.article(
            _display(label, 80),
            description=format_bytes(size),
            text=text,
            link_preview=False,
        ))
    await event.answer(results, cache_time=0, private=True)


async def handle_yt_query(event: Any, ctx: AppContext, keyword: str) -> None:
    """Answer an inline `yt <keyword>` query with YouTube search results."""
    if event.sender_id != (ctx.self_id or ctx.owner_id):
        await event.answer([], cache_time=0, private=True)
        return
    try:
        found = await search_youtube(keyword, limit=YOUTUBE_RESULT_LIMIT)
    except Exception:  # pragma: no cover - a failed search becomes an empty answer
        found = []
    results = []
    for item in found:
        title = _display(str(item.get("title") or "Untitled"), 120)
        duration = item.get("duration")
        description = format_duration(duration) if isinstance(duration, (int, float)) else "YouTube"
        results.append(event.builder.article(
            _display(title, 90),
            description=description,
            text=f"{title}\n{item.get('url', '')}",
            link_preview=True,
        ))
    await event.answer(results, cache_time=0, private=True)
