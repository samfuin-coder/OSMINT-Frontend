"""Bridge module connecting OSMINTFrontEnd to the external OSMINTCollector backend."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from dotenv import load_dotenv

FRONTEND_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(FRONTEND_ROOT / ".env", override=False)

DEFAULT_BACKEND_ROOT = FRONTEND_ROOT.parent / "OSMINTCollector"


def get_backend_root() -> Path:
    raw = os.getenv("OSMINT_BACKEND_ROOT")
    return Path(raw).resolve() if raw else DEFAULT_BACKEND_ROOT.resolve()


def ensure_backend_on_path() -> Path:
    root = get_backend_root()
    if not root.exists():
        raise RuntimeError(
            f"OSMINTCollector-Backend-Verzeichnis nicht gefunden: {root}"
        )
    root_str = str(root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    return root


ensure_backend_on_path()

from src.backend import (  # noqa: E402
    CatalogService,
    IngestionService,
    PipelineOrchestrator,
    StatusService,
)
from src.backend.briefing_service import BriefingService  # noqa: E402
from src.backend.evaluation_service import EvaluationService  # noqa: E402
from src.core.config import AppConfig, load_config  # noqa: E402
from src.core.scanner import YouTubeScanner, extract_video_ids  # noqa: E402

VALID_WATCHERS = ("macro", "geopol", "country")
COMMON_MODES = ("full", "fetch", "extract", "report", "rescan", "archive")
COUNTRY_EXTRA_MODES = ("cache-only", "channels-only", "backfill-dates", "regroup-issues")
ALL_MODES = COMMON_MODES + COUNTRY_EXTRA_MODES
VALID_PROVIDERS = ("gemini", "openrouter", "mock")

_UC_ID_RE = re.compile(r"^UC[a-zA-Z0-9_-]{22}$")


def get_app_config(llm_provider: Optional[str] = None) -> AppConfig:
    overrides: Optional[Dict[str, Any]] = None
    if llm_provider:
        prov = llm_provider.strip().lower()
        if prov not in VALID_PROVIDERS:
            raise ValueError(
                f"Ungueltiger LLM-Provider '{llm_provider}'. Erlaubt: {VALID_PROVIDERS}"
            )
        overrides = {"llm_provider": prov}
    return load_config(overrides=overrides)


def get_status_service(
    llm_provider: Optional[str] = None,
    scanner: Optional[YouTubeScanner] = None,
) -> StatusService:
    return StatusService(get_app_config(llm_provider), scanner=scanner)


def get_catalog_service() -> CatalogService:
    return CatalogService(get_app_config())


def get_ingestion_service(
    llm_provider: Optional[str] = None,
    scanner: Optional[YouTubeScanner] = None,
    transcript_svc: Optional[Any] = None,
) -> IngestionService:
    return IngestionService(
        get_app_config(llm_provider),
        scanner=scanner,
        transcript_svc=transcript_svc,
    )


def get_orchestrator(
    llm_provider: Optional[str] = None,
    scanner: Optional[YouTubeScanner] = None,
    transcript_svc: Optional[Any] = None,
) -> PipelineOrchestrator:
    return PipelineOrchestrator(
        get_app_config(llm_provider),
        scanner=scanner,
        transcript_svc=transcript_svc,
    )


def get_evaluation_service(
    llm_provider: Optional[str] = None,
    scanner: Optional[YouTubeScanner] = None,
    transcript_svc: Optional[Any] = None,
) -> EvaluationService:
    return EvaluationService(
        get_app_config(llm_provider),
        scanner=scanner,
        transcript_svc=transcript_svc,
    )


def get_briefing_service(llm_provider: Optional[str] = None) -> BriefingService:
    return BriefingService(get_app_config(llm_provider))


def parse_channel_input(raw_query: str) -> Dict[str, Optional[str]]:
    """Extracts a clean @handle or UC... channel_id from a URL, handle, or ID string."""
    text = (raw_query or "").strip()
    if not text:
        raise ValueError("Bitte einen YouTube-Kanal-Handle (@...), eine URL oder UC-ID eingeben.")

    if _UC_ID_RE.fullmatch(text):
        return {"channel_id": text, "handle": None}

    if "://" in text or "youtube.com" in text.lower():
        parsed = urlparse(text if "://" in text else f"https://{text}")
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] == "channel" and _UC_ID_RE.fullmatch(parts[1]):
            return {"channel_id": parts[1], "handle": None}
        for part in parts:
            if part.startswith("@"):
                return {"channel_id": None, "handle": part}
        if parts:
            handle = parts[0] if parts[0].startswith("@") else f"@{parts[0]}"
            return {"channel_id": None, "handle": handle}

    handle = text if text.startswith("@") else f"@{text}"
    return {"channel_id": None, "handle": handle}


def resolve_youtube_channel(raw_query: str) -> Dict[str, Any]:
    """Resolves a YouTube channel handle/URL via the mandatory proxy to a UC... channel_id and RSS URL."""
    parsed = parse_channel_input(raw_query)
    cfg = get_app_config()

    cid = parsed["channel_id"]
    handle = parsed["handle"]

    if not cid:
        if cfg.proxy_mandatory and not cfg.proxy_url:
            raise RuntimeError(
                "PROXY_MANDATORY: Keine PROXY_URL in OSMINTCollector/.env konfiguriert."
            )
        scanner = YouTubeScanner(
            proxy_url=cfg.proxy_url,
            proxy_mandatory=cfg.proxy_mandatory,
        )
        dummy = SimpleNamespace(
            id="",
            name=handle or raw_query,
            handle=handle,
            channel_id=None,
        )
        cid = scanner.resolve_channel_id(dummy)
        if not cid:
            raise LookupError(
                f"Kanal-ID konnte fuer '{raw_query}' ueber YouTube/Proxy nicht aufgeloest werden."
            )

    return {
        "channel_id": cid,
        "handle": handle or "",
        "rss_url": f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}",
    }


def list_available_reports() -> List[Dict[str, Any]]:
    cfg = get_app_config()
    status = get_status_service().get_status()
    files: List[Dict[str, Any]] = []
    for watcher_name, snap in status.watchers.items():
        for rf in snap.report_files:
            p = Path(rf["path"])
            updated_at = None
            if p.exists():
                updated_at = p.stat().st_mtime
            files.append(
                {
                    "watcher": watcher_name,
                    "name": rf["name"],
                    "path": rf["path"],
                    "exists": rf["exists"],
                    "size_bytes": rf["size_bytes"],
                    "updated_ts": updated_at,
                }
            )

    eval_report = cfg.resolve_path(cfg.reports_dir) / "eval_preview.html"
    files.append(
        {
            "watcher": "eval",
            "name": "eval_preview.html",
            "path": str(eval_report),
            "exists": eval_report.exists(),
            "size_bytes": eval_report.stat().st_size if eval_report.exists() else 0,
            "updated_ts": eval_report.stat().st_mtime if eval_report.exists() else None,
        }
    )
    return files
