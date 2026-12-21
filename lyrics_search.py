"""Open-source compliant, lightweight online lyrics search powered by LRCLIB (MIT public API)."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

LRCLIB_SEARCH_URL = "https://lrclib.net/api/search"
USER_AGENT = "Utatsumugi/1.0 (https://github.com/utatsumugi)"


@dataclass
class LyricHit:
    id: int
    track_name: str
    artist_name: str
    album_name: str
    duration: float
    instrumental: bool
    synced_lyrics: str
    plain_lyrics: str
    source: str = "LRCLIB"

    @property
    def has_synced(self) -> bool:
        return bool(self.synced_lyrics.strip())

    @property
    def duration_text(self) -> str:
        sec = max(0, int(round(self.duration)))
        m, s = divmod(sec, 60)
        return f"{m:02d}:{s:02d}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _fetch_json(url: str, timeout: float = 8.0) -> Any:
    req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read(2_500_000).decode("utf-8", "replace"))


def search_lyrics(
    query: str = "",
    *,
    track_name: str = "",
    artist_name: str = "",
    album_name: str = "",
    limit: int = 25,
    timeout: float = 8.0,
) -> list[LyricHit]:
    """Query LRCLIB open lyrics catalog. Prioritizes entries with synced LRC timestamps."""
    params: dict[str, str] = {}
    if query.strip():
        params["q"] = query.strip()
    if track_name.strip():
        params["track_name"] = track_name.strip()
    if artist_name.strip():
        params["artist_name"] = artist_name.strip()
    if album_name.strip():
        params["album_name"] = album_name.strip()
    if not params:
        raise ValueError("请输入歌名、歌手或关键词。")

    raw = _fetch_json(f"{LRCLIB_SEARCH_URL}?{urlencode(params)}", timeout=timeout)
    if not isinstance(raw, list):
        return []

    hits: list[LyricHit] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        synced = str(item.get("syncedLyrics") or "").strip()
        plain = str(item.get("plainLyrics") or "").strip()
        if not synced and not plain:
            continue
        hits.append(
            LyricHit(
                id=int(item.get("id") or 0),
                track_name=str(item.get("trackName") or "").strip(),
                artist_name=str(item.get("artistName") or "").strip(),
                album_name=str(item.get("albumName") or "").strip(),
                duration=float(item.get("duration") or 0.0),
                instrumental=bool(item.get("instrumental", False)),
                synced_lyrics=synced,
                plain_lyrics=plain,
            )
        )

    # Sort synced LRC matches first, preserving LRCLIB relevance order inside each bucket
    hits.sort(key=lambda h: (0 if h.has_synced else 1))
    return hits[: max(1, int(limit))]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Utatsumugi (歌紡ぎ) 开源合规在线歌词检索 CLI (LRCLIB)")
    p.add_argument("query", nargs="?", default="", help="搜索关键词")
    p.add_argument("--track", default="", help="精确歌名")
    p.add_argument("--artist", default="", help="歌手名")
    p.add_argument("--limit", type=int, default=15)
    args = p.parse_args(argv)
    try:
        hits = search_lyrics(args.query, track_name=args.track, artist_name=args.artist, limit=args.limit)
        print(json.dumps({"ok": True, "count": len(hits), "hits": [h.to_dict() for h in hits]}, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
