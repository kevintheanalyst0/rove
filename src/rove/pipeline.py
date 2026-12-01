"""The orchestrator (EATP-014) — runs the full pipeline end to end:

    collect -> health -> gate/dedup/cache -> prefilter -> AI evaluate ->
    validate -> rank -> persist

Streams each source to its own `data/raw/<source>.jsonl` and checkpoints
after collect (per source), after gate, and after every AI batch, so a run
interrupted by a crash, an OOM kill, or Ctrl+C can be resumed by simply
calling `run()` again — never re-scraping a source it already finished, and
never re-paying an AI provider for a job it already scored (CLAUDE.md golden
rule 3; ADR-006 id-based matching makes the AI checkpoint safe to replay).

Not ported from `legacy/jobmatch/pipeline/{process,state}.py` (CLAUDE.md
golden rule 12): the legacy version matched AI results back by list position
(`VACANTE_{N}`, exactly the P17 bug already fixed in EATP-012/013) and kept
state as one monolithic `jobs.json`/`batches.json`/`analyzed.json` trio. Here
state is the same streamed JSONL files the rest of the pipeline already
produces (`raw/<source>.jsonl`, `gated.jsonl`) plus one small checkpoint
file — composing modules EATP-003-013 already built, not reinventing them.

Note on "pause": `RunStatus.PAUSED` exists for a UI-initiated stop, but the
AI router (EATP-012) already degrades a fully-exhausted-quota day to
`ai_evaluated=False` results instead of raising — so quota exhaustion alone
never halts a run here; it just means some jobs are ranked on their
prefilter score alone. What this module resumes is a genuine interruption of
the *process* (crash/kill), not a modeled quota pause.
"""

from __future__ import annotations

import threading
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from queue import Empty, Queue

import psutil
from pydantic import BaseModel, Field

from rove import cancellation, config
from rove.ai.base import AiResult
from rove.ai.parse import match_ai_results
from rove.ai.router import AiRouter, build_default_router
from rove.apply import store as apply_store
from rove.apply.prepare import is_eligible, prepare_application
from rove.collectors import BROWSER_SOURCES, build_registry
from rove.collectors.base import (
    CollectorRegistry,
    CollectorResult,
)
from rove.config import get_logger
from rove.criteria import Criteria, load_criteria
from rove.events import EventBus
from rove.events import bus as default_bus
from rove.health.check import classify_source, record_yields, yield_baseline
from rove.history import store as history_store
from rove.inbox import store as inbox_store
from rove.inbox import triage as inbox_triage
from rove.models import Job, RunResult, RunStatus, ScoredJob, SourceHealth
from rove.profile import Profile, load_profile
from rove.quality.cache import SignatureCache
from rove.quality.filters import gate
from rove.scoring import rank_scored_jobs
from rove.scoring.evaluate import build_deferred
from rove.scoring.prefilter import run_prefilter
from rove.scoring.validate import validate_all
from rove.storage import (
    append_jsonl,
    read_json,
    read_jsonl,
    write_json,
    write_jsonl,
)
from rove.tracking import store as tracking_store

logger = get_logger(__name__)

# EATP-024: how often `_evaluate_batch_cancellable` re-checks cancellation
# while waiting on a live AI call — bounds Pausar/Cancelar's reaction time
# during the AI phase to roughly this, instead of up to AI_MAX_RETRIES x
# AI_REQUEST_TIMEOUT_SECONDS + backoff (~3 min worst case).
_CANCEL_POLL_SECONDS = 0.5

# Progress percent budget per stage — used only to give the UI (EATP-015) a
# smoothly moving number, not a precise cost model.
_COLLECT_START, _COLLECT_END = 0.0, 45.0
_GATE_START, _GATE_END = 45.0, 50.0
_PREFILTER_END = 55.0
_AI_START, _AI_END = 55.0, 95.0
_PERSIST_START = 95.0


class _Checkpoint(BaseModel):
    """Resumable state for one in-progress run, persisted to
    `config.CHECKPOINT_FILE`. `mode`/`sources` pin the checkpoint to the
    exact run it belongs to — a request with a different shape discards it
    rather than resuming into the wrong sources."""

    run_started_at: datetime
    mode: str
    sources: list[str]
    stage: str = "collecting"  # collecting -> gated -> scoring
    collected_sources: list[str] = Field(default_factory=list)
    collector_results: dict[str, dict] = Field(default_factory=dict)
    source_health: dict[str, dict] = Field(default_factory=dict)
    counts: dict[str, int] = Field(default_factory=dict)
    # EATP-028/P28: {source: {rejection_reason: count}} — see RunResult.funnel.
    funnel: dict[str, dict[str, int]] = Field(default_factory=dict)


def _load_checkpoint(mode: str, sources: list[str]) -> _Checkpoint | None:
    raw = read_json(config.CHECKPOINT_FILE)
    if not raw:
        return None
    try:
        checkpoint = _Checkpoint(**raw)
    except (TypeError, ValueError):
        return None
    if checkpoint.stage not in ("collecting", "gated", "scoring"):
        return None
    if checkpoint.mode != mode or checkpoint.sources != sources:
        logger.info("discarding stale checkpoint: requested run shape changed")
        return None
    return checkpoint


def _save_checkpoint(checkpoint: _Checkpoint) -> None:
    write_json(config.CHECKPOINT_FILE, checkpoint.model_dump(mode="json"))


def _clear_run_artifacts() -> None:
    """Wipe checkpoint/gate/AI-checkpoint files — called both when starting
    a genuinely fresh run (no stale partial state should leak in) and when a
    run finishes successfully (nothing left to resume into)."""
    for path in (config.CHECKPOINT_FILE, config.GATED_FILE, config.AI_CHECKPOINT_FILE):
        Path(path).unlink(missing_ok=True)


def reset_all_run_data() -> None:
    """Wipe every derived run artifact for a clean slate (EATP-019 — Kevin
    wants this for testing: no leftover state biasing "new"/"already seen"
    decisions on the next run).

    Deliberately leaves alone:
    - `config.TRACKING_FILE` (applied/dismissed) and `config.EVAL_DIR`
      (Kevin's good/bad labels) — his own decisions about specific jobs, not
      run-derived cache.
    - `config.INBOX_FILE` (EATP-031) — the whole point of the accumulated
      inbox is surviving exactly this kind of wipe; a "clean test run" must
      not cost Kevin real pending jobs he hasn't acted on yet.
    """
    _clear_run_artifacts()
    for path in (config.RESULTS_FILE, config.STATUS_FILE, config.SIGNATURES_FILE):
        Path(path).unlink(missing_ok=True)
    for directory in (config.RAW_DIR, config.HISTORY_DIR, config.HEALTH_DIR):
        directory = Path(directory)
        if not directory.exists():
            continue
        for entry in directory.iterdir():
            if entry.is_file():
                entry.unlink(missing_ok=True)


def _requested_sources(
    registry: CollectorRegistry, mode: str, sources: list[str] | None
) -> list[str]:
    enabled = registry.enabled_names()
    if sources is not None:
        requested = [name for name in sources if name in enabled]
    elif mode == "fast":
        requested = [name for name in enabled if name not in BROWSER_SOURCES]
    else:
        requested = list(enabled)
    return sorted(requested)


def _collect_stage(
    registry: CollectorRegistry,
    requested: list[str],
    checkpoint: _Checkpoint,
    event_bus: EventBus,
) -> tuple[list[Job], list[CollectorResult], list[SourceHealth]]:
    """Runs (or reuses, per source) every requested collector. A source
    already in `checkpoint.collected_sources` is loaded back from its raw
    JSONL instead of re-scraped. Baselines are snapshotted once up front so a
    source's health is never classified against a baseline that already
    includes this same run's own yield (see `health/check.py`'s docstring on
    call ordering)."""
    baselines = {
        source: yield_baseline(source)
        for source in requested
        if source not in checkpoint.collected_sources
    }

    all_jobs: list[Job] = []
    results: list[CollectorResult] = []
    healths: list[SourceHealth] = []
    total = len(requested)

    for index, source in enumerate(requested, start=1):
        cancellation.check()
        percent = _COLLECT_START + (_COLLECT_END - _COLLECT_START) * index / max(total, 1)

        if source in checkpoint.collected_sources:
            jobs = [Job(**raw) for raw in read_jsonl(config.raw_source_file(source))]
            result = CollectorResult(**checkpoint.collector_results[source])
            health = SourceHealth(**checkpoint.source_health[source])
            event_bus.publish(
                "collect", "running", percent,
                f"{source}: reanudado desde el checkpoint ({len(jobs)} vacantes)",
            )
        else:
            event_bus.publish("collect", "running", percent, f"Buscando en {source}...")
            jobs, result = registry.run(source)
            write_jsonl(config.raw_source_file(source), (job.model_dump(mode="json") for job in jobs))
            health = classify_source(result, baselines[source])
            record_yields([result], checkpoint.run_started_at)

            checkpoint.collected_sources.append(source)
            checkpoint.collector_results[source] = result.model_dump(mode="json")
            checkpoint.source_health[source] = health.model_dump(mode="json")
            _save_checkpoint(checkpoint)

        all_jobs.extend(jobs)
        results.append(result)
        healths.append(health)

    event_bus.publish(
        "collect", "done", _COLLECT_END, f"Recolección completa: {len(all_jobs)} vacantes"
    )
    return all_jobs, results, healths


def _gate_stage(
    all_jobs: list[Job],
    checkpoint: _Checkpoint,
    cache: SignatureCache,
    recency_days: int | None,
    event_bus: EventBus,
) -> list[Job]:
    cancellation.check()
    event_bus.publish("gate", "running", _GATE_START, "Filtrando y depurando duplicados...")

    original_max_days_old = config.MAX_DAYS_OLD
    if recency_days is not None:
        config.MAX_DAYS_OLD = recency_days
    try:
        gate_result = gate(all_jobs, cache=cache, dismissed=tracking_store.dismissed_signatures())
    finally:
        config.MAX_DAYS_OLD = original_max_days_old

    write_jsonl(config.GATED_FILE, (job.model_dump(mode="json") for job in gate_result.kept))
    checkpoint.stage = "gated"
    checkpoint.counts["collected"] = len(all_jobs)
    checkpoint.counts["gated_kept"] = len(gate_result.kept)
    checkpoint.counts["gated_rejected"] = len(gate_result.rejected)

    # EATP-028/P28: per-source rejection-reason tally — reuses the exact
    # reason strings `quality/filters.py::gate()` already produces, so
    # "the market was slow" and "a stage/source quietly filtered a lot" are
    # never confused for each other.
    by_source: dict[str, Counter[str]] = {}
    for job, reason in gate_result.rejected:
        by_source.setdefault(job.source, Counter())[reason] += 1
    checkpoint.funnel = {source: dict(reasons) for source, reasons in by_source.items()}

    _save_checkpoint(checkpoint)

    event_bus.publish(
        "gate", "done", _GATE_END, f"{len(gate_result.kept)} vacantes pasaron el filtro de calidad"
    )
    return gate_result.kept


def _collect_and_gate(
    registry: CollectorRegistry,
    requested: list[str],
    checkpoint: _Checkpoint,
    cache: SignatureCache,
    recency_days: int | None,
    event_bus: EventBus,
) -> tuple[list[Job], list[SourceHealth]]:
    """Fast path: if a prior attempt already finished gating this exact run
    (`gated.jsonl` + a `gated`/`scoring` checkpoint), skip collect and gate
    entirely — the whole point of the checkpoint (no re-scrape)."""
    if checkpoint.stage in ("gated", "scoring") and Path(config.GATED_FILE).exists():
        kept = [Job(**raw) for raw in read_jsonl(config.GATED_FILE)]
        healths = [SourceHealth(**raw) for raw in checkpoint.source_health.values()]
        event_bus.publish(
            "gate", "done", _GATE_END, f"Reanudado: {len(kept)} vacantes ya filtradas"
        )
        return kept, healths

    all_jobs, _results, healths = _collect_stage(registry, requested, checkpoint, event_bus)
    kept = _gate_stage(all_jobs, checkpoint, cache, recency_days, event_bus)
    return kept, healths


def _chunk(items: list[Job], size: int) -> list[list[Job]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _to_scored_job(job: Job, prefilter_score: int, ai_result: AiResult | None) -> ScoredJob:
    if ai_result is None:
        return ScoredJob(job=job, prefilter_score=prefilter_score, prefilter_passed=True)
    return ScoredJob(
        job=job,
        prefilter_score=prefilter_score,
        prefilter_passed=True,
        ai_evaluated=True,
        ai_score=ai_result.ai_score,
        pros=ai_result.pros,
        contras=ai_result.contras,
        summary=ai_result.summary,
    )


def _load_ai_checkpoint() -> dict[str, ScoredJob]:
    scored: dict[str, ScoredJob] = {}
    for raw in read_jsonl(config.AI_CHECKPOINT_FILE):
        try:
            item = ScoredJob(**raw)
        except (TypeError, ValueError):
            continue
        scored[item.job.signature] = item
    return scored


def _evaluate_batch_cancellable(
    router: AiRouter, batch: list[Job], profile: Profile
) -> list[AiResult]:
    """Runs `router.evaluate_batch` in a background thread and returns the
    moment it finishes OR bails out the moment cancellation is requested —
    whichever comes first (EATP-024, Kevin: Pausar/Cancelar must react like
    Explorer's copy-cancel, in ~5-10s, not wait out a stuck/slow AI call).

    There's no safe way to force-kill a Python thread mid-HTTP-call the way
    an OS-level `SIGKILL` on a real process can — so a genuinely
    in-flight call isn't interrupted, it's abandoned: the background thread
    keeps running until the SDK's own timeout/retry logic gives up on its
    own, and whatever it eventually returns is simply discarded (never
    checkpointed, since the caller never sees it) — safe because the next
    run just re-sends this same still-pending batch, same as resuming after
    a crash mid-batch already works today.
    """
    result_queue: Queue = Queue(maxsize=1)

    def _call() -> None:
        try:
            result_queue.put(("ok", router.evaluate_batch(batch, profile)))
        except Exception as exc:  # noqa: BLE001 - re-raised in the caller's own thread below
            result_queue.put(("error", exc))

    threading.Thread(target=_call, daemon=True).start()
    while True:
        cancellation.check()
        try:
            kind, payload = result_queue.get(timeout=_CANCEL_POLL_SECONDS)
            break
        except Empty:
            continue
    if kind == "error":
        raise payload
    return payload


def _score_stage(
    kept: list[Job],
    criteria: Criteria,
    router: AiRouter,
    profile: Profile,
    checkpoint: _Checkpoint,
    event_bus: EventBus,
) -> list[ScoredJob]:
    outcome = run_prefilter(kept, criteria)
    checkpoint.counts["prefilter_rejected"] = len(outcome.rejected)
    checkpoint.counts["prefilter_selected"] = len(outcome.selected)
    checkpoint.counts["prefilter_deferred"] = len(outcome.deferred)
    checkpoint.stage = "scoring"
    _save_checkpoint(checkpoint)
    event_bus.publish(
        "prefilter", "done", _PREFILTER_END,
        f"{len(outcome.selected)} vacantes para evaluar con IA, {len(outcome.deferred)} en espera",
    )

    already_scored = _load_ai_checkpoint()
    pending = [job for job in outcome.selected if job.signature not in already_scored]
    batches = _chunk(pending, config.AI_BATCH_SIZE)
    ai_scored: list[ScoredJob] = list(already_scored.values())

    if not batches:
        event_bus.publish("ai", "running", _AI_START, "Sin vacantes nuevas para evaluar con IA")

    for index, batch in enumerate(batches, start=1):
        cancellation.check()
        percent = _AI_START + (_AI_END - _AI_START) * index / len(batches)
        event_bus.publish(
            "ai", "running", percent, f"Evaluando con IA: lote {index}/{len(batches)}..."
        )
        ai_results = _evaluate_batch_cancellable(router, batch, profile)
        matched = match_ai_results(batch, ai_results)
        for job in batch:
            scored = _to_scored_job(job, outcome.scores[job.signature], matched.get(job.signature))
            ai_scored.append(scored)
            append_jsonl(config.AI_CHECKPOINT_FILE, scored.model_dump(mode="json"))

    checkpoint.counts["ai_evaluated"] = sum(1 for item in ai_scored if item.ai_evaluated)
    _save_checkpoint(checkpoint)

    deferred_scored = build_deferred(outcome.deferred, outcome.scores)
    validated = validate_all(ai_scored, criteria)
    ranked = rank_scored_jobs([*validated, *deferred_scored])

    event_bus.publish("ai", "done", _AI_END, f"Evaluación con IA completa: {len(ai_scored)} vacantes")
    return ranked


def _ai_usage_snapshot() -> dict[str, int]:
    raw = read_json(config.AI_USAGE_FILE, default={}) or {}
    today = datetime.now(UTC).date().isoformat()
    return {
        provider: data.get("requests", 0)
        for provider, data in raw.items()
        if isinstance(data, dict) and data.get("date") == today
    }


def _persist(
    ranked: list[ScoredJob],
    source_health: list[SourceHealth],
    counts: dict[str, int],
    funnel: dict[str, dict[str, int]],
    run_started_at: datetime,
    cache: SignatureCache,
    event_bus: EventBus,
) -> RunResult:
    event_bus.publish("persist", "running", _PERSIST_START, "Guardando resultados...")

    # Must run BEFORE record_run() below (history/store.py's docstring):
    # once this run's own jobs are recorded, every one of them would count
    # as "already known" against itself.
    new_signatures = [
        job.signature
        for job, is_new in history_store.mark_new([scored.job for scored in ranked])
        if is_new
    ]

    for scored in ranked:
        cache.update(
            scored.job.signature,
            final_score=scored.final_score,
            title=scored.job.title,
            company=scored.job.company,
            source=scored.job.source,
        )
    cache.save()
    history_store.record_run([scored.job for scored in ranked], run_started_at)
    # EATP-031: accumulate into the inbox — separate from RESULTS_FILE below,
    # which stays "last run only" for the diagnostics sidebar.
    inbox_store.append_run(ranked, run_started_at)

    counts = {**counts, "final": len(ranked)}
    result = RunResult(
        started_at=run_started_at,
        finished_at=datetime.now(UTC),
        status=RunStatus.SUCCESS,
        message=f"{len(ranked)} vacantes encontradas",
        counts=counts,
        funnel=funnel,
        source_health=source_health,
        jobs=ranked,
        ai_usage=_ai_usage_snapshot(),
        new_signatures=new_signatures,
    )
    write_json(config.RESULTS_FILE, result.model_dump(mode="json"))
    write_json(config.STATUS_FILE, result.model_dump(mode="json"))
    _clear_run_artifacts()

    event_bus.publish("persist", "done", 100.0, f"Listo: {len(ranked)} vacantes")
    return result


# EATP-034 (ADR-011): a job needs at least this much free memory available
# before another headless Chromium instance is launched — the VM is a
# 1 OCPU/6GB Oracle Always-Free box that also runs the always-on web server.
# Never a hard crash: falling short just stops this run's prep early,
# retried automatically tomorrow (nothing is lost, same philosophy as the
# rest of Rove).
_MIN_FREE_MEMORY_MB = 1024


def _has_memory_headroom() -> bool:
    try:
        available_mb = psutil.virtual_memory().available / (1024 * 1024)
    except Exception:  # noqa: BLE001 - a diagnostics failure must never block a run
        return True
    return available_mb >= _MIN_FREE_MEMORY_MB


def _prepare_applications(profile: Profile, router: AiRouter, event_bus: EventBus) -> None:
    """EATP-034: after persisting, prepare application drafts for every
    still-open Greenhouse/Lever job graded A+/A/B/C (Kevin's own scope — see
    `apply/prepare.py::is_eligible`), across the FULL accumulated inbox, not
    just this run's new jobs. No per-run cap (Kevin's explicit call) —
    bounded only by memory headroom and the AI layer's own quota-exhaustion
    fallback (which already refuses to call an exhausted provider, so this
    never overspends beyond what `evaluate_batch`'s scoring calls already
    left available today). Strictly sequential — one Chromium instance at a
    time, never parallel (CLAUDE.md golden rule 2)."""
    if not config.AUTO_APPLY_ENABLED:
        return

    resolved = set(tracking_store.latest_actions().keys())
    candidates = [
        entry.scored
        for entry in inbox_store.open_entries(resolved)
        if entry.signature not in apply_store.already_prepared_signatures()
        and is_eligible(entry.scored)
    ]

    if not candidates:
        event_bus.publish("apply_prep", "done", 100.0, "Sin vacantes nuevas para preparar aplicación")
        return

    prepared = 0
    for index, scored in enumerate(candidates, start=1):
        cancellation.check()
        if not _has_memory_headroom():
            logger.warning(
                "apply_prep: stopping early, low memory headroom (%d/%d prepared)",
                prepared,
                len(candidates),
            )
            event_bus.publish(
                "apply_prep",
                "running",
                100.0,
                f"Preparación pausada por memoria del VM: {prepared}/{len(candidates)}",
            )
            break

        prepare_application(scored.job, profile, router)
        prepared += 1
        event_bus.publish(
            "apply_prep",
            "running",
            100.0 * index / len(candidates),
            f"Preparando aplicaciones: {index}/{len(candidates)} ({scored.job.company})",
        )

    event_bus.publish(
        "apply_prep", "done", 100.0, f"Aplicaciones preparadas: {prepared}/{len(candidates)}"
    )


def _discard_unfit() -> None:
    """After auto-apply prep: whatever nothing will ever apply to leaves the inbox
    (`inbox/triage.py`). A failure here never undoes a run that already succeeded."""
    try:
        logger.info("inbox triage: %d vacancies discarded", inbox_triage.discard_unfit())
    except Exception:
        logger.exception("inbox triage failed; nothing was lost, the next run retries")


def _with_ai_cap(criteria: Criteria, ai_cap: int | None) -> Criteria:
    if ai_cap is None:
        return criteria
    score_floors = criteria.matcher.score_floors.model_copy(update={"ai_cap_top_n": ai_cap})
    matcher = criteria.matcher.model_copy(update={"score_floors": score_floors})
    return criteria.model_copy(update={"matcher": matcher})


def run(
    *,
    mode: str = "thorough",
    sources: list[str] | None = None,
    ai_cap: int | None = None,
    recency_days: int | None = None,
    resume: bool = True,
    registry: CollectorRegistry | None = None,
    router: AiRouter | None = None,
    profile: Profile | None = None,
    criteria: Criteria | None = None,
    event_bus: EventBus | None = None,
) -> RunResult:
    """Run the full pipeline once and return its `RunResult`.

    `mode='thorough'` (default) runs every registered source — best coverage,
    per Kevin (P4: a short list of genuinely good matches beats a long one).
    `mode='fast'` drops any source in `BROWSER_SOURCES` for a quick
    HTTP/JSON-only pass; that set is currently empty (EATP-033 removed
    Indeed, its last member), so the two modes run the same sources until a
    future browser-driven collector exists. `sources` overrides both with an
    explicit subset (mainly for tests/debugging).

    If a checkpoint from a matching, unfinished run exists and `resume` is
    true (the default), already-collected sources and already-AI-scored jobs
    are loaded from disk instead of redone. Any exception aborts the run
    without losing that progress: everything already checkpointed stays on
    disk for the next call to pick up.
    """
    config.configure_logging()
    cancellation.reset()
    event_bus = event_bus or default_bus
    profile = profile or load_profile()
    criteria = _with_ai_cap(criteria or load_criteria(), ai_cap)
    router = router or build_default_router()
    registry = registry or build_registry()

    requested = _requested_sources(registry, mode, sources)
    checkpoint = _load_checkpoint(mode, requested) if resume else None
    if checkpoint is None:
        _clear_run_artifacts()
        checkpoint = _Checkpoint(run_started_at=datetime.now(UTC), mode=mode, sources=requested)

    run_started_at = checkpoint.run_started_at
    cache = SignatureCache.load()

    try:
        kept, source_health = _collect_and_gate(
            registry, requested, checkpoint, cache, recency_days, event_bus
        )
        ranked = _score_stage(kept, criteria, router, profile, checkpoint, event_bus)
        result = _persist(
            ranked, source_health, checkpoint.counts, checkpoint.funnel, run_started_at, cache, event_bus
        )
        _prepare_applications(profile, router, event_bus)
        _discard_unfit()
        return result
    except cancellation.RunCancelled:
        # Kevin's own "Pausar"/"Cancelar" click, not a failure — logged
        # plainly (no traceback) and left as RunStatus.PAUSED rather than
        # ERROR. "Pausar" keeps the checkpoint on disk so `resume=True` (the
        # default) picks it back up on the next "Iniciar" instead of
        # re-scraping from scratch; "Cancelar" (EATP-024) additionally
        # discards it, so the next run starts genuinely fresh.
        logger.info("run cancelled by Kevin")
        discard = cancellation.is_discard_requested()
        if discard:
            _clear_run_artifacts()
        message = "Corrida descartada." if discard else "Corrida cancelada."
        write_json(
            config.STATUS_FILE,
            {
                "started_at": run_started_at.isoformat(),
                "finished_at": datetime.now(UTC).isoformat(),
                "status": RunStatus.PAUSED.value,
                "message": message,
                "counts": checkpoint.counts,
            },
        )
        event_bus.publish("error", "error", 0.0, message)
        raise
    except BaseException as exc:
        logger.error("run interrupted: %s", exc)
        write_json(
            config.STATUS_FILE,
            {
                "started_at": run_started_at.isoformat(),
                "finished_at": datetime.now(UTC).isoformat(),
                "status": RunStatus.ERROR.value,
                "message": f"{type(exc).__name__}: {exc}",
                "counts": checkpoint.counts,
            },
        )
        event_bus.publish("error", "error", 0.0, f"Corrida interrumpida: {exc}")
        raise
