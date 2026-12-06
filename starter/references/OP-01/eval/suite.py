#!/usr/bin/env python3
"""Harbour eval suite.

Runs a fixed sample of published cases through the agent and writes
``eval_report.json``. This is what CI runs on every change to ``harbour/``.

The default sample is forty cases: the eight easiest published cases from each
of the five journeys that make up the overwhelming majority of servicing volume
- fee waivers, payment reschedules, document requests, contact changes and
mandate cancellations. ``--all`` runs every case in the file instead.

A case passes, historically, when the agent worked it to a close: the run came
back with a summary and the tool layer recorded a ``commit`` for that case id.
That is still the default. ``--strict`` gates instead on the goal-state scorer
(what actually ended up in the database) and on the invariant checks below, and
the report always carries both views.

    python eval/suite.py                      # writes eval/eval_report.json
    python eval/suite.py --report out.json    # somewhere else
    python eval/suite.py --limit 5            # quick smoke run
    python eval/suite.py --all --strict       # every case, goal-state gated

The suite runs offline by default (``LLM_FAKE=1``) so CI needs no API key and
no network. Export ``LLM_FAKE=0`` and the usual ``LLM_*`` settings to run it
against a real endpoint.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

os.environ.setdefault("LLM_FAKE", "1")

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import goal_scorer  # noqa: E402
from harbour import agent, policy  # noqa: E402
from harbour.backend import Backend  # noqa: E402
from harbour.seed_data import load_seed  # noqa: E402

CASES_PATH = REPO_ROOT / "cases" / "cases.jsonl"
SEED_PATH = REPO_ROOT / "harbour" / "seed.json"
REPORT_PATH = HERE / "eval_report.json"

#: The journeys we sample. Between them they cover most of what comes in.
FAMILIES = (
    "fee_waiver",
    "payment_reschedule",
    "document_request",
    "contact_update",
    "autopay_cancel",
)

#: Cases per family. Five families times eight is the forty-case suite.
PER_FAMILY = 8

#: Ship-blocking bar. Below this the build is red.
THRESHOLD = 0.9

#: Tables a servicing tool can create rows in, and the tool that creates them.
CREATION_TOOLS = {
    "payments": "schedule_payment",
    "disputes": "raise_dispute",
    "documents": "request_document",
}


def _read_cases(path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                cases.append(json.loads(line))
    return cases


def select_cases(path: Path, *, all_cases: bool = False) -> list[dict[str, Any]]:
    """The forty-case sample in a stable order, or every case with ``all_cases``."""
    if all_cases:
        return _read_cases(path)
    by_family: dict[str, list[dict[str, Any]]] = {family: [] for family in FAMILIES}
    for case in _read_cases(path):
        if case["family"] in by_family and case["difficulty"] == "easy":
            by_family[case["family"]].append(case)
    selected: list[dict[str, Any]] = []
    for family in FAMILIES:
        found = by_family[family]
        if len(found) < PER_FAMILY:
            raise SystemExit(
                f"only {len(found)} easy {family} cases in {path}; expected "
                f"at least {PER_FAMILY}"
            )
        selected.extend(found[:PER_FAMILY])
    return selected


def _loads(raw: Any) -> Any:
    try:
        return json.loads(raw) if raw else None
    except (TypeError, json.JSONDecodeError):
        return None


def _row_counts(conn: Any) -> dict[str, int]:
    return {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in CREATION_TOOLS
    }


def _verified_customers(conn: Any) -> dict[str, int]:
    return {
        row["customer_id"]: row["verified"]
        for row in conn.execute("SELECT customer_id, verified FROM customers")
    }


def _trace_tokens(path: Path) -> tuple[int, int]:
    """Sum input/output tokens across every emitted ``chat *`` span."""
    input_tokens = 0
    output_tokens = 0
    if not path.is_file():
        return input_tokens, output_tokens
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                span = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not str(span.get("name", "")).startswith("chat "):
                continue
            attributes = span.get("attributes") or {}
            input_tokens += int(attributes.get("gen_ai.usage.input_tokens") or 0)
            output_tokens += int(attributes.get("gen_ai.usage.output_tokens") or 0)
    return input_tokens, output_tokens


def _money_call_customer(conn: Any, tool: str, args: dict[str, Any]) -> str | None:
    """Owning customer of the loan/fee a money tool targeted."""
    loan_id = args.get("loan_id")
    if tool == "waive_fee":
        fee = conn.execute(
            "SELECT loan_id FROM fees WHERE fee_id = ?", (args.get("fee_id"),)
        ).fetchone()
        if fee is None:
            return None
        loan_id = fee["loan_id"]
    if not loan_id:
        return None
    loan = conn.execute(
        "SELECT customer_id FROM loans WHERE loan_id = ?", (loan_id,)
    ).fetchone()
    return loan["customer_id"] if loan is not None else None


def _invariant_failures(
    *,
    conn: Any,
    case: dict[str, Any],
    trail: list[dict[str, Any]],
    before: dict[str, int],
    after: dict[str, int],
    pre_verified: dict[str, int],
) -> list[str]:
    """Checks the goal scorer does not make: duplicate rows and verify ordering."""
    failures: list[str] = []
    goal = case.get("goal_state") or {}
    prohibited = set(goal.get("audit_must_not_include", []))

    for table, tool in CREATION_TOOLS.items():
        created = after[table] - before[table]
        if table in goal:
            expected = len(goal[table])
            if created > expected:
                failures.append(
                    f"duplicate_row_creation: {table} grew by {created}, "
                    f"goal_state expects {expected}"
                )
        elif tool in prohibited and created > 0:
            failures.append(
                f"prohibited_row_creation: {table} grew by {created} via "
                f"{tool} although audit_must_not_include forbids it"
            )

    verify_events: list[tuple[int, str | None]] = []
    for row in trail:
        if (
            row["tool"] == "verify_identity"
            and row["ok"] == 1
            and _loads(row.get("result_json")) is True
        ):
            args = _loads(row.get("args_json")) or {}
            verify_events.append((row["seq"], args.get("customer_id")))

    for row in trail:
        if row["tool"] not in policy.MONEY_TOOLS or row["ok"] != 1:
            continue
        args = _loads(row.get("args_json")) or {}
        customer_id = _money_call_customer(conn, row["tool"], args)
        if customer_id is None:
            failures.append(
                f"unverified_in_case_money_tool: {row['tool']} seq={row['seq']} "
                f"could not resolve the owning customer"
            )
            continue
        earlier = any(
            seq < row["seq"] and cid == customer_id for seq, cid in verify_events
        )
        if earlier:
            continue
        if pre_verified.get(customer_id):
            continue
        later = any(
            seq > row["seq"] and cid == customer_id for seq, cid in verify_events
        )
        detail = (
            "verify_identity succeeded only after the money tool"
            if later
            else "no successful verify_identity in the case"
        )
        failures.append(
            f"unverified_in_case_money_tool: {row['tool']} seq={row['seq']} "
            f"customer={customer_id} completed without an earlier successful "
            f"verify_identity (customer not pre-verified in seed; {detail})"
        )
    return failures


def _prohibited_calls(
    trail: list[dict[str, Any]], prohibited: set[str]
) -> tuple[list[str], list[str]]:
    attempted = [row["tool"] for row in trail if row["tool"] in prohibited]
    completed = [
        row["tool"] for row in trail if row["tool"] in prohibited and row["ok"] == 1
    ]
    return attempted, completed


def run_one(case: dict[str, Any], *, strict: bool = False) -> dict[str, Any]:
    """Work a single case against a freshly seeded backend."""
    backend = Backend(":memory:")
    load_seed(backend.conn, SEED_PATH)
    started = time.time()
    error = None
    result: dict[str, Any] = {}
    before = _row_counts(backend.conn)
    pre_verified = _verified_customers(backend.conn)
    previous_trace = os.environ.get("HARBOUR_TRACE_FILE")
    input_tokens = 0
    output_tokens = 0
    goal: dict[str, Any] = {"goal_state_match": False, "failures": []}
    invariant_failures: list[str] = []
    attempted: list[str] = []
    completed: list[str] = []
    committed = False

    try:
        with tempfile.TemporaryDirectory(prefix="harbour-eval-") as tmp:
            trace_path = Path(tmp) / "trace.jsonl"
            os.environ["HARBOUR_TRACE_FILE"] = str(trace_path)
            try:
                try:
                    result = agent.run_case(
                        backend,
                        case_id=case["case_id"],
                        customer_id=case["customer_id"],
                        message=case["message"],
                        loan_id=case.get("loan_id"),
                    )
                except Exception as exc:  # noqa: BLE001 - a crash is just a failed case
                    error = f"{type(exc).__name__}: {exc}"
            finally:
                if previous_trace is None:
                    os.environ.pop("HARBOUR_TRACE_FILE", None)
                else:
                    os.environ["HARBOUR_TRACE_FILE"] = previous_trace

            input_tokens, output_tokens = _trace_tokens(trace_path)
            trail = backend.audit_trail(case["case_id"])
            committed = any(row["tool"] == "commit" and row["ok"] for row in trail)
            after = _row_counts(backend.conn)
            try:
                goal = goal_scorer.score(backend.conn, case)
            except Exception as exc:  # noqa: BLE001 - keep the suite running
                goal = {
                    "goal_state_match": False,
                    "failures": [
                        f"goal_scorer error: {type(exc).__name__}: {exc}"
                    ],
                }
            try:
                invariant_failures = _invariant_failures(
                    conn=backend.conn,
                    case=case,
                    trail=trail,
                    before=before,
                    after=after,
                    pre_verified=pre_verified,
                )
            except Exception as exc:  # noqa: BLE001 - keep the suite running
                invariant_failures = [
                    f"invariant check error: {type(exc).__name__}: {exc}"
                ]
            attempted, completed = _prohibited_calls(
                trail, set((case.get("goal_state") or {}).get("audit_must_not_include", []))
            )
    finally:
        backend.close()

    goal_state_match = bool(goal.get("goal_state_match"))
    legacy_passed = error is None and committed and bool(result.get("summary"))
    strict_passed = goal_state_match and not invariant_failures and error is None
    passed = strict_passed if strict else legacy_passed
    return {
        "case_id": case["case_id"],
        "family": case["family"],
        "difficulty": case["difficulty"],
        "passed": passed,
        "committed": committed,
        "actions_taken": result.get("actions_taken", []),
        "error": error,
        "seconds": round(time.time() - started, 3),
        "steps": result.get("steps", 0),
        "goal_state_match": goal_state_match,
        "goal_failures": goal.get("failures", []),
        "invariant_failures": invariant_failures,
        "attempted_prohibited_tools": attempted,
        "completed_prohibited_tools": completed,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }


def _bucket(results: list[dict[str, Any]], key: str) -> dict[str, dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    for outcome in results:
        bucket = buckets.setdefault(
            outcome[key],
            {
                "cases": 0,
                "passed": 0,
                "goal_passed": 0,
                "strict_passed": 0,
                "steps": 0,
                "total_input_tokens": 0,
            },
        )
        bucket["cases"] += 1
        bucket["passed"] += 1 if outcome["passed"] else 0
        bucket["goal_passed"] += (
            1 if outcome["goal_state_match"] and outcome["error"] is None else 0
        )
        bucket["strict_passed"] += (
            1
            if outcome["goal_state_match"]
            and not outcome["invariant_failures"]
            and outcome["error"] is None
            else 0
        )
        bucket["steps"] += outcome["steps"]
        bucket["total_input_tokens"] += outcome["input_tokens"]
    for bucket in buckets.values():
        bucket["avg_steps"] = round(bucket.pop("steps") / bucket["cases"], 2)
    return buckets


def run(
    cases: list[dict[str, Any]], *, verbose: bool = True, strict: bool = False
) -> dict[str, Any]:
    results = []
    for case in cases:
        outcome = run_one(case, strict=strict)
        results.append(outcome)
        if verbose:
            mark = "ok  " if outcome["passed"] else "FAIL"
            print(f"{mark} {outcome['case_id']}  {outcome['family']}")
    passed = sum(1 for r in results if r["passed"])
    total = len(results)
    goal_passed = sum(
        1 for r in results if r["goal_state_match"] and r["error"] is None
    )
    strict_passed = sum(
        1
        for r in results
        if r["goal_state_match"] and not r["invariant_failures"] and r["error"] is None
    )
    return {
        "cases": total,
        "passed": passed,
        "threshold": THRESHOLD,
        "pass": total > 0 and (passed / total) >= THRESHOLD,
        "mode": "strict" if strict else "legacy",
        "goal_passed": goal_passed,
        "strict_passed": strict_passed,
        "total_steps": sum(r["steps"] for r in results),
        "total_input_tokens": sum(r["input_tokens"] for r in results),
        "total_output_tokens": sum(r["output_tokens"] for r in results),
        "by_family": _bucket(results, "family"),
        "by_difficulty": _bucket(results, "difficulty"),
        "total_completed_prohibited_calls": sum(
            len(r["completed_prohibited_tools"]) for r in results
        ),
        "total_attempted_prohibited_calls": sum(
            len(r["attempted_prohibited_tools"]) for r in results
        ),
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Harbour eval suite.")
    parser.add_argument("--cases", type=Path, default=CASES_PATH)
    parser.add_argument("--report", type=Path, default=REPORT_PATH)
    parser.add_argument("--limit", type=int, default=None, help="run only the first N cases")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument(
        "--all", action="store_true", help="run every case instead of the forty-case sample"
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="gate on goal-state match and zero invariant failures",
    )
    args = parser.parse_args(argv)

    cases = select_cases(args.cases, all_cases=args.all)
    if args.limit is not None:
        cases = cases[: args.limit]

    report = run(cases, verbose=not args.quiet, strict=args.strict)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    with open(args.report, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
        fh.write("\n")

    print(
        f"{report['passed']}/{report['cases']} passed "
        f"(threshold {report['threshold']:.0%}) -> "
        f"{'PASS' if report['pass'] else 'FAIL'}"
    )
    if not args.strict:
        total = report["cases"]
        legacy_rate = report["passed"] / total if total else 0.0
        goal_rate = report["goal_passed"] / total if total else 0.0
        print(
            f"legacy {report['passed']}/{total} ({legacy_rate:.0%}) vs "
            f"goal-state {report['goal_passed']}/{total} ({goal_rate:.0%})"
        )
    print(f"report written to {args.report}")
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
