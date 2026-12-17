"""FastAPI application for OSMINTFrontEnd."""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from app.backend_bridge import (
    get_app_config,
    get_backend_root,
    get_briefing_service,
    get_catalog_service,
    get_evaluation_service,
    get_status_service,
    list_available_reports,
    resolve_youtube_channel,
)
from app.diagnostics import ensure_file_logging, log_exception, read_recent_logs
from app.report_enhancer import inject_fact_check_widget
from app.run_manager import BriefingManager, CheckManager, EvalManager, IngestManager, RunManager

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

ensure_file_logging()
app = FastAPI(title="OSMINTFrontEnd", version="1.0.0")
run_manager = RunManager()
check_manager = CheckManager()
ingest_manager = IngestManager(run_manager)
eval_manager = EvalManager()
briefing_manager = BriefingManager()


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    origin, _ = log_exception(f"HTTP {request.method} {request.url.path}", exc)
    return JSONResponse(
        status_code=500,
        content={"detail": f"[ORIGIN={origin}] {exc}"},
    )

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---- Request Schemas ----


class CheckNewVideosRequest(BaseModel):
    watchers: Optional[List[str]] = None


class ResolveChannelRequest(BaseModel):
    query: str


class IngestRequest(BaseModel):
    raw_input: str
    targets: List[str] = Field(default_factory=lambda: ["macro", "geopol", "country"])
    extract_now: bool = False
    force: bool = False
    dry_run: bool = False
    llm_provider: Optional[str] = None


class StartRunRequest(BaseModel):
    watchers: List[str] = Field(default_factory=lambda: ["macro", "geopol", "country"])
    mode: str = "full"
    dry_run: bool = False
    rescan_from_date: Optional[str] = None
    llm_provider: Optional[str] = None


class EvalRunRequest(BaseModel):
    raw_input: str
    watchers: List[str] = Field(default_factory=lambda: ["macro", "geopol", "country"])
    force_refresh: bool = False
    llm_provider: Optional[str] = None


class EvalPromoteRequest(BaseModel):
    watchers: Optional[List[str]] = None


class EvalAdoptRequest(BaseModel):
    watcher: Literal["macro", "geopol", "country"]
    mode: Literal["single", "host_channel", "guest_channel", "analyst_only"]
    include_promote: bool = True
    channel: Optional[Dict[str, Any]] = None
    analyst: Optional[Dict[str, Any]] = None


class BriefingGenerateRequest(BaseModel):
    scope: Literal["country", "region"] = "country"
    target: str
    days: int = Field(default=7, ge=1, le=90)
    language: Literal["en", "de"] = "en"
    llm_provider: Optional[str] = None


# ---- UI Entrypoint ----


@app.get("/", response_class=HTMLResponse)
def index() -> FileResponse:
    idx = STATIC_DIR / "index.html"
    if not idx.exists():
        raise HTTPException(status_code=404, detail="index.html nicht gefunden.")
    return FileResponse(idx)


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {
        "ok": True,
        "backend_root": str(get_backend_root()),
        "run_busy": run_manager.is_busy(),
        "check_busy": check_manager.is_busy(),
        "ingest_busy": ingest_manager.is_busy(),
        "eval_busy": eval_manager.is_busy(),
        "briefing_busy": briefing_manager.is_busy(),
    }


# ---- Status & Read-Only Preview ----


@app.get("/api/status")
def api_status() -> Dict[str, Any]:
    try:
        status = get_status_service().get_status()
        data = status.model_dump()
        data["run_busy"] = run_manager.is_busy()
        data["check_busy"] = check_manager.is_busy()
        data["ingest_busy"] = ingest_manager.is_busy()
        data["eval_busy"] = eval_manager.is_busy()
        data["briefing_busy"] = briefing_manager.is_busy()
        return data
    except Exception as exc:
        origin, _ = log_exception("API handler", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.post("/api/check-new-videos")
def api_check_new_videos(req: CheckNewVideosRequest) -> Dict[str, Any]:
    try:
        snap = check_manager.start_check(watchers=req.watchers)
        return snap.model_dump()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        origin, _ = log_exception("API handler", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.get("/api/check-new-videos/current")
def api_current_check() -> Dict[str, Any]:
    snap = check_manager.get_current()
    return {
        "busy": check_manager.is_busy(),
        "job": snap.model_dump() if snap else None,
    }


# ---- Catalog (Channels & Analysts per Watcher) ----


@app.get("/api/catalog/overview")
def api_catalog_overview() -> Dict[str, Any]:
    try:
        return get_catalog_service().get_overview().model_dump()
    except Exception as exc:
        origin, _ = log_exception("API handler", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.post("/api/catalog/resolve-channel")
async def api_resolve_channel(req: ResolveChannelRequest) -> Dict[str, Any]:
    try:
        return await run_in_threadpool(resolve_youtube_channel, req.query)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/catalog/{watcher}/channels")
def api_list_channels(watcher: str) -> List[Dict[str, Any]]:
    try:
        return get_catalog_service().list_channels(watcher)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/catalog/{watcher}/channels")
def api_upsert_channel(watcher: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return get_catalog_service().upsert_channel(watcher, payload)
    except (ValueError, ValidationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        origin, _ = log_exception("API handler", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.delete("/api/catalog/{watcher}/channels/{channel_id}")
def api_delete_channel(watcher: str, channel_id: str) -> Dict[str, Any]:
    try:
        deleted = get_catalog_service().delete_channel(watcher, channel_id)
        if not deleted:
            raise HTTPException(
                status_code=404,
                detail=f"Kanal '{channel_id}' in '{watcher}' nicht gefunden.",
            )
        return {"deleted": True, "watcher": watcher, "id": channel_id}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/catalog/{watcher}/analysts")
def api_list_analysts(watcher: str) -> List[Dict[str, Any]]:
    try:
        return get_catalog_service().list_analysts(watcher)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/catalog/{watcher}/analysts")
def api_upsert_analyst(watcher: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return get_catalog_service().upsert_analyst(watcher, payload)
    except (ValueError, ValidationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        origin, _ = log_exception("API handler", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.delete("/api/catalog/{watcher}/analysts/{analyst_id}")
def api_delete_analyst(watcher: str, analyst_id: str) -> Dict[str, Any]:
    try:
        deleted = get_catalog_service().delete_analyst(watcher, analyst_id)
        if not deleted:
            raise HTTPException(
                status_code=404,
                detail=f"Analyst '{analyst_id}' in '{watcher}' nicht gefunden.",
            )
        return {"deleted": True, "watcher": watcher, "id": analyst_id}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---- Single / Multi-Video Ingestion ----


@app.post("/api/ingest")
def api_ingest(req: IngestRequest) -> Dict[str, Any]:
    try:
        snap = ingest_manager.start_ingest(
            raw_input=req.raw_input,
            targets=req.targets,
            extract_now=req.extract_now,
            force=req.force,
            dry_run=req.dry_run,
            llm_provider=req.llm_provider or None,
        )
        return snap.model_dump()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        origin, _ = log_exception("API handler", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.get("/api/ingest/current")
def api_current_ingest() -> Dict[str, Any]:
    snap = ingest_manager.get_current()
    return {
        "busy": ingest_manager.is_busy(),
        "job": snap.model_dump() if snap else None,
    }


# ---- Sandbox Evaluation ----


@app.post("/api/eval/run")
def api_eval_run(req: EvalRunRequest) -> Dict[str, Any]:
    try:
        snap = eval_manager.start_eval(
            raw_input=req.raw_input,
            watchers=req.watchers,
            force_refresh=req.force_refresh,
            llm_provider=req.llm_provider or None,
        )
        return snap.model_dump()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        origin, _ = log_exception("API handler", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.get("/api/eval/current")
def api_eval_current() -> Dict[str, Any]:
    snap = eval_manager.get_current()
    return {
        "busy": eval_manager.is_busy(),
        "job": snap.model_dump() if snap else None,
    }


@app.get("/api/eval/list")
def api_eval_list() -> List[Dict[str, Any]]:
    try:
        return [r.model_dump() for r in get_evaluation_service().list_evaluations()]
    except Exception as exc:
        origin, _ = log_exception("API handler", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.get("/api/eval/{video_id}")
def api_eval_get(video_id: str) -> Dict[str, Any]:
    try:
        rec = get_evaluation_service().get_evaluation(video_id)
        if not rec:
            raise HTTPException(
                status_code=404,
                detail=f"Keine Evaluierung fuer '{video_id}' gefunden.",
            )
        return rec.model_dump()
    except HTTPException:
        raise
    except Exception as exc:
        origin, _ = log_exception("API handler", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.post("/api/eval/{video_id}/promote")
async def api_eval_promote(video_id: str, req: EvalPromoteRequest) -> Dict[str, Any]:
    if not run_manager.try_acquire_exec():
        raise HTTPException(
            status_code=409,
            detail="Es laeuft bereits ein Pipeline-Lauf oder eine Einspeisung.",
        )

    def _promote() -> Dict[str, Any]:
        try:
            return get_evaluation_service().promote_to_production(
                video_id=video_id,
                watchers=req.watchers,
            )
        finally:
            run_manager.release_exec()

    try:
        return await run_in_threadpool(_promote)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        origin, _ = log_exception("API handler", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


def _apply_eval_catalog_adoption(
    cat_svc: Any, req: EvalAdoptRequest
) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Creates/updates linked analyst & channel catalog entries according to adoption mode."""
    saved_analyst: Optional[Dict[str, Any]] = None
    saved_channel: Optional[Dict[str, Any]] = None

    ch_input = dict(req.channel or {})
    an_input = dict(req.analyst or {})

    # Validate inputs up front before writing analysts.json or channels.json.
    if req.mode in ("host_channel", "guest_channel"):
        if req.watcher == "country":
            uc_id = str(ch_input.get("channel_id") or ch_input.get("id") or "").strip()
            if not uc_id.startswith("UC"):
                raise ValueError(
                    "CountryWatcher benoetigt eine gueltige YouTube Channel-ID (beginnend mit UC...)."
                )
        else:
            ch_id_slug = str(ch_input.get("id") or "").strip()
            ch_name = str(ch_input.get("name") or "").strip()
            if not ch_id_slug or not ch_name:
                raise ValueError("Kanal-Slug-ID und Kanal-Name duerfen nicht leer sein.")

    if req.mode in ("host_channel", "analyst_only") and req.watcher in ("macro", "geopol"):
        analyst_id = str(an_input.get("id") or "").strip()
        analyst_name = str(an_input.get("name") or "").strip()
        if not analyst_id or not analyst_name:
            raise ValueError("Analyst-ID und Analyst-Name duerfen nicht leer sein.")

        aliases = [str(a).strip() for a in (an_input.get("aliases") or []) if str(a).strip()]
        if analyst_name not in aliases:
            aliases.insert(0, analyst_name)

        host_channels = [
            str(h).strip() for h in (an_input.get("host_channels") or []) if str(h).strip()
        ]
        existing = next(
            (a for a in cat_svc.list_analysts(req.watcher) if a.get("id") == analyst_id),
            None,
        )
        if existing:
            for prev_hc in existing.get("host_channels") or []:
                if prev_hc and prev_hc not in host_channels:
                    host_channels.append(prev_hc)

        if req.mode == "host_channel":
            for ident in (ch_input.get("name"), ch_input.get("channel_id")):
                val = str(ident or "").strip()
                if val and val not in host_channels:
                    host_channels.append(val)

        is_host = req.mode == "host_channel" or bool(existing and existing.get("is_host_channel"))
        saved_analyst = cat_svc.upsert_analyst(
            req.watcher,
            {
                "id": analyst_id,
                "name": analyst_name,
                "company": str(an_input.get("company") or analyst_name).strip(),
                "aliases": aliases,
                "host_channels": host_channels,
                "is_host_channel": is_host,
            },
        )

    if req.mode in ("host_channel", "guest_channel"):
        if req.watcher == "country":
            uc_id = str(ch_input.get("channel_id") or ch_input.get("id") or "").strip()
            saved_channel = cat_svc.upsert_channel(
                "country",
                {
                    "id": uc_id,
                    "name": str(ch_input.get("name") or uc_id).strip(),
                    "handle": str(ch_input.get("handle") or "").strip(),
                    "active": bool(ch_input.get("active", True)),
                    "notes": str(ch_input.get("notes") or "").strip(),
                },
            )
        else:
            ch_id_slug = str(ch_input.get("id") or "").strip()
            ch_name = str(ch_input.get("name") or "").strip()
            yt_cid = str(ch_input.get("channel_id") or "").strip()
            rss_url = str(ch_input.get("rss_url") or "").strip()
            if not rss_url and yt_cid.startswith("UC"):
                rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={yt_cid}"

            ch_payload: Dict[str, Any] = {
                "id": ch_id_slug,
                "name": ch_name,
                "handle": str(ch_input.get("handle") or "").strip(),
                "channel_id": yt_cid,
                "rss_url": rss_url,
                "host_analyst_id": saved_analyst["id"] if saved_analyst else None,
            }
            if req.watcher == "geopol":
                ch_payload["is_host_channel"] = req.mode == "host_channel"
                ch_payload["is_mixed_macro"] = bool(ch_input.get("is_mixed_macro", False))
            saved_channel = cat_svc.upsert_channel(req.watcher, ch_payload)

    return saved_analyst, saved_channel


@app.post("/api/eval/{video_id}/adopt")
async def api_eval_adopt(video_id: str, req: EvalAdoptRequest) -> Dict[str, Any]:
    if req.watcher == "country" and req.mode in ("guest_channel", "analyst_only"):
        raise HTTPException(
            status_code=400,
            detail="CountryWatcher unterstuetzt weder Gast-Kanal-Filter noch Analysten.",
        )

    include_promote = True if req.mode == "single" else bool(req.include_promote)

    eval_svc = get_evaluation_service()
    rec = eval_svc.get_evaluation(video_id)
    if not rec:
        raise HTTPException(status_code=404, detail=f"Evaluierung '{video_id}' nicht gefunden.")
    if include_promote and req.watcher not in rec.watchers:
        raise HTTPException(
            status_code=400,
            detail=f"Watcher '{req.watcher}' wurde fuer '{video_id}' noch nicht evaluiert.",
        )

    if include_promote and not run_manager.try_acquire_exec():
        raise HTTPException(
            status_code=409,
            detail="Es laeuft bereits ein Pipeline-Lauf oder eine Einspeisung.",
        )

    def _adopt() -> Dict[str, Any]:
        try:
            saved_analyst: Optional[Dict[str, Any]] = None
            saved_channel: Optional[Dict[str, Any]] = None
            if req.mode != "single":
                saved_analyst, saved_channel = _apply_eval_catalog_adoption(
                    get_catalog_service(), req
                )
            promote_res = (
                eval_svc.promote_to_production(video_id=video_id, watchers=[req.watcher])
                if include_promote
                else None
            )
            return {
                "video_id": video_id,
                "watcher": req.watcher,
                "mode": req.mode,
                "analyst": saved_analyst,
                "channel": saved_channel,
                "promote": promote_res,
            }
        finally:
            if include_promote:
                run_manager.release_exec()

    try:
        return await run_in_threadpool(_adopt)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        origin, _ = log_exception("API handler", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.delete("/api/eval/{video_id}")
def api_eval_delete(video_id: str) -> Dict[str, Any]:
    try:
        deleted = get_evaluation_service().delete_evaluation(video_id)
        if not deleted:
            raise HTTPException(
                status_code=404,
                detail=f"Evaluierung '{video_id}' nicht gefunden.",
            )
        return {"deleted": True, "video_id": video_id}
    except HTTPException:
        raise
    except Exception as exc:
        origin, _ = log_exception("API handler", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.delete("/api/eval")
def api_eval_clear() -> Dict[str, Any]:
    try:
        count = get_evaluation_service().clear_evaluations()
        return {"cleared": count}
    except Exception as exc:
        origin, _ = log_exception("API handler", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


# ---- Pipeline Runs ----


@app.post("/api/runs")
def api_start_run(req: StartRunRequest) -> Dict[str, Any]:
    try:
        snap = run_manager.start_run(
            watchers=req.watchers,
            mode=req.mode,
            dry_run=req.dry_run,
            rescan_from_date=req.rescan_from_date,
            llm_provider=req.llm_provider or None,
        )
        return snap.model_dump()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        origin, _ = log_exception("POST /api/runs", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.get("/api/runs/current")
def api_current_run() -> Dict[str, Any]:
    snap = run_manager.get_current()
    return {
        "busy": run_manager.is_busy(),
        "run": snap.model_dump() if snap else None,
    }


@app.get("/api/runs/history")
def api_run_history() -> List[Dict[str, Any]]:
    return [r.model_dump() for r in run_manager.get_history()]


@app.get("/api/logs")
def api_get_logs(lines: int = Query(default=200, ge=1, le=2000)) -> Dict[str, Any]:
    return read_recent_logs(lines=lines)


# ---- 7-Day Cross-Watcher Briefings ----


def _validate_briefing_id(briefing_id: str) -> str:
    clean = (briefing_id or "").strip()
    if not clean or ".." in clean or "/" in clean or "\\" in clean or not re.fullmatch(r"[A-Za-z0-9._-]+", clean):
        raise HTTPException(status_code=400, detail="Ungueltige Briefing-ID.")
    return clean


@app.get("/api/briefings/targets")
def api_briefing_targets(days: int = Query(default=7, ge=1, le=90)) -> Dict[str, Any]:
    try:
        return get_briefing_service().list_targets(days=days).model_dump()
    except Exception as exc:
        origin, _ = log_exception("GET /api/briefings/targets", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.post("/api/briefings/generate")
def api_briefing_generate(req: BriefingGenerateRequest) -> Dict[str, Any]:
    try:
        snap = briefing_manager.start_briefing(
            scope=req.scope,
            target=req.target,
            days=req.days,
            language=req.language,
            llm_provider=req.llm_provider or None,
        )
        return snap.model_dump()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        origin, _ = log_exception("POST /api/briefings/generate", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.get("/api/briefings/current")
def api_briefing_current() -> Dict[str, Any]:
    snap = briefing_manager.get_current()
    return {
        "busy": briefing_manager.is_busy(),
        "job": snap.model_dump() if snap else None,
    }


@app.get("/api/briefings/list")
def api_briefing_list(limit: int = Query(default=50, ge=1, le=200)) -> List[Dict[str, Any]]:
    try:
        return [b.model_dump() for b in get_briefing_service().list_briefings(limit=limit)]
    except Exception as exc:
        origin, _ = log_exception("GET /api/briefings/list", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.get("/api/briefings/{briefing_id}")
def api_briefing_get(briefing_id: str) -> Dict[str, Any]:
    bid = _validate_briefing_id(briefing_id)
    try:
        return get_briefing_service().get_briefing(bid).model_dump()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        origin, _ = log_exception(f"GET /api/briefings/{bid}", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.get("/api/briefings/{briefing_id}/markdown")
def api_briefing_markdown(briefing_id: str) -> Response:
    bid = _validate_briefing_id(briefing_id)
    try:
        res = get_briefing_service().get_briefing(bid)
        return Response(
            content=res.full_markdown,
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{bid}.md"',
                "Cache-Control": "no-store, no-cache, must-revalidate",
            },
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        origin, _ = log_exception(f"GET /api/briefings/{bid}/markdown", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.delete("/api/briefings/{briefing_id}")
def api_briefing_delete(briefing_id: str) -> Dict[str, Any]:
    bid = _validate_briefing_id(briefing_id)
    try:
        svc = get_briefing_service()
        bdir = svc.briefings_dir.resolve()
        removed = False
        for ext in (".json", ".md"):
            target = (bdir / f"{bid}{ext}").resolve()
            if target.parent != bdir:
                raise HTTPException(status_code=400, detail="Ungueltiger Dateipfad.")
            if target.exists() and target.is_file():
                target.unlink()
                removed = True
        if not removed:
            raise HTTPException(status_code=404, detail=f"Briefing '{bid}' nicht gefunden.")
        return {"deleted": True, "briefing_id": bid}
    except HTTPException:
        raise
    except Exception as exc:
        origin, _ = log_exception(f"DELETE /api/briefings/{bid}", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


# ---- Reports ----


@app.get("/api/reports")
def api_list_reports() -> List[Dict[str, Any]]:
    try:
        return list_available_reports()
    except Exception as exc:
        origin, _ = log_exception("API handler", exc)
        raise HTTPException(status_code=500, detail=f"[ORIGIN={origin}] {exc}") from exc


@app.get("/api/reports/{filename}")
def api_get_report(filename: str, raw: bool = Query(default=False)):
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Ungueltiger Dateiname.")
    cfg = get_app_config()
    reports_dir = cfg.resolve_path(cfg.reports_dir).resolve()
    target = (reports_dir / filename).resolve()
    if target.parent != reports_dir:
        raise HTTPException(status_code=400, detail="Ungueltiger Dateipfad.")
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail=f"Report '{filename}' nicht gefunden.")

    no_cache_headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
    }

    if target.suffix.lower() == ".md" and not raw:
        text = target.read_text(encoding="utf-8")
        escaped = html.escape(text)
        doc = f"""<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="utf-8">
<title>{html.escape(filename)}</title>
<style>
  body {{ font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; max-width: 960px; margin: 2rem auto; padding: 0 1.25rem; background: #0f172a; color: #e2e8f0; line-height: 1.6; }}
  header {{ display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid #334155; padding-bottom: 0.75rem; margin-bottom: 1.25rem; }}
  a {{ color: #38bdf8; }}
  pre {{ white-space: pre-wrap; word-wrap: break-word; background: #1e293b; padding: 1.25rem; border-radius: 10px; border: 1px solid #334155; font-size: 0.92rem; }}
</style>
</head>
<body>
  <header>
    <strong>{html.escape(filename)}</strong>
    <a href="?raw=1">Als Rohdatei oeffnen</a>
  </header>
  <pre>{escaped}</pre>
</body>
</html>"""
        return HTMLResponse(content=doc, headers=no_cache_headers)

    if target.suffix.lower() == ".html" and not raw:
        enhanced = inject_fact_check_widget(target.read_text(encoding="utf-8"))
        return HTMLResponse(content=enhanced, headers=no_cache_headers)

    media_type = "text/html; charset=utf-8" if target.suffix.lower() == ".html" else "text/plain; charset=utf-8"
    return FileResponse(path=target, media_type=media_type, headers=no_cache_headers)
