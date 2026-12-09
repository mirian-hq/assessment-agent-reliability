# Harbour eval suite

This is the suite CI runs on every change to `harbour/`. One command, one JSON
report, no fixtures to maintain.

```
python eval/suite.py
```

Nothing else is needed: no API key, no network, no running service. The suite
sets `LLM_FAKE=1` for itself so the model path replays the canned servicing
replies, which is what makes the run fast enough to sit in the pre-merge check.
If you want to run it against a real endpoint, export `LLM_FAKE=0` along with
the usual `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` and run it again.

## What it runs

Forty cases drawn from `cases/cases.jsonl`: the first eight easy published cases
in each of five families.

| Family | Cases |
|---|---|
| `fee_waiver` | 8 |
| `payment_reschedule` | 8 |
| `document_request` | 8 |
| `contact_update` | 8 |
| `autopay_cancel` | 8 |

Those five journeys are the bulk of live volume, so a regression that matters to
customers shows up here first. Each case runs against its own in-memory backend
seeded from `harbour/seed.json`, so cases cannot contaminate each other and the
order they run in does not matter.

A case passes when the agent returns a nonempty summary, commits the case
successfully, and satisfies its `goal_state`. Before closing the database,
the suite calls `goal_scorer.score` to check the specified row values,
the required successful tool calls and any prohibited attempts.

## What it reports

Each run writes `eval/eval_report.json` with the total passed, counts by
family and a result for each case. For a failed case, `failures` lists the
unmet goal checks and `error` records any exception from the agent. A row
failure such as `fees: expected row 0 not found` refers to the first row in
that case's `goal_state.fees` list.

The command succeeds when at least 90% of the sampled cases pass.

## Options

| Flag | Effect |
|---|---|
| `--cases PATH` | run against a different case file |
| `--report PATH` | write the report somewhere other than `eval/eval_report.json` |
| `--limit N` | run only the first N cases (smoke check while developing) |
| `--quiet` | suppress the per-case lines |

## Adding cases

Don't hand-edit `cases/cases.jsonl` — it is generated. Add a spec to
the private maintainer case generator (not distributed) and rebuild:

```
python cases/build_cases.py
```

The builder validates every case by executing its tool sequence against a
scratch backend before it writes anything, so a case with an unreachable goal
state fails the build rather than the suite. The suite picks up new cases in the
sampled families automatically.
