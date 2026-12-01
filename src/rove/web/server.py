"""FastAPI backend for the runner UI (EATP-015, ADR-004).

Serves the single-page app in `web/static/` and drives one pipeline run at a
time in a background thread: `pipeline.run()` is a long, blocking call
(network/browser I/O), so it can't run on FastAPI's own event loop. Progress
reaches the page over Server-Sent Events, fed by the same `EventBus`
(EATP-014/events.py) the orchestrator already publishes to.

Kevin wants an explicit "Iniciar" button, not an auto-started run on page
load (his call, EATP-015 planning) — so this only ever starts a run when
`POST /run` is called.

EATP-023: Kevin wants Rove to feel like a real product, not "a
cheap local app" — no visible terminal window. The launcher (`.vbs`, see
`scripts/run_web.sh`) hides the console, but that console used to be the
off switch (close the window / Ctrl+C). Without it, the server needs to
notice on its own when Kevin is done: `_watch_for_tab_close` polls the
`EventBus`'s SSE subscriber count and self-terminates once it's been at
zero (no browser tab holding an `/events` connection open) for
`_SHUTDOWN_GRACE_SECONDS` straight — long enough to survive a page refresh
or a brief network blip (the browser's `EventSource` auto-reconnects on its
own), short enough that closing the tab actually feels like "off". Never
fires before the first subscriber ever connects (a slow WSL boot shouldn't
kill itself before Kevin's browser even loads the page), and never while a
run is in progress (closing the tab mid-scrape must not abort it — it waits
for the run to finish, then re-checks).
"""

from __future__ import annotations

import asyncio
import os
import queue
import signal
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from rove import cancellation, config
from rove.apply import store as apply_store
from rove.apply.store import ApplicationStatus
from rove.apply.submit import submit_application as submit_application_default
from rove.config import get_logger
from rove.eval import labels as eval_labels_store
from rove.eval.labels import BadReason, Label
from rove.events import EventBus, ProgressEvent
from rove.events import bus as default_bus
from rove.inbox import store as inbox_store
from rove.inbox import triage as inbox_triage
from rove.nightly import questions as nightly_questions
from rove.nightly import selector as nightly_selector
from rove.nightly import sent as nightly_sent
from rove.nightly import settings as nightly_settings
from rove.nightly import skipped as nightly_skipped
from rove.pipeline import reset_all_run_data
from rove.pipeline import run as run_pipeline
from rove.profile import load_profile
from rove.quality.cache import SignatureCache
from rove.storage import read_json
from rove.tracking import store as tracking_store
from rove.tracking.store import TrackingAction

logger = get_logger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"

# ADR-010 / EATP-026: same origin/port `run_web.sh` actually binds to
# (ROVE_PORT, default 8000) — kept as the single source of truth for
# "what port is this server on" rather than hardcoding 8000 a second time.
_PORT = os.getenv("ROVE_PORT", "8000")

# EATP-032: on the desktop, Kevin's browser always reaches the server as
# 127.0.0.1/localhost — the two hardcoded hosts below. On the always-on VM
# he reaches it over Tailscale instead (its Tailscale IP, or its MagicDNS
# name), neither of which matches those two, so legitimate requests would
# get the same 403 this check gives a real cross-origin attacker. Rather
# than hardcode the VM's address here, `ROVE_EXTRA_ALLOWED_HOSTS` (comma-
# separated `host:port` entries, e.g. `100.x.x.x:8000,rove-vm.tailnet-
# name.ts.net:8000`) extends the allowlist at deploy time — set in the
# systemd unit once Tailscale's actual address is known, empty/unset on the
# desktop where it isn't needed.
_EXTRA_ALLOWED_HOSTS = frozenset(
    h.strip() for h in os.getenv("ROVE_EXTRA_ALLOWED_HOSTS", "").split(",") if h.strip()
)
_ALLOWED_HOSTS = frozenset(
    {f"127.0.0.1:{_PORT}", f"localhost:{_PORT}"} | _EXTRA_ALLOWED_HOSTS
)
_ALLOWED_ORIGINS = frozenset(f"http://{host}" for host in _ALLOWED_HOSTS)


def _verify_same_origin(request: Request) -> None:
    """ADR-010: block a cross-origin browser tab from triggering a
    state-mutating action (start/cancel/reset a run, track a job, label a
    job) via a same-machine POST — binding to 127.0.0.1 alone does not stop
    another tab in Kevin's own browser from doing this.

    Only applied to POST routes with real side effects. Deliberately NOT
    applied to the GET routes: without an `Access-Control-Allow-Origin`
    header (never set here), the browser already refuses to let a
    cross-origin page read their JSON response, so an extra check there
    would guard against something the browser's own default same-origin
    policy already blocks.

    `Origin` absent entirely (some same-origin requests legitimately omit
    it) is allowed through; `Origin` present and not in the allowlist is
    rejected. `Host` is checked too since forging `Origin` while a proxy or
    DNS-rebinding attack changes `Host` is the other half of this attack
    class. The allowlist itself is `_ALLOWED_HOSTS`/`_ALLOWED_ORIGINS` —
    127.0.0.1/localhost plus whatever `ROVE_EXTRA_ALLOWED_HOSTS` adds
    (EATP-032: Kevin's Tailscale address on the VM).
    """
    origin = request.headers.get("origin")
    if origin is not None and origin not in _ALLOWED_ORIGINS:
        raise HTTPException(status_code=403, detail="origin not allowed")

    host = request.headers.get("host")
    if host is not None and host not in _ALLOWED_HOSTS:
        raise HTTPException(status_code=403, detail="host not allowed")

# Bounds how long a leaked SSE thread can outlive a client that disconnected
# mid-wait: q.get() would otherwise block a thread forever (no way to cancel
# a raw blocking call from outside), leaking one thread per dropped
# connection over a session. Polling instead means the worst case is one
# thread blocked for at most this long (CLAUDE.md golden rule 3).
_EVENTS_POLL_SECONDS = 1.0

# EATP-031 — inbox day buckets, in Kevin's local calendar day
# (config.KEVIN_TIMEZONE), not the server's.
def _inbox_bucket(first_seen_at: datetime, now: datetime | None = None) -> str:
    """Pure decision logic, tested directly — no I/O involved."""
    now = now or datetime.now(UTC)
    seen_local = first_seen_at.astimezone(config.KEVIN_TIMEZONE).date()
    now_local = now.astimezone(config.KEVIN_TIMEZONE).date()
    delta_days = (now_local - seen_local).days
    if delta_days <= 0:
        return "hoy"
    if delta_days == 1:
        return "ayer"
    if delta_days <= 7:
        return "esta_semana"
    return "mas_viejo"


# EATP-023 — auto-shutdown when the last browser tab goes away (see module
# docstring). Grace period survives a page refresh (EventSource reconnects
# in ~3s by default) or a brief network blip; poll interval just needs to be
# comfortably smaller than the grace period.
_SHUTDOWN_GRACE_SECONDS = 20.0
_SHUTDOWN_POLL_SECONDS = 2.0


def _should_shutdown(
    *,
    subscriber_count: int,
    ever_connected: bool,
    disconnected_since: float | None,
    running: bool,
    now: float,
    grace_seconds: float = _SHUTDOWN_GRACE_SECONDS,
) -> bool:
    """Pure decision logic, tested directly — no asyncio/timing involved."""
    if not ever_connected or subscriber_count > 0 or running or disconnected_since is None:
        return False
    return (now - disconnected_since) >= grace_seconds


async def _watch_for_tab_close(
    event_bus: EventBus,
    is_running: Callable[[], bool],
    shutdown: Callable[[], None],
    poll_seconds: float = _SHUTDOWN_POLL_SECONDS,
    grace_seconds: float = _SHUTDOWN_GRACE_SECONDS,
) -> None:
    """Runs for the lifetime of the app; never raises out (a bug here must
    never take the whole server down harder than it already would)."""
    ever_connected = False
    disconnected_since: float | None = None
    try:
        while True:
            await asyncio.sleep(poll_seconds)
            count = event_bus.subscriber_count()
            if count > 0:
                ever_connected = True
                disconnected_since = None
                continue
            if not ever_connected:
                continue
            if disconnected_since is None:
                disconnected_since = time.monotonic()
            if _should_shutdown(
                subscriber_count=count,
                ever_connected=ever_connected,
                disconnected_since=disconnected_since,
                running=is_running(),
                now=time.monotonic(),
                grace_seconds=grace_seconds,
            ):
                shutdown()
                return
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - a bug in the watcher must not crash the server
        logger.exception("tab-close watcher failed")


def _terminate_process() -> None:
    """Real shutdown action: SIGTERM is what uvicorn already treats as a
    graceful-stop signal (same as Ctrl+C in the old visible terminal)."""
    os.kill(os.getpid(), signal.SIGTERM)


class RunRequest(BaseModel):
    mode: str = "thorough"
    sources: list[str] | None = None
    ai_cap: int | None = None
    recency_days: int | None = None
    resume: bool = True


class CancelRequest(BaseModel):
    # EATP-024: "Pausar" (discard=False, the default) keeps the checkpoint
    # so the next run resumes; "Cancelar" (discard=True) throws it away too.
    discard: bool = False


class TrackRequest(BaseModel):
    signature: str
    action: TrackingAction


class NightlySettingsRequest(BaseModel):
    """EATP-037: partial update of the kill switch. Every field optional;
    `clear_pause` is how a pause date is removed (null alone means "unchanged")."""

    enabled: bool | None = None
    skip_next_run: bool | None = None
    pause_until: date | None = None
    clear_pause: bool = False
    weekly_cap_pct: int | None = Field(default=None, ge=10, le=100)


class NightlySkipRequest(BaseModel):
    url: str = Field(max_length=2000)
    reason: nightly_skipped.SkipReason
    title: str = Field(default="", max_length=300)
    company: str = Field(default="", max_length=300)
    source: str = Field(default="", max_length=80)
    note: str = Field(default="", max_length=500)
    signature: str | None = Field(default=None, max_length=200)


class NightlyQuestionRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    language: str = Field(default="es", pattern="^(es|en)$")
    vacancy: nightly_questions.VacancyRef


class NightlyAnswerRequest(BaseModel):
    answer: str = Field(min_length=1, max_length=2000)


class LabelRequest(BaseModel):
    signature: str
    label: Label
    reason: BadReason | None = None


async def _stream_events(
    event_bus: EventBus, is_disconnected: Callable[[], Awaitable[bool]]
) -> AsyncIterator[str]:
    """The SSE body: one line per `ProgressEvent`, forever. Module-level (not
    a closure inside a route) so tests can drive it directly with `anext()`
    instead of through an HTTP client — httpx's in-process ASGI transport
    fully drains a response body before handing it back, which deadlocks on
    a genuinely never-ending generator like this one."""
    subscriber_queue = event_bus.subscribe()
    try:
        while True:
            if await is_disconnected():
                break
            try:
                event: ProgressEvent = await asyncio.to_thread(
                    subscriber_queue.get, timeout=_EVENTS_POLL_SECONDS
                )
            except queue.Empty:
                continue
            yield f"data: {event.model_dump_json()}\n\n"
    finally:
        event_bus.unsubscribe(subscriber_queue)


def create_app(
    event_bus: EventBus = default_bus,
    pipeline_run: Callable[..., Any] = run_pipeline,
    reset_run_data: Callable[[], None] = reset_all_run_data,
    enable_auto_shutdown: bool = False,
    shutdown: Callable[[], None] = _terminate_process,
    submit_application: Callable[..., Any] = submit_application_default,
) -> FastAPI:
    """App factory. Tests inject a private `event_bus` and a fake
    `pipeline_run` instead of the process-wide bus and the real pipeline, so
    a route test never triggers a live scrape/AI call (CLAUDE.md §7) and
    never shares SSE subscribers with other tests. `reset_run_data` is
    injectable the same way, so a route test never touches real files on
    disk either. `submit_application` (EATP-034) follows the exact same
    pattern — a route test for `/applications/<sig>/send` never launches a
    real headless browser.

    `enable_auto_shutdown` defaults to **off** on purpose (EATP-023): the
    real self-kill (`shutdown`, default `_terminate_process` -> SIGTERM) is
    dangerous to ever run inside a test process by accident, so only the
    real production `app` at the bottom of this module turns it on. Tests
    that do want to exercise the watcher inject a harmless fake for
    `shutdown`.
    """
    # Local single-user app, one browser tab: a plain lock + dict is enough
    # to keep a double-click on "Iniciar" from firing two overlapping runs.
    lock = threading.Lock()
    state = {"running": False}

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        watcher_task = (
            asyncio.create_task(
                _watch_for_tab_close(event_bus, lambda: state["running"], shutdown)
            )
            if enable_auto_shutdown
            else None
        )
        try:
            yield
        finally:
            if watcher_task is not None:
                watcher_task.cancel()

    app = FastAPI(title="Rove", lifespan=_lifespan)
    class _NoCacheStaticFiles(StaticFiles):
        """Static assets always revalidate. Without this Edge kept serving
        months-old cached JS/CSS for this origin (127.0.0.1:8000 used to be
        Career Radar), which left the dashboard's buttons hidden."""

        async def get_response(self, path, scope):
            response = await super().get_response(path, scope)
            response.headers["Cache-Control"] = "no-cache"
            return response

    app.mount("/static", _NoCacheStaticFiles(directory=STATIC_DIR), name="static")

    def _worker(request: RunRequest) -> None:
        try:
            pipeline_run(
                mode=request.mode,
                sources=request.sources,
                ai_cap=request.ai_cap,
                recency_days=request.recency_days,
                resume=request.resume,
            )
        except cancellation.RunCancelled:
            # Kevin's own "Cancelar" click — pipeline.run() already logged
            # and published this plainly; no traceback needed here.
            pass
        except BaseException:
            # pipeline.run() already logs and publishes an "error" event on
            # the bus; this background thread has no caller left to reraise
            # to, so just make sure it's not swallowed silently.
            logger.exception("background run failed")
        finally:
            with lock:
                state["running"] = False

    @app.get("/")
    def index() -> FileResponse:
        # no-cache: always revalidate. Without it Edge kept serving a months-old
        # cached page for this origin (127.0.0.1:8000 used to be Career Radar).
        return FileResponse(
            STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"}
        )

    @app.get("/favicon.ico")
    def favicon() -> FileResponse:
        # Edge's --app mode (scripts/run_web.sh) reads this to pick the
        # Windows taskbar icon — it requests /favicon.ico directly, not
        # just the <link rel="icon"> in index.html.
        return FileResponse(STATIC_DIR / "favicon.ico")

    @app.post("/run", dependencies=[Depends(_verify_same_origin)])
    def start_run(request: RunRequest) -> JSONResponse:
        with lock:
            if state["running"]:
                return JSONResponse({"status": "already_running"})
            state["running"] = True
        threading.Thread(target=_worker, args=(request,), daemon=True).start()
        return JSONResponse({"status": "started"}, status_code=202)

    @app.post("/cancel", dependencies=[Depends(_verify_same_origin)])
    def cancel_run(request: CancelRequest = CancelRequest()) -> JSONResponse:
        """"Pausar" (discard=False)/"Cancelar" (discard=True, EATP-024) —
        no run to cancel is a 409, not a silent no-op, so the UI never shows
        "cancelling" for nothing.

        `cancellation.request()` is cooperative — picked up between loop
        iterations / at stage boundaries. EATP-024 also had a hard-kill of
        the automation browser process here, for a collector stuck *inside*
        a single blocking CDP call; removed in EATP-033 along with Indeed,
        the last source that drove a real browser. Bring an equivalent back
        if a future source does the same.
        """
        with lock:
            if not state["running"]:
                return JSONResponse({"status": "not_running"}, status_code=409)
        cancellation.request(discard=request.discard)
        message = "Descartando la corrida..." if request.discard else "Cancelando la corrida..."
        event_bus.publish("cancel", "running", 0.0, message)
        return JSONResponse({"status": "cancelling"}, status_code=202)

    @app.post("/reset", dependencies=[Depends(_verify_same_origin)])
    def reset_data() -> JSONResponse:
        """"Limpiar caché" (EATP-019, Kevin's call): wipe every derived
        run artifact for a clean test run. Refuses while a run is active —
        same reasoning as `/run`'s re-entrancy guard, since wiping
        `raw/*.jsonl`/checkpoints out from under an in-progress run would
        corrupt it, not just waste time."""
        with lock:
            if state["running"]:
                return JSONResponse({"status": "run_in_progress"}, status_code=409)
        reset_run_data()
        return JSONResponse({"status": "ok"})

    @app.get("/cache")
    def get_cache() -> JSONResponse:
        """"Ver cacheadas" (EATP-029/P29): read-only view of the signature
        cache — the vacancies currently suppressing repeats, most-recently-
        seen first. Separate from `/results`: this is about what's HIDDEN,
        not what's shown."""
        cache = SignatureCache.load()
        return JSONResponse(
            {"records": [record.model_dump(mode="json") for record in cache.records()]}
        )

    @app.post("/cache/reset", dependencies=[Depends(_verify_same_origin)])
    def reset_cache() -> JSONResponse:
        """EATP-029/P29: wipes ONLY the signature cache — deliberately
        narrower than `/reset` ("Limpiar caché" in the UI), which also wipes
        results/raw/history/health. Same in-progress guard as `/reset`: a
        run's own `_persist` step writes this same file, so clearing it out
        from under an active run would race with that write."""
        with lock:
            if state["running"]:
                return JSONResponse({"status": "run_in_progress"}, status_code=409)
        cache = SignatureCache.load()
        cache.reset()
        cache.save()
        return JSONResponse({"status": "ok"})

    @app.get("/status")
    def get_status() -> JSONResponse:
        """`has_checkpoint` (Kevin's request, 2026-08-16: after cancelling —
        or any interrupted run — "Iniciar" always silently resumed, with no
        way to choose a clean run instead) tells the UI whether there's
        anything to offer resuming *or* discarding in the first place."""
        last = read_json(config.STATUS_FILE, default=None)
        return JSONResponse(
            {
                "running": state["running"],
                "last": last,
                "has_checkpoint": config.CHECKPOINT_FILE.exists(),
            }
        )

    @app.get("/results")
    def get_results() -> JSONResponse:
        """The last completed run, plus Kevin's current applied/dismissed
        status per job — computed fresh on every call (unlike `new_signatures`
        on the `RunResult` itself, tracking status has no ordering hazard, so
        there's no need to freeze it at persist time)."""
        result = read_json(config.RESULTS_FILE, default=None)
        tracking = {
            signature: action.value
            for signature, action in tracking_store.latest_actions().items()
        }
        return JSONResponse({"result": result, "tracking": tracking})

    @app.get("/inbox")
    def get_inbox() -> JSONResponse:
        """EATP-031: every job accumulated across runs that Kevin hasn't
        applied or dismissed yet, grouped by the day he first saw it — in
        HIS timezone (`config.KEVIN_TIMEZONE`), not the server's UTC clock,
        so "Hoy" means his today. Best-score-first within each bucket
        (north star: quality over volume, README.md).

        Each entry carries its `state` (`inbox/triage.py`): only `needs_you`
        is Kevin's; `queued` waits for the automation, and `discard` leaves at
        the end of the next run."""
        resolved = set(tracking_store.latest_actions().keys())
        entries = inbox_store.open_entries(resolved)
        states = inbox_triage.classify(entries)
        buckets: dict[str, list[dict[str, Any]]] = {
            "hoy": [], "ayer": [], "esta_semana": [], "mas_viejo": [],
        }
        for entry in entries:
            buckets[_inbox_bucket(entry.first_seen_at)].append(
                {
                    "signature": entry.signature,
                    "first_seen_at": entry.first_seen_at.isoformat(),
                    "state": states[entry.signature].value,
                    "scored": entry.scored.model_dump(mode="json"),
                }
            )
        for items in buckets.values():
            items.sort(key=lambda item: item["scored"]["final_score"], reverse=True)
        return JSONResponse({"buckets": buckets, "total": len(entries)})

    @app.post("/track", dependencies=[Depends(_verify_same_origin)])
    def track(request: TrackRequest) -> JSONResponse:
        tracking_store.record_action(request.signature, request.action)
        return JSONResponse({"status": "ok", "signature": request.signature, "action": request.action.value})

    # ------------------------------------------------------------------
    # EATP-037: nightly browser-driven apply — kill switch + review lists.
    # The PC-side runner (no Origin header, Tailscale Host) and Kevin's
    # phone both use these; every POST keeps the same-origin guard.
    # ------------------------------------------------------------------

    def _nightly_settings_payload() -> dict[str, Any]:
        current = nightly_settings.load()
        decision = nightly_settings.decide(current)
        return {
            **current.model_dump(mode="json"),
            "allowed": decision.allowed,
            "reason": decision.reason,
        }

    @app.get("/nightly/settings")
    def get_nightly_settings() -> JSONResponse:
        return JSONResponse(_nightly_settings_payload())

    @app.post("/nightly/settings", dependencies=[Depends(_verify_same_origin)])
    def set_nightly_settings(request: NightlySettingsRequest) -> JSONResponse:
        changes: dict[str, Any] = {}
        if request.enabled is not None:
            changes["enabled"] = request.enabled
        if request.skip_next_run is not None:
            changes["skip_next_run"] = request.skip_next_run
        if request.weekly_cap_pct is not None:
            changes["weekly_cap_pct"] = request.weekly_cap_pct
        if request.clear_pause:
            changes["pause_until"] = None
        elif request.pause_until is not None:
            changes["pause_until"] = request.pause_until
        try:
            nightly_settings.update(**changes)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return JSONResponse(_nightly_settings_payload())

    @app.post("/nightly/consume-skip", dependencies=[Depends(_verify_same_origin)])
    def consume_nightly_skip() -> JSONResponse:
        nightly_settings.consume_skip()
        return JSONResponse(_nightly_settings_payload())

    @app.get("/nightly/skipped")
    def get_nightly_skipped() -> JSONResponse:
        return JSONResponse(
            {"items": [entry.model_dump(mode="json") for entry in nightly_skipped.list_open()]}
        )

    @app.post("/nightly/skipped", dependencies=[Depends(_verify_same_origin)])
    def add_nightly_skipped(request: NightlySkipRequest) -> JSONResponse:
        try:
            entry = nightly_skipped.record(
                request.url,
                request.reason,
                title=request.title,
                company=request.company,
                source=request.source,
                note=request.note,
                signature=request.signature,
            )
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return JSONResponse(entry.model_dump(mode="json"))

    @app.post("/nightly/skipped/{entry_id}/done", dependencies=[Depends(_verify_same_origin)])
    def resolve_nightly_skipped(entry_id: str) -> JSONResponse:
        entry = nightly_skipped.resolve(entry_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="unknown skipped entry")
        # Handled by Kevin: it must leave the inbox too, or the next run would try it again.
        resolved = set(tracking_store.latest_actions())
        for open_entry in inbox_store.open_entries(resolved):
            url = nightly_selector.clean_url(open_entry.scored.job.url or "")
            if open_entry.signature == entry.signature or url == nightly_selector.clean_url(entry.url):
                tracking_store.record_action(open_entry.signature, TrackingAction.DISMISSED)
        return JSONResponse(entry.model_dump(mode="json"))

    @app.get("/nightly/sent")
    def get_nightly_sent() -> JSONResponse:
        return JSONResponse({"items": [entry.model_dump(mode="json") for entry in nightly_sent.list_all()]})

    @app.post("/nightly/sent", dependencies=[Depends(_verify_same_origin)])
    def add_nightly_sent(request: nightly_sent.SentEntry) -> JSONResponse:
        return JSONResponse(nightly_sent.record(request).model_dump(mode="json"))

    @app.get("/nightly/questions")
    def get_nightly_questions() -> JSONResponse:
        return JSONResponse(
            {"items": [entry.model_dump(mode="json") for entry in nightly_questions.list_open()]}
        )

    @app.get("/nightly/retry")
    def get_nightly_retry() -> JSONResponse:
        return JSONResponse({"urls": [v.url for v in nightly_questions.vacancies_to_retry()]})

    @app.get("/nightly/learned-answers")
    def get_nightly_learned_answers() -> JSONResponse:
        return JSONResponse({"items": nightly_questions.learned_answers()})

    @app.post("/nightly/questions", dependencies=[Depends(_verify_same_origin)])
    def add_nightly_question(request: NightlyQuestionRequest) -> JSONResponse:
        try:
            entry = nightly_questions.record(request.question, request.language, request.vacancy)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return JSONResponse(entry.model_dump(mode="json"))

    @app.post("/nightly/questions/{question_id}/answer", dependencies=[Depends(_verify_same_origin)])
    def answer_nightly_question(question_id: str, request: NightlyAnswerRequest) -> JSONResponse:
        try:
            entry = nightly_questions.answer(question_id, request.answer)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if entry is None:
            raise HTTPException(status_code=404, detail="unknown question")
        return JSONResponse(entry.model_dump(mode="json"))

    @app.get("/applications")
    def get_applications() -> JSONResponse:
        """EATP-034: current auto-apply state per job, keyed by signature —
        same shape/pattern as `/eval/labels`. The dashboard merges this onto
        the inbox entries it already has from `/inbox` rather than this
        endpoint re-fetching/duplicating job data server-side."""
        apps = {
            signature: entry.model_dump(mode="json")
            for signature, entry in apply_store.latest_entries().items()
        }
        return JSONResponse(apps)

    @app.post("/applications/{signature}/send", dependencies=[Depends(_verify_same_origin)])
    def send_application(signature: str) -> JSONResponse:
        """Kevin's manual "Enviar aplicación" button — reuses the exact
        answers already prepared (`entry.answers`), never re-asks the AI.
        Runs synchronously (a single job, a few seconds of headless-browser
        work) rather than through the SSE/background-thread machinery built
        for a whole multi-minute pipeline run — deliberately simpler for
        this single-action scope."""
        entry = apply_store.latest_entries().get(signature)
        if entry is None:
            raise HTTPException(status_code=404, detail="no application draft for this signature")
        if entry.status != ApplicationStatus.DRAFT_READY:
            return JSONResponse(
                {"status": "not_draft_ready", "current_status": entry.status.value},
                status_code=409,
            )

        inbox_entry = inbox_store.latest_entries().get(signature)
        if inbox_entry is None:
            raise HTTPException(status_code=404, detail="job not found in inbox")

        updated = submit_application(inbox_entry.scored.job, load_profile(), entry)
        return JSONResponse(
            {
                "status": "ok",
                "signature": signature,
                "result": updated.status.value,
                "note": updated.note,
            }
        )

    @app.get("/eval/labels")
    def get_eval_labels() -> JSONResponse:
        """Kevin's good/bad labels so far, for the match-quality harness
        (EATP-017) — keyed by signature so the dashboard can show what's
        already labeled without re-asking."""
        labels = {
            signature: entry.model_dump(mode="json")
            for signature, entry in eval_labels_store.latest_labels().items()
        }
        return JSONResponse(labels)

    @app.post("/eval/label", dependencies=[Depends(_verify_same_origin)])
    def label_job(request: LabelRequest) -> JSONResponse:
        eval_labels_store.record_label(request.signature, request.label, request.reason)
        return JSONResponse({
            "status": "ok",
            "signature": request.signature,
            "label": request.label.value,
            "reason": request.reason.value if request.reason else None,
        })

    @app.get("/events")
    async def stream_events(request: Request) -> StreamingResponse:
        return StreamingResponse(
            _stream_events(event_bus, request.is_disconnected),
            media_type="text/event-stream",
        )

    return app


# EATP-023's auto-shutdown assumes a desktop session: Kevin closes the one
# browser tab, the server should go with it. EATP-032's always-on VM breaks
# that assumption on purpose — he checks in from his phone whenever, with
# long gaps in between, and the server must still be there next time, not
# have killed itself for looking briefly tab-less. `ROVE_AUTO_SHUTDOWN=0` in
# the VM's systemd unit turns this off; unset/anything else keeps the
# desktop default of "on".
_AUTO_SHUTDOWN = os.getenv("ROVE_AUTO_SHUTDOWN", "1") != "0"
app = create_app(enable_auto_shutdown=_AUTO_SHUTDOWN)
