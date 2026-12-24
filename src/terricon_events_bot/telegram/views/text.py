from __future__ import annotations

import html

from terricon_events_bot.domain.links import normalize_http_url

_DESCRIPTION_CHUNK_LIMIT = 2800


def safe_http_url(value: str | None, *, keep_fragment: bool = False) -> str | None:
    return normalize_http_url(value, keep_fragment=keep_fragment) if value is not None else None


def split_html_chunks(value: str, limit: int = _DESCRIPTION_CHUNK_LIMIT) -> tuple[str, ...]:
    if limit <= 0:
        raise ValueError("Description chunk limit must be positive")
    normalized = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return ("",)
    chunks: list[str] = []
    remaining = normalized
    while remaining:
        low = 1
        high = min(len(remaining), limit)
        best = 0
        while low <= high:
            middle = (low + high) // 2
            if len(html.escape(remaining[:middle], quote=False)) <= limit:
                best = middle
                low = middle + 1
            else:
                high = middle - 1
        if best == 0:
            raise ValueError("Description chunk limit is too small for escaped text")
        split_at = best
        if split_at < len(remaining):
            natural = max(remaining.rfind("\n", 0, split_at), remaining.rfind(" ", 0, split_at))
            if natural >= split_at // 2:
                split_at = natural
        raw_chunk = remaining[:split_at].strip()
        if not raw_chunk:
            raw_chunk = remaining[:best]
            split_at = best
        chunks.append(html.escape(raw_chunk, quote=False))
        remaining = remaining[split_at:].lstrip()
    return tuple(chunks)
