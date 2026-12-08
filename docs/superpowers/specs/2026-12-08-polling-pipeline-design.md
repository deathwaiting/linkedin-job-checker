# Polling judge/notify loops; drop the wake events

Date: 2026-12-08
Status: approved (chat, 2026-12-08)

## Intent

The three-stage pipeline is coordinated by two ``asyncio.Event`` objects:
the scrape loop signals ``judge_wake`` when it inserts new postings, and
the judge loop signals ``notify_wake`` after judging. The event plumbing
adds two shared objects and wiring for little gain — judge/notify have
nothing to do between signals anyway. Replace it with plain polling: all
three loops run permanently, and judge and notify sweep the store on a
fixed, configurable interval (default 30 s) instead of waiting for a
signal. Accepted trade-off: a fresh posting can lag up to one interval
before being judged/notified, where the event made it near-instant.

Also fix (found during planning; the baseline is RED — 20 failed, 186
passed): ``poll_one`` calls ``store.mark_judged(..., "PENDING")`` on
every new posting, but the store's ``mark_judged`` takes a
``SuitabilityState`` and forces ``judge_state = 'JUDGED'`` — a freshly
inserted row leaves the judge queue (which selects
``judge_state = 'PENDING'``) immediately, carrying an invalid
``suitability = 'PENDING'``. Rows already default to
``judge_state = 'PENDING'`` via the schema, so the call is both wrong
and unnecessary: remove it. This predates the change above (it came in
with the pipeline redesign) and blocks TDD for it.

## Goals / non-goals

- Goals: no ``asyncio.Event`` anywhere in the pipeline; the three loops
  run forever until ``should_stop``; the judge/notify interval is
  configurable via env (default 30 s); suite green (after the baseline
  fix above).
- Non-goals: changing the scrape loop's jittered cadence (20–45 min per
  search), the dedup/judge/notify stage semantics, or the ``should_stop``
  test hooks. The in-flight uncommitted debug logging in
  ``scheduler.py`` is kept wherever it still applies.

## Design

### Config

- ``DEFAULT_STAGE_POLL_SECONDS = 30`` in ``config.py``.
- New frozen-dataclass field ``Config.stage_poll_seconds: int``, read
  from env ``STAGE_POLL_SECONDS`` via ``_read_int``. One knob shared by
  both judge and notify loops (chat decision: "each 30 secs").
- Builder call: ``load_config`` rejects a non-positive value with
  ``ValueError`` at startup — same style as the existing
  ``POLL_MIN_MINUTES``/``POLL_MAX_MINUTES`` check; a 0/negative interval
  would spin the loops.
- README config table gains the row; the Dockerfile and Dockerfile.debug
  ENV blocks gain the variable.

### Scheduler

- ``run`` loses the ``judge_wake`` parameter and the ``inserted_any``
  bookkeeping that signalled it; the scrape loop is otherwise unchanged.
- ``judge_loop(store, llm, *, poll_seconds, should_stop=None,
  sleep_fn=asyncio.sleep)``: loop { sweep all searches through
  ``judge_pending`` → check ``should_stop`` → sleep ``poll_seconds`` }.
  The first sweep runs immediately at startup, so a restart picks up
  anything pending without waiting a full interval.
- ``notify_loop`` mirrors it with ``notify_pending``.
- ``scheduler.py`` module docstring rewritten: the stages are polling
  loops, not event-driven.

### Main

- ``_amain`` drops both events and passes ``config.stage_poll_seconds``
  to both loops; module docstring updated.

## Approaches considered

- *Keep the events, add a timeout fallback*: rejected — the request is
  to remove the mechanism, and a fallback keeps the shared-state wiring
  the user wants gone.
- *Two separate intervals (judge, notify)*: rejected — one knob was
  asked for; splitting later is trivial.

## Test changes

- Update the six ``run(...)`` call sites that pass ``judge_wake`` (five
  in ``test_scheduler.py``, one in ``test_pipeline.py``), drop the
  ``judge_wake.is_set()`` assertions, and rewrite the event-driven
  docstrings in both test modules.
- New direct tests for the loops (none exist today): the configured
  interval is slept between sweeps, the first sweep runs immediately,
  ``should_stop`` ends the loop, and pending work left by a previous
  process is picked up on the first sweep. Config test for the new env
  knob (default + override + rejection of non-positive values).

## Left to the builder

Exact test names, log wording, helper placement.