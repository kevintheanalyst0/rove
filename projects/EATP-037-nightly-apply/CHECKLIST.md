# EATP-037 — Checklist & time log

> Keep this updated live. Tick `[ ]` → `[x]` as you go. Record time per phase.

## Phases
### Phase 0 — Spikes (no submissions, nothing sent)
- [x] Read Claude quota from WSL the way Pulse does (2026-11-22: session 45 %, weekly 45 %)
- [x] Check hibernation / wake-timer support with `powercfg` (2026-11-22: hibernation disabled, S0 only)
- [x] Compare Kevin's CVs on `D:` with the ones in Notion (identical, SHA-256)
- [x] `claude -p --chrome` drives Chrome from WSL on a sample page (2026-11-22, Haiku, 9 turns, no denials)
- [x] Same on a real OCC vacancy, no submit (2026-11-22: opened, clicked Postularme, listed 9 questions, closed, nothing sent)
- [ ] Same with the screen locked after a timed wake, then a multi-vacancy batch that fills a form
- [x] Chrome behaviour with the screen locked after waking (2026-11-22 short test: usable)
- [x] Enable hibernation (2026-11-22, Kevin approved the admin prompt; Fast Startup off)
- [x] Timed wake from hibernation, short test (2026-11-22, 87 s, worked)
- [x] Verify a keep-awake request stops Windows re-sleeping after a timed wake (2026-11-22: re-hibernated after ~2 min without it; with it, 6 min clean)
- [ ] Overnight multi-hour timed wake (Vigilante repo)
- [ ] OCC / Computrabajo apply flows: captcha? account?

### Phase 1 — Rove side
- [x] Review lists: skipped vacancies, pending questions (2026-11-22)
- [x] Kill switch + settings (enabled, skip_next_run, pause_until, weekly_cap_pct) in API and dashboard (2026-11-22)
- [~] Answer-a-question flow done (`learned_answers.jsonl`, `vacancies_to_retry`); the `applicant_answers.toml` loader belongs to the runner (Phase 2)
- [x] Tests (fixtures, no live AI): 72 new, suite 493 green

### Phase 2 — PC runner
- [x] Wrapper: preflight (switch, quota), batches, per-vacancy progress, summary, hibernate (code + tests with fakes, 2026-11-22; `--dry-run` checked live)
- [~] Playbook prompt written (`prompt.py`, 11 rules + JSON contract); not yet run live: that is the supervised batch
- [x] Windows scheduled task `NocturnoRove`, 3:00 a. m., wake to run (registered 2026-11-22; has not fired yet)
- [x] Vigilante rule: hibernate instead of shutdown when the nightly switch is on and a wake is due; runner counts as working (14 scenarios green)

### Phase 3 — Rollout
- [x] Dry run (no submit): `--dry-run` against the real Rove (2026-11-22)
- [x] Supervised real run with Kevin present (2026-11-22: 2 sent, 4 skipped; see CHARTER)
- [x] First supervised runner batch, 3 vacancies (2026-11-22): 0 sent, 2 dismissed, 1 question; ~4 min; window 42 -> 43 %. Phone summary arrived and no tabs were left open (Kevin confirmed). The `applied` path is not yet proven live.
- [ ] First unattended night; read the summary together (2026-11-22/23 attempt: the run did NOT happen, the PC never woke; see CHARTER "First night")

### Phase 4 — Verify & close
- [ ] `pytest` green
- [ ] Update ROADMAP status + total time
- [ ] Sync Notion (Rove page, Vigilante page) and the Vigilante repo docs
- [ ] Write session notes below
- [ ] Commit to git (CLAUDE.md §10) — one commit, clear message

## Time log
| Session date | Phase | Elapsed | Notes |
|--------------|-------|---------|-------|
| 2026-11-22 | Planning + read-only spikes | tbd | Plan agreed with Kevin; nothing built |
| 2026-11-22 | Phase 2 A+B — runner code (night) | ~1 h 30 min (estimate, not timed live) | selector, outcomes, quota, prompt, runner, pc ports, 59 tests; live dry run OK |
| 2026-11-22 | Phase 1 — Rove side (evening) | ~1 h 15 min (estimate, not timed live) | stores, routes, dashboard panel, 72 tests; not deployed |

**Total project time:** _tbd_

## Session notes
2026-11-22: planning only. Charter written, three read-only spikes done (quota read,
powercfg, CV comparison). Nothing was submitted, installed or changed on the PC.
Later the same day Kevin approved his answers (`data/applicant_answers.toml`, created locally,
gitignored) and decided the Workday question: trial for a few days, then he creates accounts by
hand if there are many. Employment-status questions stay with Kevin, never answered by Claude.

2026-11-22 (night): Phase 1 built (stores, routes, dashboard panel, 72 tests) and deployed to the VM with
Kevin's go; verified over Tailscale. Next: Phase 2, the PC-side runner.

**Paused 2026-11-27** until the PC can be powered on by hardware (see CHARTER status).

2026-11-28: the PC can now be powered on with a Fingerbot (Vigilante repo). The runner no longer hibernates while
Kevin is working through Claude (a conversation in the last 15 min, its own batches excluded, or a command running).
Still paused until the wake-by-finger chain is tested end to end.

2026-11-28 (midday): the wake-by-finger rehearsal passed end to end (see CHARTER status). Phone notices now go through the
Vigilante's single notice script. Still paused: going live needs the owner's go.

2026-11-28 (evening), before going live, with the owner's go (nothing submitted, switch and task still off):
- Quota: the usage endpoint answered 429 with a ~50 min wait, so the run would not have happened. A persistent rate limit
  now gives a small night (`limited_quota_max` = 3, no further reads); any other read failure still fails closed.
- Selection quality: each batch now reads the full posting and skips only what it clearly cannot be (rules 12-13, profile
  without contact data in the prompt); in doubt it applies. Those go to the skipped list as "other" with the reason, so
  the VM needs no redeploy.
- Home Assistant automation for 2:55 a. m. created in the Vigilante repo (`--solo-nocturno`), left disabled.
- Pending: supervised real run (1-3 applications), then enable the automation, `NocturnoRove` (with `--max 3` the first
  night) and the switch.

2026-11-28 5:46 p. m., supervised runner test with the owner's go (max 3, switch on only for the run, one company left out):
1 sent (OCC, confirmation "Postulación exitosa.", first time the `applied` path ran live), 1 dismissed (offer gone, 404),
1 pending: Computrabajo redirects "Postularme" to `candidato.mx.computrabajo.com`, a domain the Chrome extension has no
permission for, so the owner must grant it before any unattended night. Quota window 17 -> 19 %, weekly 22 %. Switch off
afterwards. Which CV the OCC profile attached was not shown.

2026-11-28, owner's new answering policy (CHARTER rule 11): facts file `data/applicant_facts.md` (local), rules 4-5 of the
prompt rewritten, every sent answer logged in the progress file. The old learned answer on the VM was superseded (backup
`~/learned_answers.bak-20261128.jsonl` there). Next: test Indeed on its own before adding it as a source.

2026-11-28, evening: the owner's CVs were updated (new ES/EN files in the `nuevo` subfolder of his CV folder; originals
kept). The new Spanish PDF is the attached/default CV on both job boards and the city was corrected there; the experience
sections of the profiles are deliberately left as they were (owner's choice, do not edit them).

2026-11-28, 6:25 p. m.: **live, with the owner's go.** Enabled: the Home Assistant 2:55 a. m. wake automation, the Windows
task `NocturnoRove` (3:00 a. m., `--max 15`, the owner's choice) and the Rove switch. First unattended night: 2026-11-29.
Work answers updated (local files only); the facts file now replaces `current_role` from the profile in the prompt.
A 15-vacancy dry run selected 4 batches. Review the phone summary and the progress log in the morning.

2026-11-28, 7:04 p. m.: Indeed added (CHARTER rule 12). Supervised trial with the owner's go: 1 application sent and
confirmed, the English CV attached to an English posting, 2 screening answers truthful, no captcha, 44 turns, window
56 -> 58 %. Side effect to know: the file attached last stays as the preselected one on Indeed. Sessions of 2 so the turn
limit cannot swallow a report. On by default for tonight (`--indeed 5`, on top of the 15 from the inbox).

2026-11-28, evening: "Enviadas" list in the Corrida nocturna panel (`/nightly/sent`, `nightly/sent.py`): every confirmed
application, Indeed included, with the answers sent. Deployed to the VM the same evening; that day's three sent were
backfilled from the progress logs.

2026-11-29, first unattended night: **worked end to end** (wake 2:55, run 3:00-3:16, summary, hibernate). Inbox: 6 sent,
6 not qualified, 2 dismissed, 1 for the owner. Indeed: 0 sent; 3 left `pending` (two required accepting terms, one asked
the degree status), invisible to the owner and bound to be retried, with draft tabs left open. Fixed: required consents go
to the skipped list, unknown data becomes a question, drafts are force-closed, and Indeed is told what was already sent on
any portal.

2026-11-29: volume raised by the owner after the first night: `NocturnoRove` runs `--max 60 --indeed 20` and Indeed searches
seven more queries. Measured then: the inbox had only 2 eligible vacancies left (supply, not quota, is the limit there);
about 2 % of a 5 h window per Indeed application (estimate). Not done: a second window per night, and the remote boards in
the inbox (weremoto, himalayas, remotojob, wwr, remoteok, ~125 postings) that the runner does not apply to yet.

