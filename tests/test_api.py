from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from app import main as app_main
from app import progress as prog_mod
from app import run_manager as rm_mod
from app.backend_bridge import parse_channel_input
from app.progress import ProgressTranscriptService, ProgressYouTubeScanner
from app.run_manager import BriefingManager, CheckManager, EvalManager, IngestManager, RunManager
from src.backend.briefing_service import BriefingService
from src.backend.evaluation_service import (
    EvaluationBatchResult,
    VideoEvaluationRecord,
    WatcherEvalResult,
)
from src.backend.catalog_service import CatalogService
from src.backend.status_service import (
    CandidateVideoPreview,
    SystemCheckResult,
    SystemStatus,
    WatcherCheckResult,
    WatcherStatusSnapshot,
)
from src.core.config import AppConfig


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Configures an isolated temporary config/data/reports tree so real backend files are untouched."""
    cfg_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    reports_dir = tmp_path / "reports"
    archive_dir = reports_dir / "archive"
    transcripts_dir = data_dir / "transcripts"

    for w in ("macro", "geopol", "country"):
        (cfg_dir / w).mkdir(parents=True, exist_ok=True)
        (data_dir / w).mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    transcripts_dir.mkdir(parents=True, exist_ok=True)

    (reports_dir / "macro_market_calls.html").write_text("<h1>Macro</h1>", encoding="utf-8")
    (reports_dir / "country_watch_substack.md").write_text("# Country\nTest", encoding="utf-8")

    cfg = AppConfig(
        llm_provider="mock",
        proxy_mandatory=True,
        proxy_url="http://user:pass@proxy.local:8080",
        data_dir=str(data_dir),
        config_dir=str(cfg_dir),
        transcripts_dir=str(transcripts_dir),
        reports_dir=str(reports_dir),
        archive_dir=str(archive_dir),
    )

    monkeypatch.setenv("OSMINT_FRONTEND_LOG_DIR", str(tmp_path / "logs"))
    from app import diagnostics as diag_mod

    diag_mod.ensure_file_logging()

    rm = RunManager()
    monkeypatch.setattr(app_main, "get_app_config", lambda llm_provider=None: cfg)
    monkeypatch.setattr(app_main, "get_catalog_service", lambda: CatalogService(cfg))
    monkeypatch.setattr(app_main, "get_briefing_service", lambda llm_provider=None: BriefingService(cfg))
    monkeypatch.setattr(rm_mod, "get_app_config", lambda llm_provider=None: cfg)
    monkeypatch.setattr(rm_mod, "get_briefing_service", lambda llm_provider=None: BriefingService(cfg))
    monkeypatch.setattr(prog_mod, "get_catalog_service", lambda: CatalogService(cfg))
    monkeypatch.setattr(app_main, "run_manager", rm)
    monkeypatch.setattr(app_main, "check_manager", CheckManager())
    monkeypatch.setattr(app_main, "ingest_manager", IngestManager(rm))
    monkeypatch.setattr(app_main, "eval_manager", EvalManager())
    monkeypatch.setattr(app_main, "briefing_manager", BriefingManager())

    return cfg, reports_dir


def test_parse_channel_input_variants():
    assert parse_channel_input("@LukeGromenFFTT") == {"channel_id": None, "handle": "@LukeGromenFFTT"}
    assert parse_channel_input("https://www.youtube.com/@MacroVoices") == {
        "channel_id": None,
        "handle": "@MacroVoices",
    }
    assert parse_channel_input("UC3dgTGurzmoefBchduxs4Gg") == {
        "channel_id": "UC3dgTGurzmoefBchduxs4Gg",
        "handle": None,
    }
    assert parse_channel_input("https://www.youtube.com/channel/UC3dgTGurzmoefBchduxs4Gg") == {
        "channel_id": "UC3dgTGurzmoefBchduxs4Gg",
        "handle": None,
    }


def test_index_and_health(isolated_env):
    client = TestClient(app_main.app)
    r_idx = client.get("/")
    assert r_idx.status_code == 200
    assert "OSMINTFrontEnd" in r_idx.text

    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.json()["ok"] is True


def test_status_and_check_new_videos(isolated_env, monkeypatch: pytest.MonkeyPatch):
    class FakeStatusService:
        def get_status(self) -> SystemStatus:
            return SystemStatus(
                llm_provider="gemini",
                llm_model="gemini-3.8-flash",
                proxy_mandatory=True,
                proxy_configured=True,
                unified_transcripts_count=12,
                watchers={
                    "macro": WatcherStatusSnapshot(watcher="macro", channels_count=2, analysts_count=3),
                    "geopol": WatcherStatusSnapshot(watcher="geopol", channels_count=1, analysts_count=1),
                    "country": WatcherStatusSnapshot(watcher="country", channels_count=4, analysts_count=0),
                },
            )

        def check_new_videos(self, watchers=None) -> SystemCheckResult:
            return SystemCheckResult(
                checked_at="2026-11-15T06:00:00+00:00",
                watchers_checked=watchers or ["macro", "geopol", "country"],
                total_open_in_queue=1,
                total_new_relevant_online=1,
                total_pending_overall=2,
                unique_new_video_ids=["abc12345678"],
                watchers={
                    "macro": WatcherCheckResult(
                        watcher="macro",
                        channels_checked=2,
                        channels_ok=2,
                        open_in_queue_total=1,
                        open_for_transcript=1,
                        new_videos_raw_count=3,
                        new_relevant_videos_count=1,
                        total_pending_count=2,
                        new_relevant_videos=[
                            CandidateVideoPreview(
                                video_id="abc12345678",
                                title="Macro Outlook",
                                channel_id="UC123",
                                channel_name="Macro Channel",
                                published_at="2026-11-15T05:00:00+00:00",
                                url="https://www.youtube.com/watch?v=abc12345678",
                                matched_analysts=["jane_doe"],
                                source="channel_feed",
                            )
                        ],
                    )
                },
            )

    monkeypatch.setattr(app_main, "get_status_service", lambda llm_provider=None, scanner=None: FakeStatusService())
    monkeypatch.setattr(rm_mod, "get_status_service", lambda llm_provider=None, scanner=None: FakeStatusService())
    client = TestClient(app_main.app)

    r_status = client.get("/api/status")
    assert r_status.status_code == 200
    assert r_status.json()["unified_transcripts_count"] == 12
    assert r_status.json()["run_busy"] is False

    r_check = client.post("/api/check-new-videos", json={"watchers": ["macro"]})
    assert r_check.status_code == 200
    snap = r_check.json()
    assert snap["status"] == "running"

    final = None
    for _ in range(40):
        cur = client.get("/api/check-new-videos/current").json()
        if cur["job"] and cur["job"]["status"] != "running":
            final = cur["job"]
            break
        time.sleep(0.05)

    assert final is not None
    assert final["status"] == "completed"
    assert final["progress"]["percent"] == 100
    assert final["result"]["total_new_relevant_online"] == 1
    assert final["result"]["unique_new_video_ids"] == ["abc12345678"]


def test_catalog_crud_per_watcher(isolated_env):
    client = TestClient(app_main.app)

    # 1. Add analyst & channel in macro
    r_an = client.post(
        "/api/catalog/macro/analysts",
        json={
            "id": "jane_doe",
            "name": "Jane Doe",
            "company": "Macro Research",
            "aliases": ["Jane Doe", "Doe"],
            "host_channels": [],
            "is_host_channel": False,
        },
    )
    assert r_an.status_code == 200
    assert r_an.json()["id"] == "jane_doe"

    r_ch = client.post(
        "/api/catalog/macro/channels",
        json={
            "id": "macro_pod",
            "name": "Macro Pod",
            "handle": "@MacroPod",
            "channel_id": "UC1234567890123456789012",
            "rss_url": "https://www.youtube.com/feeds/videos.xml?channel_id=UC1234567890123456789012",
            "host_analyst_id": None,
        },
    )
    assert r_ch.status_code == 200

    # 2. Country rejects analysts
    r_country_an = client.post(
        "/api/catalog/country/analysts",
        json={"id": "x", "name": "X", "company": "Y"},
    )
    assert r_country_an.status_code == 400

    # 3. Country channel uses UC id directly
    r_country_ch = client.post(
        "/api/catalog/country/channels",
        json={
            "id": "UC1234567890123456789012",
            "name": "DW News",
            "handle": "@dwnews",
            "active": True,
            "notes": "Test",
        },
    )
    assert r_country_ch.status_code == 200

    # 4. Overview detects shared channel across macro & country
    r_ov = client.get("/api/catalog/overview")
    assert r_ov.status_code == 200
    ov = r_ov.json()
    assert len(ov["channels_by_watcher"]["macro"]) == 1
    assert len(ov["channels_by_watcher"]["country"]) == 1
    assert len(ov["shared_channel_differences"]) == 1

    # 5. Delete works
    r_del = client.delete("/api/catalog/macro/channels/macro_pod")
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True


def test_ingest_endpoint(isolated_env, monkeypatch: pytest.MonkeyPatch):
    class FakeResult:
        def model_dump(self) -> Dict[str, Any]:
            return {
                "submitted_ids": ["dQw4w9WgXcQ"],
                "targets": ["macro", "country"],
                "items": [
                    {
                        "video_id": "dQw4w9WgXcQ",
                        "title": "Demo Video",
                        "channel_name": "Demo Channel",
                        "transcript_cached": False,
                        "transcript_loaded": True,
                        "enqueued_in": ["macro", "country"],
                        "already_present_in": [],
                        "error": None,
                    }
                ],
                "extraction_results": None,
                "errors": [],
            }

    class FakeIngestionService:
        def submit(self, **kwargs):
            assert kwargs["targets"] == ["macro", "country"]
            return FakeResult()

    monkeypatch.setattr(
        rm_mod,
        "get_ingestion_service",
        lambda llm_provider=None, scanner=None, transcript_svc=None: FakeIngestionService(),
    )
    client = TestClient(app_main.app)

    r = client.post(
        "/api/ingest",
        json={
            "raw_input": "https://youtu.be/dQw4w9WgXcQ",
            "targets": ["macro", "country"],
            "extract_now": False,
            "force": False,
            "dry_run": False,
        },
    )
    assert r.status_code == 200
    assert r.json()["status"] == "running"

    final = None
    for _ in range(40):
        cur = client.get("/api/ingest/current").json()
        if cur["job"] and cur["job"]["status"] != "running":
            final = cur["job"]
            break
        time.sleep(0.05)

    assert final is not None
    assert final["status"] == "completed"
    assert final["progress"]["percent"] == 100
    assert final["result"]["items"][0]["enqueued_in"] == ["macro", "country"]


def test_progress_wrappers_invoke_callbacks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    seen_channels: List[str] = []
    seen_videos: List[str] = []
    seen_transcripts: List[str] = []

    scanner = ProgressYouTubeScanner(
        proxy_url="http://127.0.0.1:8080",
        proxy_mandatory=True,
        on_channel_feed=lambda ch: seen_channels.append(ch.name),
        on_video_metadata=lambda vid: seen_videos.append(vid),
    )
    monkeypatch.setattr(
        "src.core.scanner.YouTubeScanner.fetch_channel_feed",
        lambda self, ch, dt, video_factory=None: ([], None, None),
    )
    monkeypatch.setattr(
        "src.core.scanner.YouTubeScanner.fetch_video_metadata",
        lambda self, vid: {"title": "T"},
    )

    from datetime import datetime, timezone
    from types import SimpleNamespace

    scanner.fetch_channel_feed(SimpleNamespace(name="Ch1"), datetime.now(timezone.utc), lambda e, c: e)
    scanner.fetch_video_metadata("abc12345678")

    tsvc = ProgressTranscriptService(
        cache_dir=tmp_path,
        proxy_url="http://127.0.0.1:8080",
        proxy_mandatory=True,
        on_fetch_transcript=lambda v: seen_transcripts.append(v.video_id),
    )
    monkeypatch.setattr(
        "src.core.transcript.TranscriptService.fetch_transcript",
        lambda self, v, note_factory=None: (True, "txt", None, True),
    )
    tsvc.fetch_transcript(SimpleNamespace(video_id="abc12345678", title="T"))

    assert seen_channels == ["Ch1"]
    assert seen_videos == ["abc12345678"]
    assert seen_transcripts == ["abc12345678"]


def test_runs_lifecycle_and_validation(isolated_env, monkeypatch: pytest.MonkeyPatch):
    from app import run_manager as rm_mod

    class FakePipelineResult:
        success = True

        def model_dump(self) -> Dict[str, Any]:
            return {
                "started_at": "2026-11-15T06:00:00+00:00",
                "finished_at": "2026-11-15T06:00:01+00:00",
                "execution_order": ["macro"],
                "mode": "report",
                "dry_run": False,
                "success": True,
                "results": {
                    "macro": {
                        "watcher": "macro",
                        "mode": "report",
                        "success": True,
                        "metrics": {"channels_checked": 0, "channels_ok": 0, "total_tokens_used": 0},
                        "report_files": ["macro_market_calls.html"],
                        "errors": [],
                        "warnings": [],
                    }
                },
            }

    class FakeOrchestrator:
        def run_sequence(self, **kwargs):
            time.sleep(0.05)
            return FakePipelineResult()

    monkeypatch.setattr(rm_mod, "get_orchestrator", lambda llm_provider=None: FakeOrchestrator())
    client = TestClient(app_main.app)

    # Country-only mode rejected when multiple watchers selected
    r_bad = client.post(
        "/api/runs",
        json={"watchers": ["macro", "country"], "mode": "cache-only"},
    )
    assert r_bad.status_code == 400

    # Valid run starts and completes
    r_start = client.post(
        "/api/runs",
        json={"watchers": ["macro"], "mode": "report", "llm_provider": "mock"},
    )
    assert r_start.status_code == 200
    assert r_start.json()["status"] == "running"

    # Wait briefly for background thread
    final = None
    for _ in range(30):
        cur = client.get("/api/runs/current").json()
        if cur["run"] and cur["run"]["status"] != "running":
            final = cur["run"]
            break
        time.sleep(0.05)

    assert final is not None
    assert final["status"] == "completed"
    assert final["result"]["success"] is True


def test_reports_serving_and_traversal_guard(isolated_env):
    client = TestClient(app_main.app)

    r_html = client.get("/api/reports/macro_market_calls.html")
    assert r_html.status_code == 200
    assert "<h1>Macro</h1>" in r_html.text
    assert "no-store" in (r_html.headers.get("cache-control") or "")

    r_md = client.get("/api/reports/country_watch_substack.md")
    assert r_md.status_code == 200
    assert "Country" in r_md.text
    assert "no-store" in (r_md.headers.get("cache-control") or "")

    r_bad = client.get("/api/reports/..%5Cconfig.json")
    assert r_bad.status_code == 400


class _StubEvalService:
    """In-memory sandbox EvaluationService double for API & manager tests."""

    def __init__(self, reports_dir: Path) -> None:
        self._reports_dir = reports_dir
        self._store: dict[str, VideoEvaluationRecord] = {}
        self.last_transcript_cache_dir: str | None = None

    def evaluate(
        self,
        raw_input: str,
        watchers: list[str] | None = None,
        force_refresh: bool = False,
    ) -> EvaluationBatchResult:
        vid = "dQw4w9WgXcQ"
        chosen = watchers or ["macro", "geopol", "country"]
        w_results = {
            w: WatcherEvalResult(
                watcher=w,
                fit_label="STRONG_FIT" if w == "macro" else "NO_FIT",
                extracted_count=1 if w == "macro" else 0,
                rejected_count=0,
                tokens_used=123 if w == "macro" else 45,
                channel_already_monitored=False,
                records=[{"analyst_name": "Test Speaker", "stance": "bullish", "thesis": "Demo"}]
                if w == "macro"
                else [],
                stance_summary="Test stance summary" if w == "macro" else "",
            )
            for w in chosen
        }
        rec = VideoEvaluationRecord(
            eval_id="ev_test_1",
            evaluated_at="2026-11-15T09:00:00Z",
            video_id=vid,
            url=f"https://www.youtube.com/watch?v={vid}",
            title="Sandbox Demo Video",
            channel_name="Macro Demo Channel",
            channel_id="UC1234567890123456789012",
            channel_handle="@macrodemo",
            published_at="2026-11-15",
            transcript_path="data/eval/transcripts/dQw4w9WgXcQ.json",
            transcript_chars=4200,
            detected_speakers=["Test Speaker"],
            recommended_watchers=["macro"],
            watchers=w_results,
        )
        self._store[vid] = rec
        (self._reports_dir / "eval_preview.html").write_text("<h1>Eval Preview</h1>", encoding="utf-8")
        return EvaluationBatchResult(
            submitted_ids=[vid],
            targets=chosen,
            items=[rec],
            report_path=str(self._reports_dir / "eval_preview.html"),
            errors=[],
        )

    def list_evaluations(self) -> list[VideoEvaluationRecord]:
        return list(self._store.values())

    def get_evaluation(self, video_id: str) -> VideoEvaluationRecord | None:
        return self._store.get(video_id)

    def promote_to_production(
        self, video_id: str, watchers: list[str] | None = None
    ) -> dict[str, object]:
        rec = self._store.get(video_id)
        if not rec:
            raise ValueError(f"Unbekannte video_id: {video_id}")
        promoted = watchers or list(rec.recommended_watchers)
        now = "2026-11-15T09:05:00Z"
        for w in promoted:
            if w in rec.watchers:
                rec.watchers[w].promoted_at = now
        return {
            "video_id": video_id,
            "promoted_watchers": promoted,
            "records_promoted": 1,
            "promoted_at": now,
        }

    def delete_evaluation(self, video_id: str) -> bool:
        return self._store.pop(video_id, None) is not None

    def clear_evaluations(self) -> int:
        count = len(self._store)
        self._store.clear()
        return count


def test_eval_endpoints_report_and_promote_busy_guard(
    isolated_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    cfg = app_main.get_app_config()
    stub = _StubEvalService(cfg.resolve_path(cfg.reports_dir))

    def _get_eval_svc(llm_provider=None, scanner=None, transcript_svc=None):
        if transcript_svc is not None:
            stub.last_transcript_cache_dir = str(getattr(transcript_svc, "cache_dir", ""))
        return stub

    monkeypatch.setattr(app_main, "get_evaluation_service", _get_eval_svc)
    monkeypatch.setattr(rm_mod, "get_evaluation_service", _get_eval_svc)

    client = TestClient(app_main.app)

    # Start sandbox eval background job
    r_run = client.post(
        "/api/eval/run",
        json={
            "raw_input": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "watchers": ["macro", "geopol"],
            "force_refresh": True,
            "llm_provider": "mock",
        },
    )
    assert r_run.status_code == 200
    assert r_run.json()["status"] in ("running", "completed")

    # Wait briefly for background thread to complete
    deadline = time.time() + 5.0
    job = None
    while time.time() < deadline:
        cur = client.get("/api/eval/current")
        assert cur.status_code == 200
        job = cur.json()["job"]
        if job and job["status"] != "running":
            break
        time.sleep(0.05)
    assert job is not None and job["status"] == "completed"
    # Verify sandbox transcript cache directory isolation was passed to EvaluationService
    assert stub.last_transcript_cache_dir is not None
    assert stub.last_transcript_cache_dir.endswith(str(Path("eval") / "transcripts"))

    # List & get single evaluation
    r_list = client.get("/api/eval/list")
    assert r_list.status_code == 200
    assert len(r_list.json()) == 1
    assert r_list.json()[0]["video_id"] == "dQw4w9WgXcQ"

    r_get = client.get("/api/eval/dQw4w9WgXcQ")
    assert r_get.status_code == 200
    assert r_get.json()["title"] == "Sandbox Demo Video"

    r_missing = client.get("/api/eval/doesnotexist")
    assert r_missing.status_code == 404

    # Verify eval_preview.html is listed in /api/reports
    r_reports = client.get("/api/reports")
    assert r_reports.status_code == 200
    filenames = {item["name"] for item in r_reports.json()}
    assert "eval_preview.html" in filenames

    # Busy guard: while run_manager holds exec lock, promote must fail with 409
    assert app_main.run_manager.try_acquire_exec()
    try:
        r_busy = client.post("/api/eval/dQw4w9WgXcQ/promote", json={"watchers": ["macro"]})
        assert r_busy.status_code == 409
    finally:
        app_main.run_manager.release_exec()

    # Promote succeeds once exec lock is free
    r_prom = client.post("/api/eval/dQw4w9WgXcQ/promote", json={"watchers": ["macro"]})
    assert r_prom.status_code == 200
    assert r_prom.json()["promoted_watchers"] == ["macro"]
    assert r_prom.json()["records_promoted"] == 1

    # Delete single & clear all
    r_del = client.delete("/api/eval/dQw4w9WgXcQ")
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True
    assert client.delete("/api/eval/dQw4w9WgXcQ").status_code == 404

    stub._store["dQw4w9WgXcQ"] = stub._store.get("dQw4w9WgXcQ") or VideoEvaluationRecord(
        eval_id="ev_2",
        evaluated_at="2026-11-15T09:10:00Z",
        video_id="dQw4w9WgXcQ",
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    )
    r_clr = client.delete("/api/eval")
    assert r_clr.status_code == 200
    assert r_clr.json()["cleared"] == 1
    assert client.get("/api/eval/list").json() == []


def test_eval_adopt_all_four_modes_and_filter_integration(
    isolated_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.core.filter import AnalystFilter
    from src.watchers.macro.models import Analyst as MacroAnalyst, Channel as MacroChannel

    cfg = app_main.get_app_config()
    stub = _StubEvalService(cfg.resolve_path(cfg.reports_dir))
    stub.evaluate("dQw4w9WgXcQ", watchers=["macro", "geopol", "country"])

    monkeypatch.setattr(app_main, "get_evaluation_service", lambda llm_provider=None: stub)
    client = TestClient(app_main.app)
    cat = app_main.get_catalog_service()

    # 1. Busy guard: if exec lock is held and include_promote=True, catalog must NOT be touched on 409
    assert app_main.run_manager.try_acquire_exec()
    try:
        r_busy = client.post(
            "/api/eval/dQw4w9WgXcQ/adopt",
            json={
                "watcher": "macro",
                "mode": "host_channel",
                "include_promote": True,
                "channel": {
                    "id": "macro_demo_channel",
                    "name": "Macro Demo Channel",
                    "channel_id": "UC1234567890123456789012",
                },
                "analyst": {"id": "macro_demo_channel", "name": "Macro Demo Channel"},
            },
        )
        assert r_busy.status_code == 409
        assert cat.list_channels("macro") == []
        assert cat.list_analysts("macro") == []
    finally:
        app_main.run_manager.release_exec()

    # 2. Mode 1: single -> promotes video only, catalog stays untouched
    r_single = client.post(
        "/api/eval/dQw4w9WgXcQ/adopt",
        json={"watcher": "macro", "mode": "single", "include_promote": True},
    )
    assert r_single.status_code == 200
    assert r_single.json()["analyst"] is None
    assert r_single.json()["channel"] is None
    assert r_single.json()["promote"]["promoted_watchers"] == ["macro"]
    assert cat.list_channels("macro") == []

    # 3. Mode 2: host_channel (macro) -> creates linked host analyst + channel + promotes
    r_host_m = client.post(
        "/api/eval/dQw4w9WgXcQ/adopt",
        json={
            "watcher": "macro",
            "mode": "host_channel",
            "include_promote": True,
            "channel": {
                "id": "industriemagazin",
                "name": "INDUSTRIEMAGAZIN",
                "handle": "",
                "channel_id": "UCO7kohVnA8VzILzsnagXDHw",
            },
            "analyst": {
                "id": "industriemagazin",
                "name": "INDUSTRIEMAGAZIN",
                "company": "INDUSTRIEMAGAZIN",
                "aliases": ["INDUSTRIEMAGAZIN"],
            },
        },
    )
    assert r_host_m.status_code == 200
    body_hm = r_host_m.json()
    assert body_hm["analyst"]["is_host_channel"] is True
    assert "INDUSTRIEMAGAZIN" in body_hm["analyst"]["host_channels"]
    assert "UCO7kohVnA8VzILzsnagXDHw" in body_hm["analyst"]["host_channels"]
    assert body_hm["channel"]["host_analyst_id"] == "industriemagazin"
    assert body_hm["channel"]["rss_url"].endswith("UCO7kohVnA8VzILzsnagXDHw")
    assert body_hm["promote"]["promoted_watchers"] == ["macro"]

    # Verify real AnalystFilter matches ANY future episode from this channel even with unrelated title!
    flt = AnalystFilter(
        [MacroAnalyst(**a) for a in cat.list_analysts("macro")],
        [MacroChannel(**c) for c in cat.list_channels("macro")],
    )
    assert flt.is_host_channel("UCO7kohVnA8VzILzsnagXDHw", "INDUSTRIEMAGAZIN") is True
    assert (
        flt.match_video(
            "Beliebiger neuer Videotitel ohne Sprechernamen",
            "",
            "UCO7kohVnA8VzILzsnagXDHw",
            "INDUSTRIEMAGAZIN",
        )
        == ["industriemagazin"]
    )

    # Mode 2: host_channel (geopol, include_promote=False)
    r_host_g = client.post(
        "/api/eval/dQw4w9WgXcQ/adopt",
        json={
            "watcher": "geopol",
            "mode": "host_channel",
            "include_promote": False,
            "channel": {
                "id": "industriemagazin",
                "name": "INDUSTRIEMAGAZIN",
                "channel_id": "UCO7kohVnA8VzILzsnagXDHw",
                "is_mixed_macro": True,
            },
            "analyst": {
                "id": "industriemagazin",
                "name": "INDUSTRIEMAGAZIN",
                "company": "INDUSTRIEMAGAZIN",
            },
        },
    )
    assert r_host_g.status_code == 200
    assert r_host_g.json()["channel"]["is_host_channel"] is True
    assert r_host_g.json()["channel"]["is_mixed_macro"] is True
    assert r_host_g.json()["promote"] is None

    # Mode 2: host_channel (country)
    r_host_c = client.post(
        "/api/eval/dQw4w9WgXcQ/adopt",
        json={
            "watcher": "country",
            "mode": "host_channel",
            "include_promote": True,
            "channel": {
                "id": "UCO7kohVnA8VzILzsnagXDHw",
                "channel_id": "UCO7kohVnA8VzILzsnagXDHw",
                "name": "INDUSTRIEMAGAZIN",
                "active": True,
                "notes": "Test note",
            },
        },
    )
    assert r_host_c.status_code == 200
    assert r_host_c.json()["channel"]["id"] == "UCO7kohVnA8VzILzsnagXDHw"
    assert r_host_c.json()["promote"]["promoted_watchers"] == ["country"]

    # 4. Mode 3: guest_channel (macro) -> channel with host_analyst_id=None, no new analyst created
    r_guest = client.post(
        "/api/eval/dQw4w9WgXcQ/adopt",
        json={
            "watcher": "macro",
            "mode": "guest_channel",
            "include_promote": False,
            "channel": {
                "id": "some_podcast",
                "name": "Some Finance Podcast",
                "channel_id": "UC9999999999999999999999",
            },
        },
    )
    assert r_guest.status_code == 200
    assert r_guest.json()["analyst"] is None
    assert r_guest.json()["channel"]["host_analyst_id"] is None

    # Mode 3 rejected cleanly for country
    assert (
        client.post(
            "/api/eval/dQw4w9WgXcQ/adopt",
            json={"watcher": "country", "mode": "guest_channel", "include_promote": False},
        ).status_code
        == 400
    )

    # 5. Mode 4: analyst_only (macro) -> analyst is_host_channel=False, no new channel added
    channels_before = len(cat.list_channels("macro"))
    r_an_only = client.post(
        "/api/eval/dQw4w9WgXcQ/adopt",
        json={
            "watcher": "macro",
            "mode": "analyst_only",
            "include_promote": True,
            "analyst": {
                "id": "test_speaker",
                "name": "Test Speaker",
                "company": "Independent",
                "aliases": ["T. Speaker"],
            },
        },
    )
    assert r_an_only.status_code == 200
    assert r_an_only.json()["analyst"]["is_host_channel"] is False
    assert "T. Speaker" in r_an_only.json()["analyst"]["aliases"]
    assert r_an_only.json()["channel"] is None
    assert len(cat.list_channels("macro")) == channels_before

    # Mode 4 rejected cleanly for country
    assert (
        client.post(
            "/api/eval/dQw4w9WgXcQ/adopt",
            json={"watcher": "country", "mode": "analyst_only", "include_promote": False},
        ).status_code
        == 400
    )


def test_persistent_diagnostics_origin_and_api_logs(
    isolated_env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import time
    from src.backend.orchestrator import PipelineRunResult, WatcherStepResult
    from app import diagnostics as diag_mod

    # 1. Verify origin attribution for Frontend vs Backend stacktraces
    try:
        raise RuntimeError("Frontend unit boom")
    except RuntimeError as exc_fe:
        origin_fe, tb_fe = diag_mod.log_exception("Frontend Test", exc_fe)
        assert origin_fe == "FRONTEND"
        assert "Frontend unit boom" in tb_fe

    # Simulate an exception inside OSMINTCollector backend (CatalogService._validate_watcher)
    cat = app_main.get_catalog_service()
    try:
        cat._validate_watcher("invalid_watcher")
    except ValueError as exc_be:
        origin_be, tb_be = diag_mod.log_exception("Backend Test", exc_be)
        assert origin_be == "BACKEND"
        assert "catalog_service.py" in tb_be

    # 2. Verify RunManager records watcher-level backend errors in logs, snapshot.error, and persistent log file
    class _FailingOrchestrator:
        def run_sequence(self, watchers, mode, dry_run, rescan_from_date=None):
            return PipelineRunResult(
                started_at="2026-11-15T12:40:00Z",
                finished_at="2026-11-15T12:40:41Z",
                execution_order=watchers,
                mode=mode,
                dry_run=dry_run,
                success=False,
                results={
                    "macro": WatcherStepResult(
                        watcher="macro",
                        mode=mode,
                        success=False,
                        errors=["ProxyError proxy.example.invalid:80"],
                        warnings=["Retry scheduled"],
                    )
                },
            )

    monkeypatch.setattr(rm_mod, "get_orchestrator", lambda **kwargs: _FailingOrchestrator())
    client = TestClient(app_main.app)

    r_start = client.post("/api/runs", json={"watchers": ["macro"], "mode": "full", "dry_run": False})
    assert r_start.status_code == 200

    deadline = time.time() + 5.0
    run_snap = None
    while time.time() < deadline:
        cur = client.get("/api/runs/current").json()["run"]
        if cur and cur["status"] != "running":
            run_snap = cur
            break
        time.sleep(0.05)

    assert run_snap is not None
    assert run_snap["status"] == "failed"
    assert "macro: ProxyError proxy.example.invalid:80" in (run_snap["error"] or "")
    assert any("[ORIGIN=BACKEND] [macro] ERROR: ProxyError proxy.example.invalid:80" in line for line in run_snap["logs"])

    # 3. Verify GET /api/logs reads the persistent file in tmp_path/logs/frontend.log
    r_logs = client.get("/api/logs?lines=100")
    assert r_logs.status_code == 200
    payload = r_logs.json()
    assert payload["log_file"].startswith(str(tmp_path / "logs"))
    joined = "\n".join(payload["lines"])
    assert "[ORIGIN=FRONTEND] Frontend Test" in joined
    assert "[ORIGIN=BACKEND] Backend Test" in joined
    assert "[ORIGIN=BACKEND] [macro] ERROR: ProxyError proxy.example.invalid:80" in joined


def test_briefings_targets_generate_markdown_and_delete(isolated_env) -> None:
    import json
    from datetime import datetime, timezone

    cfg, _ = isolated_env
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    (cfg.watcher_config_dir("geopol") / "regions.json").write_text(
        json.dumps([{"id": "europe", "name": "Europe & EU", "description": "European macro & policy"}]),
        encoding="utf-8",
    )
    (cfg.watcher_config_dir("country") / "countries.json").write_text(
        json.dumps([{"canonical": "Germany", "iso": "DE", "region": "Europe", "aliases": ["Deutschland"]}]),
        encoding="utf-8",
    )
    (cfg.watcher_data_dir("country") / "events.json").write_text(
        json.dumps([
            {
                "id": "ev_de_1",
                "country": "Germany",
                "region": "Europe",
                "category": "Macro, FX & Industry",
                "date": today,
                "event_summary": "Industrial policy stimulus announced.",
                "impact_details": "Supports domestic capital goods.",
                "source_video_id": "abc123def45",
                "source_video_title": "Germany Update",
                "source_channel_name": "Macro Demo",
                "source_url": "https://www.youtube.com/watch?v=abc123def45",
            }
        ]),
        encoding="utf-8",
    )

    client = TestClient(app_main.app)

    # 1. List targets
    r_targets = client.get("/api/briefings/targets?days=7")
    assert r_targets.status_code == 200
    t_body = r_targets.json()
    assert t_body["regions"][0]["name"] == "Europe & EU"
    assert t_body["regions"][0]["country_count"] == 1
    assert t_body["countries"][0]["name"] == "Germany"
    assert t_body["countries"][0]["items_7d"] == 1

    # Validation error for empty target
    assert (
        client.post(
            "/api/briefings/generate",
            json={"scope": "country", "target": "   ", "days": 7, "language": "en"},
        ).status_code
        == 400
    )

    # 2. Generate 7-day briefing in background (mock LLM mode in isolated_env)
    r_gen = client.post(
        "/api/briefings/generate",
        json={"scope": "country", "target": "Germany", "days": 7, "language": "en", "llm_provider": "mock"},
    )
    assert r_gen.status_code == 200
    assert r_gen.json()["status"] in ("running", "completed")

    job = None
    for _ in range(60):
        cur = client.get("/api/briefings/current").json()["job"]
        if cur and cur["status"] != "running":
            job = cur
            break
        time.sleep(0.05)

    assert job is not None
    assert job["status"] == "completed"
    res = job["result"]
    assert res["target"] == "Germany"
    assert res["language"] == "en"
    assert "# Germany — 7-Day Intelligence Briefing" in res["full_markdown"]
    bid = res["briefing_id"]

    # 3. List, get JSON, and download .md
    r_list = client.get("/api/briefings/list")
    assert r_list.status_code == 200
    assert len(r_list.json()) == 1
    assert r_list.json()[0]["briefing_id"] == bid

    r_get = client.get(f"/api/briefings/{bid}")
    assert r_get.status_code == 200
    assert r_get.json()["counts"]["country_events"] == 1

    r_md = client.get(f"/api/briefings/{bid}/markdown")
    assert r_md.status_code == 200
    assert "text/markdown" in r_md.headers["content-type"]
    assert "no-store" in r_md.headers.get("cache-control", "")
    assert "Industrial policy stimulus announced." in r_md.text

    assert client.get("/api/briefings/does_not_exist").status_code == 404
    assert client.get("/api/briefings/..%5Csecret").status_code == 400

    # 4. Delete briefing (.json + .md removed)
    r_del = client.delete(f"/api/briefings/{bid}")
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True
    assert client.get(f"/api/briefings/{bid}").status_code == 404
    assert client.delete(f"/api/briefings/{bid}").status_code == 404
    assert client.get("/api/briefings/list").json() == []


def test_report_fact_check_injection_and_idempotency(isolated_env) -> None:
    from app.report_enhancer import inject_fact_check_widget

    _, reports_dir = isolated_env
    sample_doc = (
        "<!DOCTYPE html><html><head><title>Demo</title></head>"
        "<body><div class='analyst-card'><div class='analyst-name'>Jane Doe</div>"
        "<table><tbody><tr><td>NEW</td><td>Gold</td><td>BULLISH</td><td>3000</td>"
        "<td>12M</td><td>2026-11-22</td><td><div class='thesis-text'>Central bank buying</div>"
        "<div><a class='source-link' href='https://youtu.be/abc'>Video</a></div></td></tr></tbody></table>"
        "</div></body></html>"
    )
    (reports_dir / "macro_market_calls.html").write_text(sample_doc, encoding="utf-8")

    client = TestClient(app_main.app)

    r_enhanced = client.get("/api/reports/macro_market_calls.html")
    assert r_enhanced.status_code == 200
    assert "no-store" in (r_enhanced.headers.get("cache-control") or "")
    assert "osmint-fact-check-script" in r_enhanced.text
    assert "https://www.google.com/search?udm=50&q=" in r_enhanced.text
    assert "please fact check" in r_enhanced.text
    assert r_enhanced.text.count("osmint-fact-check-script") == 1

    # Raw flag returns unmodified file without widget injection
    r_raw = client.get("/api/reports/macro_market_calls.html?raw=1")
    assert r_raw.status_code == 200
    assert "osmint-fact-check-script" not in r_raw.text

    # Idempotency check
    once = inject_fact_check_widget(sample_doc)
    twice = inject_fact_check_widget(once)
    assert once == twice
    assert twice.count("osmint-fact-check-script") == 1
