"""Progress-aware wrappers for OSMINTCollector scanner and transcript services."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from pydantic import BaseModel

from app.backend_bridge import get_catalog_service
from app.diagnostics import log_exception
from src.core.scanner import YouTubeScanner
from src.core.transcript import TranscriptService

WATCHER_LABELS = {
    "macro": "MacroWatcher",
    "geopol": "GeoPolWatcher",
    "country": "CountryWatcher",
}


class ProgressInfo(BaseModel):
    phase: str = ""
    watcher: Optional[str] = None
    current: int = 0
    total: int = 0
    percent: Optional[int] = None
    current_item: str = ""
    detail: str = ""


def count_active_channels(watchers: List[str]) -> Dict[str, int]:
    """Counts channels that will be scanned per watcher without network calls."""
    cat = get_catalog_service()
    counts: Dict[str, int] = {}
    for w in watchers:
        ch_list = cat.list_channels(w)
        if w == "country":
            counts[w] = sum(1 for ch in ch_list if ch.get("active", True))
        else:
            counts[w] = len(ch_list)
    return counts


class ProgressYouTubeScanner(YouTubeScanner):
    """YouTubeScanner subclass reporting per-channel and per-video progress."""

    def __init__(
        self,
        *args: Any,
        on_channel_feed: Optional[Callable[[Any], None]] = None,
        on_video_metadata: Optional[Callable[[str], None]] = None,
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)
        self._on_channel_feed = on_channel_feed
        self._on_video_metadata = on_video_metadata

    def fetch_channel_feed(
        self,
        channel: Any,
        scan_start_dt: datetime,
        video_factory: Callable[[Dict[str, Any], Any], Any],
    ) -> Tuple[Optional[List[Any]], Optional[str], Optional[str]]:
        if self._on_channel_feed is not None:
            try:
                self._on_channel_feed(channel)
            except Exception as exc:
                log_exception("ProgressYouTubeScanner.on_channel_feed", exc)
        return super().fetch_channel_feed(channel, scan_start_dt, video_factory)

    def fetch_video_metadata(self, video_id: str) -> Optional[Dict[str, str]]:
        if self._on_video_metadata is not None:
            try:
                self._on_video_metadata(video_id)
            except Exception as exc:
                log_exception("ProgressYouTubeScanner.on_video_metadata", exc)
        return super().fetch_video_metadata(video_id)


class ProgressTranscriptService(TranscriptService):
    """TranscriptService subclass reporting per-video transcript fetch progress."""

    def __init__(
        self,
        *args: Any,
        on_fetch_transcript: Optional[Callable[[Any], None]] = None,
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)
        self._on_fetch_transcript = on_fetch_transcript

    def fetch_transcript(
        self,
        video: Any,
        note_factory: Optional[Callable[[str, Any, str], Any]] = None,
    ) -> Tuple[bool, Optional[str], Optional[Any], bool]:
        if self._on_fetch_transcript is not None:
            try:
                self._on_fetch_transcript(video)
            except Exception as exc:
                log_exception("ProgressTranscriptService.on_fetch_transcript", exc)
        return super().fetch_transcript(video, note_factory=note_factory)
