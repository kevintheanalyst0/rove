"""The inbox holds only what needs Kevin (inbox/triage.py)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from rove import config
from rove.apply.store import ApplicationEntry, ApplicationStatus, record_entry
from rove.inbox import store as inbox_store
from rove.inbox import triage
from rove.inbox.triage import State
from rove.models import Job, ScoredJob
from rove.nightly import questions, skipped
from rove.tracking import store as tracking_store


@pytest.fixture(autouse=True)
def _files(monkeypatch, tmp_path):
    for name in ("INBOX_FILE", "TRACKING_FILE", "APPLICATIONS_FILE", "NIGHTLY_SKIPPED_FILE",
                 "NIGHTLY_QUESTIONS_FILE", "NIGHTLY_LEARNED_ANSWERS_FILE"):
        monkeypatch.setattr(config, name, tmp_path / f"{name.lower()}.jsonl")
    monkeypatch.setattr(config, "AUTO_APPLY_ENABLED", True)


def _add(signature: str, *, source="occ", title="Analista de datos", company="Acme", score=90,
         evaluated=True, seen: datetime | None = None) -> str:
    url = f"https://jobs.test/{signature}"
    job = Job(source=source, source_job_id=signature, signature=signature, title=title,
              company=company, description="x" * 250, url=url)
    scored = ScoredJob(job=job, prefilter_score=score, prefilter_passed=True, ai_evaluated=evaluated, ai_score=score)
    inbox_store.append_run([scored], seen or datetime.now(UTC))
    return url


def _states() -> dict[str, State]:
    return triage.classify(inbox_store.open_entries(set(tracking_store.latest_actions())))


@pytest.mark.parametrize("fields,expected", [
    ({}, State.QUEUED),
    ({"score": 20}, State.DISCARD),
    ({"score": 20, "evaluated": False}, State.QUEUED),
    ({"title": "Ejecutivo de ventas"}, State.DISCARD),
    ({"company": "ALTEN MÉXICO"}, State.DISCARD),
    ({"source": "linkedin"}, State.DISCARD),
    ({"source": "greenhouse"}, State.QUEUED),
    ({"source": "greenhouse", "score": 20}, State.DISCARD),
])
def test_what_the_automation_can_try_waits_and_the_rest_leaves(fields, expected):
    _add("a", **fields)
    assert _states() == {"a": expected}


def test_a_captcha_on_the_server_side_is_his():
    _add("a", source="greenhouse")
    record_entry(ApplicationEntry(signature="a", status=ApplicationStatus.MANUAL_REQUIRED, note="captcha"))
    assert _states() == {"a": State.NEEDS_YOU}


def test_what_the_nightly_run_left_for_him_is_his_even_with_a_low_grade():
    url = _add("a", score=20)
    skipped.record(url, skipped.SkipReason.CAPTCHA)
    assert _states() == {"a": State.NEEDS_YOU}


def test_an_open_question_is_his_and_once_answered_it_is_retried():
    url = _add("a", score=20)
    entry = questions.record("¿Tienes auto?", "es", questions.VacancyRef(url=url))
    assert _states() == {"a": State.NEEDS_YOU}
    questions.answer(entry.id, "Sí")
    assert _states() == {"a": State.QUEUED}


def test_mass_posters_are_counted_including_entries_already_discarded():
    for index in range(5):
        _add(f"old{index}", company="Pavago")
    assert triage.discard_unfit() == 5
    _add("new", company="Pavago")
    assert _states() == {"new": State.DISCARD}


def test_old_postings_and_placeholder_names_do_not_make_a_mass_poster():
    long_ago = datetime.now(UTC) - timedelta(days=60)
    for index in range(5):
        _add(f"old{index}", company="Acme", seen=long_ago)
        _add(f"anon{index}", company="Confidencial")
    _add("new", company="Acme")
    states = _states()
    assert states["new"] == State.QUEUED and states["anon0"] == State.QUEUED


def test_discard_unfit_dismisses_only_the_unfit():
    _add("keep")
    _add("drop", score=20)
    assert triage.discard_unfit() == 1
    assert set(tracking_store.latest_actions()) == {"drop"}
