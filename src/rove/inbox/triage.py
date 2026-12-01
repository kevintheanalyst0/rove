"""Which open vacancies are Kevin's to act on (2026-12-01, Kevin's rule: the inbox holds only
vacancies that need his own hand).

Every open entry is exactly one of:
- `needs_you`: a captcha, an account, a consent or a question stopped the automation;
- `queued`: the server's auto-apply or the nightly run can still try it;
- `discard`: nothing will ever apply to it, so it leaves the inbox (tracked as dismissed).

Pure reads except `discard_unfit`. No AI, no network.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from enum import Enum

from rove import config
from rove.apply import store as apply_store
from rove.apply.prepare import is_eligible
from rove.apply.store import ApplicationEntry, ApplicationStatus
from rove.inbox import store as inbox_store
from rove.inbox.store import InboxEntry
from rove.nightly import questions as nightly_questions
from rove.nightly import selector
from rove.nightly import skipped as nightly_skipped
from rove.tracking import store as tracking_store
from rove.tracking.store import TrackingAction

# Companies are counted over everything seen lately, discarded entries included: otherwise a mass
# poster would slip through again as soon as its earlier postings left the inbox.
MASS_POSTER_WINDOW = timedelta(days=30)


class State(str, Enum):
    NEEDS_YOU = "needs_you"
    QUEUED = "queued"
    DISCARD = "discard"


def _state(
    entry: InboxEntry,
    *,
    application: ApplicationEntry | None,
    waiting: set[str],
    retry: set[str],
    per_company: Counter[str],
) -> State:
    scored, job = entry.scored, entry.scored.job
    url = selector.clean_url(job.url or "")
    if selector.BLOCKED_COMPANY.search(job.company or ""):
        return State.DISCARD
    if entry.signature in waiting or url in waiting:
        return State.NEEDS_YOU
    if application is not None and application.status == ApplicationStatus.MANUAL_REQUIRED:
        return State.NEEDS_YOU
    if url in retry:
        return State.QUEUED
    if is_eligible(scored):  # the server applies to these; without auto-apply they are Kevin's
        return State.QUEUED if config.AUTO_APPLY_ENABLED else State.NEEDS_YOU
    company = selector.company_key(job.company)
    if (
        job.source in selector.SUPPORTED_SOURCES
        and not selector.EXCLUDED_TITLE.search(job.title)
        and not selector.is_mass_poster(company, per_company[company])
        and selector.worth_reading(scored.grade.value, scored.ai_evaluated)
    ):
        return State.QUEUED
    return State.DISCARD


def classify(entries: Iterable[InboxEntry], now: datetime | None = None) -> dict[str, State]:
    """Signature -> state for the given open entries."""
    cutoff = (now or datetime.now(UTC)) - MASS_POSTER_WINDOW
    per_company = Counter(
        selector.company_key(seen.scored.job.company)
        for seen in inbox_store.latest_entries().values()
        if seen.first_seen_at >= cutoff
    )
    waiting: set[str] = set()
    for skipped in nightly_skipped.list_open():
        waiting.add(selector.clean_url(skipped.url))
        if skipped.signature:
            waiting.add(skipped.signature)
    for question in nightly_questions.list_open():
        waiting.update(selector.clean_url(vacancy.url) for vacancy in question.vacancies)
    retry = {selector.clean_url(vacancy.url) for vacancy in nightly_questions.vacancies_to_retry()}
    applications = apply_store.latest_entries()
    return {
        entry.signature: _state(
            entry,
            application=applications.get(entry.signature),
            waiting=waiting,
            retry=retry,
            per_company=per_company,
        )
        for entry in entries
    }


def _open_entries() -> list[InboxEntry]:
    return inbox_store.open_entries(set(tracking_store.latest_actions()))


def discard_unfit() -> int:
    """Dismiss every open entry nothing will ever apply to. Returns how many left the inbox."""
    unfit = [signature for signature, state in classify(_open_entries()).items() if state == State.DISCARD]
    for signature in unfit:
        tracking_store.record_action(signature, TrackingAction.DISMISSED)
    return len(unfit)


def main() -> None:
    """`python -m rove.inbox.triage [--apply]`: count by state; with `--apply`, discard."""
    import argparse

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--apply", action="store_true", help="dismiss the entries marked discard")
    args = parser.parse_args()
    counts = Counter(state.value for state in classify(_open_entries()).values())
    print(dict(counts))
    if args.apply:
        print(f"descartadas: {discard_unfit()}")


if __name__ == "__main__":
    main()
