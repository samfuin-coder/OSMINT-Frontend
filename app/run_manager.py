"""Background job managers with exclusive execution lock, live logs, and progress tracking."""

from __future__ import annotations

import logging
import re
import threading
import uuid
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Deque, Dict, Iterator, List, Optional, Tuple

from pydantic import BaseModel, Field

from app.backend_bridge import (
    ALL_MODES,
    VALID_WATCHERS,
    extract_video_ids,
    get_app_config,
    get_briefing_service,
    get_evaluation_service,
    get_ingestion_service,
    get_orchestrator,
    get_status_service,
)
from app.diagnostics import ensure_file_logging, log_event, log_exception
from app.progress import (
    WATCHER_LABELS,
    ProgressInfo,
    ProgressTranscriptService,
    ProgressYouTubeScanner,
    count_active_channels,
)

WATCHER_ORDER = ("macro", "geopol", "country")
MAX_LOG_LINES = 600
MAX_HISTORY_ITEMS = 20

_STEP_RE = re.compile(r"===\s*Pipeline Step:\s*(MACRO|GEOPOL|COUNTRY)\b", re.IGNORECASE)
_EXTRACT_RE = re.compile(r"\[Macro\]\s+Extracting\s+'([^']+)'\s+\((\d+)/(\d+)\)")
_GEOPOL_FILTER_RE = re.compile(r"\[GeoPol\]\s+Filtered down to\s+(\d+)\s+candidate videos")


class RunSnapshot(BaseModel):
    run_id: str
    status: str  # "running" | "completed" | "failed"
    watchers: List[str]
    mode: str
    dry_run: bool = False
    llm_provider: Optional[str] = None
    rescan_from_date: Optional[str] = None
    started_at: str
    finished_at: Optional[str] = None
    progress: ProgressInfo = Field(default_factory=ProgressInfo)
    logs: List[str] = Field(default_factory=list)
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


class CheckSnapshot(BaseModel):
    job_id: str
    status: str  # "running" | "completed" | "failed"
    watchers: List[str]
    started_at: str
    finished_at: Optional[str] = None
    progress: ProgressInfo = Field(default_factory=ProgressInfo)
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


class IngestSnapshot(BaseModel):
    job_id: str
    status: str  # "running" | "completed" | "failed"
    targets: List[str]
    extract_now: bool = False
    force: bool = False
    dry_run: bool = False
    started_at: str
    finished_at: Optional[str] = None
    progress: ProgressInfo = Field(default_factory=ProgressInfo)
    logs: List[str] = Field(default_factory=list)
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


class EvalSnapshot(BaseModel):
    job_id: str
    status: str  # "running" | "completed" | "failed"
    watchers: List[str]
    force_refresh: bool = False
    llm_provider: Optional[str] = None
    started_at: str
    finished_at: Optional[str] = None
    progress: ProgressInfo = Field(default_factory=ProgressInfo)
    logs: List[str] = Field(default_factory=list)
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


class BriefingSnapshot(BaseModel):
    job_id: str
    status: str  # "running" | "completed" | "failed"
    scope: str
    target: str
    days: int = 7
    language: str = "en"
    llm_provider: Optional[str] = None
    started_at: str
    finished_at: Optional[str] = None
    progress: ProgressInfo = Field(default_factory=ProgressInfo)
    logs: List[str] = Field(default_factory=list)
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


class _RingBufferLogHandler(logging.Handler):
    def __init__(
        self,
        target: Deque[str],
        lock: threading.Lock,
        on_message: Optional[Callable[[str], None]] = None,
    ):
        super().__init__()
        self._target = target
        self._lock = lock
        self._on_message = on_message
        self.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%H:%M:%S")
        )

    def emit(self, record: logging.LogRecord) -> None:
        raw_msg = record.getMessage()
        try:
            formatted = self.format(record)
        except Exception:
            formatted = raw_msg
        with self._lock:
            self._target.append(formatted)
        if self._on_message is not None:
            try:
                self._on_message(raw_msg)
            except Exception:
                pass


def _build_scanner_and_transcript(
    cfg: Any,
    on_channel_feed: Optional[Callable[[Any], None]] = None,
    on_video_metadata: Optional[Callable[[str], None]] = None,
    on_fetch_transcript: Optional[Callable[[Any], None]] = None,
) -> Tuple[ProgressYouTubeScanner, ProgressTranscriptService]:
    scanner = ProgressYouTubeScanner(
        proxy_url=cfg.proxy_url,
        proxy_mandatory=cfg.proxy_mandatory,
        on_channel_feed=on_channel_feed,
        on_video_metadata=on_video_metadata,
    )
    transcript_svc = ProgressTranscriptService(
        cache_dir=cfg.resolve_path(cfg.transcripts_dir),
        proxy_url=cfg.proxy_url,
        proxy_mandatory=cfg.proxy_mandatory,
        max_retries=cfg.max_transcript_retries,
        consecutive_error_limit=cfg.consecutive_transcript_error_limit,
        transcript_grace_hours=cfg.transcript_grace_hours,
        on_fetch_transcript=on_fetch_transcript,
    )
    return scanner, transcript_svc


class RunManager:
    """Coordinates single-flight background pipeline runs and shared locking with immediate ingestion."""

    def __init__(self) -> None:
        self._state_lock = threading.Lock()
        self._exec_lock = threading.Lock()
        self._current: Optional[RunSnapshot] = None
        self._current_logs: Deque[str] = deque(maxlen=MAX_LOG_LINES)
        self._history: Deque[RunSnapshot] = deque(maxlen=MAX_HISTORY_ITEMS)

    def is_busy(self) -> bool:
        return self._exec_lock.locked()

    def try_acquire_exec(self) -> bool:
        return self._exec_lock.acquire(blocking=False)

    def release_exec(self) -> None:
        self._exec_lock.release()

    @contextmanager
    def exclusive_guard(self) -> Iterator[None]:
        if not self.try_acquire_exec():
            raise RuntimeError(
                "Es laeuft bereits ein Pipeline-Lauf oder eine sofortige Einspeisung. Bitte warten bis dieser Vorgang abgeschlossen ist."
            )
        try:
            yield
        finally:
            self.release_exec()

    def start_run(
        self,
        watchers: Optional[List[str]] = None,
        mode: str = "full",
        dry_run: bool = False,
        rescan_from_date: Optional[str] = None,
        llm_provider: Optional[str] = None,
    ) -> RunSnapshot:
        req_watchers = [w.strip().lower() for w in (watchers or list(WATCHER_ORDER)) if w.strip()]
        if not req_watchers:
            req_watchers = list(WATCHER_ORDER)
        unknown = [w for w in req_watchers if w not in VALID_WATCHERS]
        if unknown:
            raise ValueError(f"Unbekannte(r) Watcher: {unknown}")

        ordered_watchers = [w for w in WATCHER_ORDER if w in req_watchers]
        clean_mode = (mode or "full").strip().lower()
        if clean_mode not in ALL_MODES:
            raise ValueError(f"Unbekannter Modus '{mode}'. Erlaubt: {ALL_MODES}")

        if clean_mode in ("cache-only", "channels-only", "backfill-dates", "regroup-issues"):
            if ordered_watchers != ["country"]:
                raise ValueError(
                    f"Modus '{clean_mode}' wird nur fuer den CountryWatcher ('country') unterstuetzt."
                )

        if clean_mode == "rescan" and rescan_from_date:
            datetime.fromisoformat(rescan_from_date)

        if not self.try_acquire_exec():
            raise RuntimeError(
                "Es laeuft bereits ein Pipeline-Lauf oder eine sofortige Einspeisung."
            )

        run_id = f"ui_{uuid.uuid4().hex[:8]}"
        started_at = datetime.now(timezone.utc).isoformat()
        init_progress = ProgressInfo(
            phase="Initialisierung",
            watcher=ordered_watchers[0],
            current=0,
            total=len(ordered_watchers),
            percent=0,
            detail=f"Starte {WATCHER_LABELS[ordered_watchers[0]]} ({clean_mode})…",
        )
        with self._state_lock:
            self._current_logs = deque(maxlen=MAX_LOG_LINES)
            self._current_logs.append(
                f"Lauf {run_id} gestartet: Watcher={ordered_watchers}, Modus={clean_mode}, dry_run={dry_run}, provider={llm_provider or 'default'}"
            )
            snapshot = RunSnapshot(
                run_id=run_id,
                status="running",
                watchers=ordered_watchers,
                mode=clean_mode,
                dry_run=dry_run,
                llm_provider=llm_provider or None,
                rescan_from_date=rescan_from_date or None,
                started_at=started_at,
                progress=init_progress,
                logs=list(self._current_logs),
            )
            self._current = snapshot

        thread = threading.Thread(
            target=self._execute_run,
            args=(run_id, ordered_watchers, clean_mode, dry_run, rescan_from_date, llm_provider),
            daemon=True,
        )
        thread.start()
        return snapshot

    def _update_progress(self, prog: ProgressInfo) -> None:
        with self._state_lock:
            if self._current is not None:
                self._current = self._current.model_copy(update={"progress": prog})

    def _execute_run(
        self,
        run_id: str,
        watchers: List[str],
        mode: str,
        dry_run: bool,
        rescan_from_date: Optional[str],
        llm_provider: Optional[str],
    ) -> None:
        try:
            channel_totals = count_active_channels(watchers)
        except Exception:
            channel_totals = {w: 0 for w in watchers}

        runtime = {
            "watcher": watchers[0],
            "watcher_idx": 1,
            "channel_done": 0,
            "transcripts_done": 0,
        }

        def on_channel_feed(channel: Any) -> None:
            runtime["channel_done"] += 1
            w = runtime["watcher"]
            tot = channel_totals.get(w, 0)
            done = runtime["channel_done"]
            pct = min(99, round(done * 100 / tot)) if tot > 0 else None
            ch_name = getattr(channel, "name", None) or getattr(channel, "id", "")
            self._update_progress(
                ProgressInfo(
                    phase="Feed-Scan",
                    watcher=w,
                    current=done,
                    total=tot,
                    percent=pct,
                    current_item=str(ch_name),
                    detail=f"{WATCHER_LABELS.get(w, w)} ({runtime['watcher_idx']}/{len(watchers)}): Scanne Kanal {done}/{tot or '?'} — {ch_name}",
                )
            )

        def on_fetch_transcript(video: Any) -> None:
            runtime["transcripts_done"] += 1
            w = runtime["watcher"]
            cnt = runtime["transcripts_done"]
            title = (getattr(video, "title", None) or getattr(video, "video_id", ""))[:60]
            self._update_progress(
                ProgressInfo(
                    phase="Transkript-Abruf",
                    watcher=w,
                    current=cnt,
                    total=0,
                    percent=None,
                    current_item=str(title),
                    detail=f"{WATCHER_LABELS.get(w, w)}: Lade Transkript #{cnt} — {title}",
                )
            )

        def on_log_msg(raw_msg: str) -> None:
            m_step = _STEP_RE.search(raw_msg)
            if m_step:
                w = m_step.group(1).lower()
                runtime["watcher"] = w
                runtime["watcher_idx"] = (watchers.index(w) + 1) if w in watchers else 1
                runtime["channel_done"] = 0
                runtime["transcripts_done"] = 0
                phase_name = {
                    "report": "Report-Generierung",
                    "archive": "Archivierung",
                    "extract": "LLM-Extraktion",
                }.get(mode, "Feed-Scan")
                self._update_progress(
                    ProgressInfo(
                        phase=phase_name,
                        watcher=w,
                        current=0,
                        total=channel_totals.get(w, 0) if phase_name == "Feed-Scan" else 0,
                        percent=0 if phase_name == "Feed-Scan" and channel_totals.get(w, 0) else None,
                        detail=f"Starte {WATCHER_LABELS.get(w, w)} ({runtime['watcher_idx']}/{len(watchers)})…",
                    )
                )
                return

            m_ext = _EXTRACT_RE.search(raw_msg)
            if m_ext:
                title, cur_s, tot_s = m_ext.group(1), int(m_ext.group(2)), int(m_ext.group(3))
                w = runtime["watcher"]
                pct = min(99, round(cur_s * 100 / tot_s)) if tot_s > 0 else None
                self._update_progress(
                    ProgressInfo(
                        phase="LLM-Extraktion",
                        watcher=w,
                        current=cur_s,
                        total=tot_s,
                        percent=pct,
                        current_item=title,
                        detail=f"{WATCHER_LABELS.get(w, w)}: Extraktion {cur_s}/{tot_s} — {title}",
                    )
                )
                return

            m_geo = _GEOPOL_FILTER_RE.search(raw_msg)
            if m_geo:
                cnt = int(m_geo.group(1))
                self._update_progress(
                    ProgressInfo(
                        phase="Transkript-Abruf / Extraktion",
                        watcher="geopol",
                        current=0,
                        total=cnt,
                        percent=None,
                        detail=f"GeoPolWatcher: {cnt} relevante Videos gefiltert, verarbeite…",
                    )
                )

        ensure_file_logging()
        handler = _RingBufferLogHandler(self._current_logs, self._state_lock, on_message=on_log_msg)
        src_logger = logging.getLogger("src")
        prev_level = src_logger.level
        if src_logger.level == logging.NOTSET or src_logger.level > logging.INFO:
            src_logger.setLevel(logging.INFO)
        src_logger.addHandler(handler)
        log_event(
            f"[ORIGIN=FRONTEND] Pipeline-Run {run_id} gestartet: watchers={watchers}, mode={mode}, dry_run={dry_run}, provider={llm_provider or 'default'}"
        )

        try:
            cfg = get_app_config(llm_provider=llm_provider)
            scanner, transcript_svc = _build_scanner_and_transcript(
                cfg,
                on_channel_feed=on_channel_feed,
                on_fetch_transcript=on_fetch_transcript,
            )
            try:
                orch = get_orchestrator(
                    llm_provider=llm_provider,
                    scanner=scanner,
                    transcript_svc=transcript_svc,
                )
            except TypeError:
                orch = get_orchestrator(llm_provider=llm_provider)

            res = orch.run_sequence(
                watchers=watchers,
                mode=mode,
                dry_run=dry_run,
                rescan_from_date=rescan_from_date or None,
            )
            res_dict = res.model_dump()
            final_status = "completed" if res.success else "failed"
            finished_at = datetime.now(timezone.utc).isoformat()

            failed_details: List[str] = []
            for w_name, step_res in (res_dict.get("results") or {}).items():
                if not isinstance(step_res, dict):
                    continue
                for warn in step_res.get("warnings") or []:
                    msg = f"[ORIGIN=BACKEND] [{w_name}] WARN: {warn}"
                    log_event(msg, level="WARNING")
                    with self._state_lock:
                        self._current_logs.append(msg)
                step_errors = step_res.get("errors") or []
                for err in step_errors:
                    msg = f"[ORIGIN=BACKEND] [{w_name}] ERROR: {err}"
                    log_event(msg, level="ERROR")
                    failed_details.append(f"{w_name}: {err}")
                    with self._state_lock:
                        self._current_logs.append(msg)
                if not step_res.get("success", True) and not step_errors:
                    msg = f"[ORIGIN=BACKEND] [{w_name}] ERROR: Schritt fehlgeschlagen (keine Detailmeldung)"
                    log_event(msg, level="ERROR")
                    failed_details.append(f"{w_name}: fehlgeschlagen")
                    with self._state_lock:
                        self._current_logs.append(msg)

            err_summary = "; ".join(failed_details) if failed_details else (
                None if res.success else "Mindestens ein Watcher hat Fehler gemeldet."
            )
            log_event(
                f"[ORIGIN=FRONTEND] Pipeline-Run {run_id} beendet ({final_status}, success={res.success})",
                level="INFO" if res.success else "ERROR",
            )

            with self._state_lock:
                self._current_logs.append(
                    f"Lauf {run_id} beendet ({final_status}, success={res.success})."
                )
                assert self._current is not None
                updated = self._current.model_copy(
                    update={
                        "status": final_status,
                        "finished_at": finished_at,
                        "progress": ProgressInfo(
                            phase="Abgeschlossen" if res.success else "Mit Fehlern beendet",
                            watcher=watchers[-1] if watchers else None,
                            current=len(watchers),
                            total=len(watchers),
                            percent=100,
                            detail="Lauf abgeschlossen." if res.success else "Lauf mit Fehlern beendet.",
                        ),
                        "logs": list(self._current_logs),
                        "result": res_dict,
                        "error": err_summary,
                    }
                )
                self._current = updated
                self._history.appendleft(updated)
        except Exception as exc:
            origin, _ = log_exception(f"RunManager {run_id}", exc)
            finished_at = datetime.now(timezone.utc).isoformat()
            err_text = f"[ORIGIN={origin}] {exc}"
            with self._state_lock:
                self._current_logs.append(f"FEHLER in Lauf {run_id} {err_text}")
                assert self._current is not None
                updated = self._current.model_copy(
                    update={
                        "status": "failed",
                        "finished_at": finished_at,
                        "progress": ProgressInfo(
                            phase="Fehler",
                            detail=err_text,
                        ),
                        "logs": list(self._current_logs),
                        "error": err_text,
                    }
                )
                self._current = updated
                self._history.appendleft(updated)
        finally:
            src_logger.removeHandler(handler)
            src_logger.setLevel(prev_level)
            self.release_exec()

    def get_current(self) -> Optional[RunSnapshot]:
        with self._state_lock:
            if self._current is None:
                return None
            return self._current.model_copy(update={"logs": list(self._current_logs)})

    def get_history(self) -> List[RunSnapshot]:
        with self._state_lock:
            return list(self._history)


class CheckManager:
    """Single-flight background manager for read-only new-video checks with per-channel progress."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._exec_lock = threading.Lock()
        self._current: Optional[CheckSnapshot] = None

    def is_busy(self) -> bool:
        return self._exec_lock.locked()

    def start_check(self, watchers: Optional[List[str]] = None) -> CheckSnapshot:
        req = [w.strip().lower() for w in (watchers or list(WATCHER_ORDER)) if w.strip()]
        if not req:
            req = list(WATCHER_ORDER)
        unknown = [w for w in req if w not in VALID_WATCHERS]
        if unknown:
            raise ValueError(f"Unbekannte(r) Watcher: {unknown}")

        if not self._exec_lock.acquire(blocking=False):
            raise RuntimeError("Eine Video-Vorschau laeuft bereits.")

        try:
            counts = count_active_channels(req)
        except Exception:
            counts = {w: 0 for w in req}
        total_channels = sum(counts.values())

        job_id = f"chk_{uuid.uuid4().hex[:8]}"
        started_at = datetime.now(timezone.utc).isoformat()
        with self._lock:
            snap = CheckSnapshot(
                job_id=job_id,
                status="running",
                watchers=req,
                started_at=started_at,
                progress=ProgressInfo(
                    phase="Feed-Scan (Read-Only)",
                    watcher=req[0],
                    current=0,
                    total=total_channels,
                    percent=0 if total_channels else None,
                    detail=f"Starte Prüfung für {', '.join(WATCHER_LABELS[w] for w in req)}…",
                ),
            )
            self._current = snap

        thread = threading.Thread(
            target=self._execute_check,
            args=(job_id, req, counts, total_channels),
            daemon=True,
        )
        thread.start()
        return snap

    def _execute_check(
        self,
        job_id: str,
        watchers: List[str],
        counts: Dict[str, int],
        total_channels: int,
    ) -> None:
        boundaries: List[Tuple[str, int, int]] = []
        cursor = 0
        for w in watchers:
            c = counts.get(w, 0)
            boundaries.append((w, cursor, cursor + c))
            cursor += c

        state = {"done": 0}

        def resolve_watcher(idx: int) -> Tuple[Optional[str], int, int]:
            for w, start, end in boundaries:
                if start < idx <= end:
                    return w, idx - start, end - start
            return watchers[-1] if watchers else None, idx, total_channels

        def on_channel_feed(channel: Any) -> None:
            state["done"] += 1
            idx = state["done"]
            w, w_idx, w_tot = resolve_watcher(idx)
            pct = min(99, round(idx * 100 / total_channels)) if total_channels > 0 else None
            ch_name = getattr(channel, "name", None) or getattr(channel, "id", "")
            w_label = WATCHER_LABELS.get(w or "", w or "")
            detail = (
                f"{w_label}: Kanal {w_idx}/{w_tot} (Gesamt {idx}/{total_channels}) — {ch_name}"
                if total_channels > 0
                else f"Prüfe Kanal #{idx} — {ch_name}"
            )
            with self._lock:
                if self._current is not None:
                    self._current = self._current.model_copy(
                        update={
                            "progress": ProgressInfo(
                                phase="Feed-Scan (Read-Only)",
                                watcher=w,
                                current=idx,
                                total=total_channels,
                                percent=pct,
                                current_item=str(ch_name),
                                detail=detail,
                            )
                        }
                    )

        ensure_file_logging()
        log_event(f"[ORIGIN=FRONTEND] Check-Job {job_id} gestartet: watchers={watchers}")
        try:
            cfg = get_app_config()
            scanner = ProgressYouTubeScanner(
                proxy_url=cfg.proxy_url,
                proxy_mandatory=cfg.proxy_mandatory,
                on_channel_feed=on_channel_feed,
            )
            try:
                svc = get_status_service(scanner=scanner)
            except TypeError:
                svc = get_status_service()

            res = svc.check_new_videos(watchers=watchers)
            finished_at = datetime.now(timezone.utc).isoformat()
            log_event(
                f"[ORIGIN=FRONTEND] Check-Job {job_id} abgeschlossen: new={res.total_new_relevant_online}"
            )
            with self._lock:
                assert self._current is not None
                self._current = self._current.model_copy(
                    update={
                        "status": "completed",
                        "finished_at": finished_at,
                        "progress": ProgressInfo(
                            phase="Abgeschlossen",
                            watcher=watchers[-1] if watchers else None,
                            current=total_channels,
                            total=total_channels,
                            percent=100,
                            detail=f"Prüfung abgeschlossen ({res.total_new_relevant_online} neue relevante Videos gefunden).",
                        ),
                        "result": res.model_dump(),
                        "error": None,
                    }
                )
        except Exception as exc:
            origin, _ = log_exception(f"CheckManager {job_id}", exc)
            err_text = f"[ORIGIN={origin}] {exc}"
            finished_at = datetime.now(timezone.utc).isoformat()
            with self._lock:
                assert self._current is not None
                self._current = self._current.model_copy(
                    update={
                        "status": "failed",
                        "finished_at": finished_at,
                        "progress": ProgressInfo(phase="Fehler", detail=err_text),
                        "error": err_text,
                    }
                )
        finally:
            self._exec_lock.release()

    def get_current(self) -> Optional[CheckSnapshot]:
        with self._lock:
            return self._current


class IngestManager:
    """Background manager for single/multi-video ingestion with per-video progress and extraction logs."""

    def __init__(self, run_manager: RunManager) -> None:
        self._run_manager = run_manager
        self._lock = threading.Lock()
        self._current: Optional[IngestSnapshot] = None
        self._logs: Deque[str] = deque(maxlen=MAX_LOG_LINES)

    def is_busy(self) -> bool:
        with self._lock:
            return self._current is not None and self._current.status == "running"

    def start_ingest(
        self,
        raw_input: str,
        targets: List[str],
        extract_now: bool = False,
        force: bool = False,
        dry_run: bool = False,
        llm_provider: Optional[str] = None,
    ) -> IngestSnapshot:
        req_targets = [t.strip().lower() for t in (targets or list(WATCHER_ORDER)) if t.strip()]
        ordered_targets = [w for w in WATCHER_ORDER if w in req_targets]
        if not ordered_targets:
            raise ValueError(f"Keine gueltigen Ziel-Watcher angegeben: {targets}")

        video_ids = extract_video_ids(raw_input)
        total_vids = len(video_ids)

        if not dry_run:
            if not self._run_manager.try_acquire_exec():
                raise RuntimeError(
                    "Es laeuft bereits ein Pipeline-Lauf oder eine sofortige Einspeisung."
                )

        job_id = f"ing_{uuid.uuid4().hex[:8]}"
        started_at = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._logs = deque(maxlen=MAX_LOG_LINES)
            self._logs.append(
                f"Einspeisung {job_id} gestartet: {total_vids} Video(s) -> {ordered_targets} (extract_now={extract_now}, force={force}, dry_run={dry_run})"
            )
            snap = IngestSnapshot(
                job_id=job_id,
                status="running",
                targets=ordered_targets,
                extract_now=extract_now,
                force=force,
                dry_run=dry_run,
                started_at=started_at,
                progress=ProgressInfo(
                    phase="Vorbereitung",
                    current=0,
                    total=total_vids,
                    percent=0 if total_vids else None,
                    detail=f"Starte Einspeisung für {total_vids} Video(s)…",
                ),
                logs=list(self._logs),
            )
            self._current = snap

        thread = threading.Thread(
            target=self._execute_ingest,
            args=(job_id, raw_input, ordered_targets, extract_now, force, dry_run, llm_provider, total_vids),
            daemon=True,
        )
        thread.start()
        return snap

    def _update_progress(self, prog: ProgressInfo) -> None:
        with self._lock:
            if self._current is not None:
                self._current = self._current.model_copy(update={"progress": prog})

    def _execute_ingest(
        self,
        job_id: str,
        raw_input: str,
        targets: List[str],
        extract_now: bool,
        force: bool,
        dry_run: bool,
        llm_provider: Optional[str],
        total_vids: int,
    ) -> None:
        state = {"meta_idx": 0}

        def on_video_metadata(video_id: str) -> None:
            state["meta_idx"] += 1
            idx = state["meta_idx"]
            pct = min(85 if extract_now else 95, round(idx * (80 if extract_now else 95) / max(total_vids, 1)))
            self._update_progress(
                ProgressInfo(
                    phase="Metadaten & Transkript",
                    current=idx,
                    total=total_vids,
                    percent=pct,
                    current_item=video_id,
                    detail=f"Prüfe Video {idx}/{total_vids}: {video_id}…",
                )
            )

        def on_fetch_transcript(video: Any) -> None:
            vid = getattr(video, "video_id", "")
            title = (getattr(video, "title", "") or vid)[:55]
            self._update_progress(
                ProgressInfo(
                    phase="Transkript-Abruf",
                    current=state["meta_idx"],
                    total=total_vids,
                    percent=None,
                    current_item=title,
                    detail=f"Lade Transkript für {title} ({vid})…",
                )
            )

        def on_log_msg(raw_msg: str) -> None:
            m_step = _STEP_RE.search(raw_msg)
            if m_step:
                w = m_step.group(1).lower()
                self._update_progress(
                    ProgressInfo(
                        phase="LLM-Extraktion & Report",
                        watcher=w,
                        current=total_vids,
                        total=total_vids,
                        percent=None,
                        detail=f"Extrahiere in {WATCHER_LABELS.get(w, w)}…",
                    )
                )
                return
            m_ext = _EXTRACT_RE.search(raw_msg)
            if m_ext:
                title, cur_s, tot_s = m_ext.group(1), int(m_ext.group(2)), int(m_ext.group(3))
                self._update_progress(
                    ProgressInfo(
                        phase="LLM-Extraktion",
                        watcher="macro",
                        current=cur_s,
                        total=tot_s,
                        percent=min(99, round(cur_s * 100 / max(tot_s, 1))),
                        current_item=title,
                        detail=f"MacroWatcher: Extraktion {cur_s}/{tot_s} — {title}",
                    )
                )

        handler = _RingBufferLogHandler(self._logs, self._lock, on_message=on_log_msg)
        src_logger = logging.getLogger("src")
        prev_level = src_logger.level
        if src_logger.level == logging.NOTSET or src_logger.level > logging.INFO:
            src_logger.setLevel(logging.INFO)
        src_logger.addHandler(handler)

        ensure_file_logging()
        log_event(
            f"[ORIGIN=FRONTEND] Ingest-Job {job_id} gestartet: targets={targets}, extract_now={extract_now}, force={force}, dry_run={dry_run}"
        )
        try:
            cfg = get_app_config(llm_provider=llm_provider or None)
            scanner, transcript_svc = _build_scanner_and_transcript(
                cfg,
                on_video_metadata=on_video_metadata,
                on_fetch_transcript=on_fetch_transcript,
            )
            try:
                svc = get_ingestion_service(
                    llm_provider=llm_provider or None,
                    scanner=scanner,
                    transcript_svc=transcript_svc,
                )
            except TypeError:
                svc = get_ingestion_service(llm_provider=llm_provider or None)

            res = svc.submit(
                raw_input=raw_input,
                targets=targets,
                extract_now=extract_now,
                force=force,
                dry_run=dry_run,
            )
            finished_at = datetime.now(timezone.utc).isoformat()
            with self._lock:
                self._logs.append(f"Einspeisung {job_id} abgeschlossen.")
                assert self._current is not None
                self._current = self._current.model_copy(
                    update={
                        "status": "completed",
                        "finished_at": finished_at,
                        "progress": ProgressInfo(
                            phase="Abgeschlossen",
                            current=total_vids,
                            total=total_vids,
                            percent=100,
                            detail="Einspeisung abgeschlossen.",
                        ),
                        "logs": list(self._logs),
                        "result": res.model_dump(),
                        "error": None,
                    }
                )
        except Exception as exc:
            origin, _ = log_exception(f"IngestManager {job_id}", exc)
            err_text = f"[ORIGIN={origin}] {exc}"
            finished_at = datetime.now(timezone.utc).isoformat()
            with self._lock:
                self._logs.append(f"FEHLER in Einspeisung {job_id} {err_text}")
                assert self._current is not None
                self._current = self._current.model_copy(
                    update={
                        "status": "failed",
                        "finished_at": finished_at,
                        "progress": ProgressInfo(phase="Fehler", detail=err_text),
                        "logs": list(self._logs),
                        "error": err_text,
                    }
                )
        finally:
            src_logger.removeHandler(handler)
            src_logger.setLevel(prev_level)
            if not dry_run:
                self._run_manager.release_exec()

    def get_current(self) -> Optional[IngestSnapshot]:
        with self._lock:
            if self._current is None:
                return None
            return self._current.model_copy(update={"logs": list(self._logs)})


class EvalManager:
    """Single-flight background manager for sandbox EvaluationService runs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._exec_lock = threading.Lock()
        self._current: Optional[EvalSnapshot] = None
        self._logs: Deque[str] = deque(maxlen=MAX_LOG_LINES)

    def is_busy(self) -> bool:
        return self._exec_lock.locked()

    def start_eval(
        self,
        raw_input: str,
        watchers: Optional[List[str]] = None,
        force_refresh: bool = False,
        llm_provider: Optional[str] = None,
    ) -> EvalSnapshot:
        req = [w.strip().lower() for w in (watchers or list(WATCHER_ORDER)) if w.strip()]
        ordered = [w for w in WATCHER_ORDER if w in req]
        if not ordered:
            raise ValueError(f"Keine gueltigen Ziel-Watcher angegeben: {watchers}")

        video_ids = extract_video_ids(raw_input)
        total_vids = len(video_ids)

        if not self._exec_lock.acquire(blocking=False):
            raise RuntimeError("Eine Sandbox-Evaluierung laeuft bereits.")

        job_id = f"ev_{uuid.uuid4().hex[:8]}"
        started_at = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._logs = deque(maxlen=MAX_LOG_LINES)
            self._logs.append(
                f"Sandbox-Evaluierung {job_id} gestartet: {total_vids} Video(s) -> {ordered} (force_refresh={force_refresh}, provider={llm_provider or 'default'})"
            )
            snap = EvalSnapshot(
                job_id=job_id,
                status="running",
                watchers=ordered,
                force_refresh=force_refresh,
                llm_provider=llm_provider or None,
                started_at=started_at,
                progress=ProgressInfo(
                    phase="Sandbox-Vorbereitung",
                    current=0,
                    total=total_vids,
                    percent=0 if total_vids else None,
                    detail=f"Starte Sandbox-Evaluierung für {total_vids} Video(s)…",
                ),
                logs=list(self._logs),
            )
            self._current = snap

        thread = threading.Thread(
            target=self._execute_eval,
            args=(job_id, raw_input, ordered, force_refresh, llm_provider, total_vids),
            daemon=True,
        )
        thread.start()
        return snap

    def _update_progress(self, prog: ProgressInfo) -> None:
        with self._lock:
            if self._current is not None:
                self._current = self._current.model_copy(update={"progress": prog})

    def _execute_eval(
        self,
        job_id: str,
        raw_input: str,
        watchers: List[str],
        force_refresh: bool,
        llm_provider: Optional[str],
        total_vids: int,
    ) -> None:
        state = {"meta_idx": 0}

        def on_video_metadata(video_id: str) -> None:
            state["meta_idx"] += 1
            idx = state["meta_idx"]
            self._update_progress(
                ProgressInfo(
                    phase="Sandbox: Metadaten & Evaluierung",
                    current=idx,
                    total=total_vids,
                    percent=min(90, round((idx - 0.5) * 100 / max(total_vids, 1))),
                    current_item=video_id,
                    detail=f"Video {idx}/{total_vids}: Lade Metadaten & prüfe Watcher ({video_id})…",
                )
            )

        def on_fetch_transcript(video: Any) -> None:
            vid = getattr(video, "video_id", "")
            title = (getattr(video, "title", "") or vid)[:55]
            self._update_progress(
                ProgressInfo(
                    phase="Sandbox: Transkript & LLM",
                    current=state["meta_idx"],
                    total=total_vids,
                    percent=None,
                    current_item=title,
                    detail=f"Lade Sandbox-Transkript & evaluiere {title} ({vid})…",
                )
            )

        handler = _RingBufferLogHandler(self._logs, self._lock)
        src_logger = logging.getLogger("src")
        prev_level = src_logger.level
        if src_logger.level == logging.NOTSET or src_logger.level > logging.INFO:
            src_logger.setLevel(logging.INFO)
        src_logger.addHandler(handler)

        ensure_file_logging()
        log_event(
            f"[ORIGIN=FRONTEND] Eval-Job {job_id} gestartet: watchers={watchers}, force_refresh={force_refresh}, provider={llm_provider or 'default'}"
        )
        try:
            cfg = get_app_config(llm_provider=llm_provider or None)
            eval_transcripts_dir = cfg.resolve_path(cfg.data_dir) / "eval" / "transcripts"
            scanner = ProgressYouTubeScanner(
                proxy_url=cfg.proxy_url,
                proxy_mandatory=cfg.proxy_mandatory,
                on_video_metadata=on_video_metadata,
            )
            # Keep sandbox isolation: eval transcripts must stay in data/eval/transcripts/
            transcript_svc = ProgressTranscriptService(
                cache_dir=eval_transcripts_dir,
                proxy_url=cfg.proxy_url,
                proxy_mandatory=cfg.proxy_mandatory,
                max_retries=cfg.max_transcript_retries,
                consecutive_error_limit=cfg.consecutive_transcript_error_limit,
                transcript_grace_hours=cfg.transcript_grace_hours,
                on_fetch_transcript=on_fetch_transcript,
            )
            try:
                svc = get_evaluation_service(
                    llm_provider=llm_provider or None,
                    scanner=scanner,
                    transcript_svc=transcript_svc,
                )
            except TypeError:
                svc = get_evaluation_service(llm_provider=llm_provider or None)

            res = svc.evaluate(
                raw_input=raw_input,
                watchers=watchers,
                force_refresh=force_refresh,
            )
            finished_at = datetime.now(timezone.utc).isoformat()
            with self._lock:
                self._logs.append(f"Sandbox-Evaluierung {job_id} abgeschlossen.")
                assert self._current is not None
                self._current = self._current.model_copy(
                    update={
                        "status": "completed",
                        "finished_at": finished_at,
                        "progress": ProgressInfo(
                            phase="Abgeschlossen",
                            current=total_vids,
                            total=total_vids,
                            percent=100,
                            detail=f"Sandbox-Evaluierung abgeschlossen ({len(res.items)} Video(s)).",
                        ),
                        "logs": list(self._logs),
                        "result": res.model_dump(),
                        "error": None,
                    }
                )
        except Exception as exc:
            origin, _ = log_exception(f"EvalManager {job_id}", exc)
            err_text = f"[ORIGIN={origin}] {exc}"
            finished_at = datetime.now(timezone.utc).isoformat()
            with self._lock:
                self._logs.append(f"FEHLER in Sandbox-Evaluierung {job_id} {err_text}")
                assert self._current is not None
                self._current = self._current.model_copy(
                    update={
                        "status": "failed",
                        "finished_at": finished_at,
                        "progress": ProgressInfo(phase="Fehler", detail=err_text),
                        "logs": list(self._logs),
                        "error": err_text,
                    }
                )
        finally:
            src_logger.removeHandler(handler)
            src_logger.setLevel(prev_level)
            self._exec_lock.release()

    def get_current(self) -> Optional[EvalSnapshot]:
        with self._lock:
            if self._current is None:
                return None
            return self._current.model_copy(update={"logs": list(self._logs)})


class BriefingManager:
    """Single-flight background manager for 7-day cross-watcher BriefingService runs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._exec_lock = threading.Lock()
        self._current: Optional[BriefingSnapshot] = None
        self._logs: Deque[str] = deque(maxlen=MAX_LOG_LINES)

    def is_busy(self) -> bool:
        return self._exec_lock.locked()

    def start_briefing(
        self,
        scope: str,
        target: str,
        days: int = 7,
        language: str = "en",
        llm_provider: Optional[str] = None,
    ) -> BriefingSnapshot:
        clean_scope = (scope or "").strip().lower()
        clean_target = (target or "").strip()
        clean_lang = (language or "en").strip().lower()
        if clean_scope not in ("country", "region"):
            raise ValueError(f"Ungueltiger scope '{scope}'. Erlaubt: country, region")
        if clean_lang not in ("en", "de"):
            raise ValueError(f"Ungueltige Sprache '{language}'. Erlaubt: en, de")
        if not clean_target:
            raise ValueError("Target (Land oder Region) darf nicht leer sein.")
        if not (1 <= int(days) <= 90):
            raise ValueError("Zeitfenster 'days' muss zwischen 1 und 90 liegen.")

        if not self._exec_lock.acquire(blocking=False):
            raise RuntimeError("Es wird bereits ein Briefing generiert. Bitte kurz warten.")

        job_id = f"br_{uuid.uuid4().hex[:8]}"
        started_at = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._logs = deque(maxlen=MAX_LOG_LINES)
            self._logs.append(
                f"Briefing {job_id} gestartet: {clean_scope}='{clean_target}', days={days}, lang={clean_lang}, provider={llm_provider or 'default'}"
            )
            snap = BriefingSnapshot(
                job_id=job_id,
                status="running",
                scope=clean_scope,
                target=clean_target,
                days=int(days),
                language=clean_lang,
                llm_provider=llm_provider or None,
                started_at=started_at,
                progress=ProgressInfo(
                    phase="Daten sammeln & LLM-Briefing",
                    current=0,
                    total=1,
                    percent=None,
                    current_item=clean_target,
                    detail=f"Erstelle {days}-Tage-Briefing für {clean_target} ({clean_lang.upper()})…",
                ),
                logs=list(self._logs),
            )
            self._current = snap

        thread = threading.Thread(
            target=self._execute_briefing,
            args=(job_id, clean_scope, clean_target, int(days), clean_lang, llm_provider),
            daemon=True,
        )
        thread.start()
        return snap

    def _execute_briefing(
        self,
        job_id: str,
        scope: str,
        target: str,
        days: int,
        language: str,
        llm_provider: Optional[str],
    ) -> None:
        handler = _RingBufferLogHandler(self._logs, self._lock)
        src_logger = logging.getLogger("src")
        prev_level = src_logger.level
        if src_logger.level == logging.NOTSET or src_logger.level > logging.INFO:
            src_logger.setLevel(logging.INFO)
        src_logger.addHandler(handler)

        ensure_file_logging()
        log_event(
            f"[ORIGIN=FRONTEND] Briefing-Job {job_id} gestartet: {scope}='{target}', days={days}, lang={language}, provider={llm_provider or 'default'}"
        )
        try:
            svc = get_briefing_service(llm_provider=llm_provider or None)
            res = svc.generate_briefing(
                scope=scope,  # type: ignore[arg-type]
                target=target,
                days=days,
                language=language,  # type: ignore[arg-type]
            )
            finished_at = datetime.now(timezone.utc).isoformat()
            log_event(
                f"[ORIGIN=FRONTEND] Briefing-Job {job_id} abgeschlossen: {res.briefing_id}, tokens={res.tokens_used}"
            )
            with self._lock:
                self._logs.append(
                    f"Briefing {job_id} fertig: {res.briefing_id} (Tokens: {res.tokens_used})."
                )
                assert self._current is not None
                self._current = self._current.model_copy(
                    update={
                        "status": "completed",
                        "finished_at": finished_at,
                        "progress": ProgressInfo(
                            phase="Abgeschlossen",
                            current=1,
                            total=1,
                            percent=100,
                            current_item=target,
                            detail=f"Briefing '{target}' fertig ({res.tokens_used} Tokens).",
                        ),
                        "logs": list(self._logs),
                        "result": res.model_dump(),
                        "error": None,
                    }
                )
        except Exception as exc:
            origin, _ = log_exception(f"BriefingManager {job_id}", exc)
            err_text = f"[ORIGIN={origin}] {exc}"
            finished_at = datetime.now(timezone.utc).isoformat()
            with self._lock:
                self._logs.append(f"FEHLER in Briefing {job_id} {err_text}")
                assert self._current is not None
                self._current = self._current.model_copy(
                    update={
                        "status": "failed",
                        "finished_at": finished_at,
                        "progress": ProgressInfo(phase="Fehler", detail=err_text),
                        "logs": list(self._logs),
                        "error": err_text,
                    }
                )
        finally:
            src_logger.removeHandler(handler)
            src_logger.setLevel(prev_level)
            self._exec_lock.release()

    def get_current(self) -> Optional[BriefingSnapshot]:
        with self._lock:
            if self._current is None:
                return None
            return self._current.model_copy(update={"logs": list(self._logs)})
