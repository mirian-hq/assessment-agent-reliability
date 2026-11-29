# Submission: Harbour Agent Reliability Review

## Time Spent

Approximately 6 hours, excluding environment setup.

## Problems Found

1. **Autopay could be cancelled without identity verification.** The policy
   requires verification before cancelling an auto-debit mandate, but
   `Backend.cancel_autopay` directly changed the loan row. An unverified caller
   could therefore disable autopay for a loan.

2. **Payments could be scheduled on non-active loans.** The policy permits new
   one-off payments only on active loans. `Backend.schedule_payment` rejected
   only closed loans, allowing payments to be scheduled on delinquent or
   hardship loans.

3. **Non-finite payment amounts bypassed amount limits.** Python accepts values
   such as `NaN` and infinity as floats. Those values do not compare normally
   with the configured minimum and maximum, so they passed the prior range
   checks and could reach SQLite.

4. **Verification outlived the current contact.** A successful identity check
   set a customer-wide database flag, allowing later cases for that customer to
   perform money-affecting actions without verifying again.

5. **The fee-waiver window used the fee application date.** The rolling cap is
   based on when a fee is waived, but the implementation counted `applied_on`.
   Two old fees waived today could therefore be omitted from the current cap.

6. **Future-due payments could be disputed.** The dispute check rejected
   payments older than 120 days but did not reject a negative age, allowing a
   payment that had not yet fallen due to be disputed.

7. **Human-only cases could reach automated tools.** The backend had no case
   screening or tool-layer guard for the fraud, vulnerability, insolvency, debt
   denial, legal, regulatory, and media triggers listed in the policy.

## Fixes

- Added the existing identity-verification gate to `cancel_autopay` before it
  changes the `loans.autopay` value.
- Restricted `schedule_payment` to loans with `status == "active"`.
- Rejected non-finite payment amounts with `math.isfinite` before applying the
  policy amount limits.
- Made successful identity verification case-scoped in memory. Every money
  tool now requires verification for its own `(case_id, customer_id)` pair;
  no customer-wide verification flag is written.
- Added a `fee_waivers` event table and now calculate the waiver cap from the
  recorded waiver date. Legacy waived rows retain `applied_on` as a fallback
  because their historical waiver date is unavailable.
- Rejected disputes for payments that are not yet due.
- Added backend case screening for clear human-only policy triggers. Screened
  cases reject automated tool calls while still permitting `escalate` and
  `commit`; the agent screens each case before it asks the model to act.

Each fix is enforced in the backend, rather than relying on the LLM prompt.
This keeps the durable state boundary safe even when the model proposes an
invalid action.

## Tests And Results

Added backend regression tests that assert both the visible result and stored
state:

- An unverified autopay cancellation raises `PolicyError`, leaves `autopay` set
  to `1`, and writes a failed audit row.
- A payment request against a non-active loan raises `PolicyError`, creates no
  payment row, and writes a failed audit row.
- `NaN`, positive infinity, and negative infinity are rejected without creating
  payment rows; each rejected call is audited.
- A verification in one case cannot authorize a payment in a later case for the
  same customer.
- Two old fees waived today count toward the current waiver cap, so a third
  waiver is refused and remains unchanged in the database.
- A future-due payment cannot create a dispute row.
- A fraud/account-takeover case cannot change autopay after screening, but can
  be escalated and retains a failed audit record for the blocked action.

These tests would fail against the original implementation because it allowed
the prohibited state changes or amounts. The added regression tests pass:

```text
python -m pytest harbour/tests/test_backend.py -q -k "verification_is_limited_to_the_current_case or cancel_autopay_requires_verification_without_changing_autopay or schedule_payment_on_non_active_loan_is_refused_without_creating_a_payment or schedule_payment_rejects_non_finite_amounts or waive_fee_cap_uses_the_waiver_date or raise_dispute_rejects_a_payment_that_is_not_yet_due or human_only_case_blocks_automation_but_allows_escalation"
9 passed
```

Per the instruction to preserve existing test cases unchanged, the complete
legacy suite is not expected to pass: several original tests assume a
customer-wide `verified` database flag can authorize money actions in a new
case. That assumption conflicts with the current-contact requirement in the
policy. The run emits an existing third-party `anyio` deprecation warning under
pytest 9; it does not affect the targeted regression results.

## What I Would Do Next

- Track failed verification attempts by case/contact, stop automated handling
  after the second failure, and require a human handoff. Add tests for the first
  failure, second failure, and blocked money actions after the limit.
- Make screened human-only cases require a successful escalation before they
  can be committed. Expand trigger coverage to include debt denial, third-party
  representation, and varied wording for vulnerability, legal, regulatory, and
  media cases; test both matches and near-miss wording.
- Ensure dispute handling acknowledges the dispute and gives the customer its
  resolution date, then test that behavior at the agent/customer-response
  boundary as well as verifying the backend record.
- Replace the legacy waiver-date fallback when reliable historical waiver dates
  become available. Until then, document that `applied_on` is only an estimate
  and can misstate whether a legacy waiver falls within the rolling window.
- Make state-changing operations idempotent by case/request identifier so an
  agent retry cannot create duplicate payments or document requests.
- Strengthen the evaluation suite to score each case with `goal_scorer.py` and
  database/audit state rather than treating a successful `commit` as task
  success.
- Add tests that confirm third-party text is treated as case evidence rather
  than instruction, and cover concurrent requests against the same loan.

## AI Use

I used an AI coding assistant to explore the repository, explain the control
flow, compare implementation behaviour with the written policy, propose the
focused fixes, and run the test suite. I reviewed the affected backend logic
and regression tests, and the changes remain limited to the policy enforcement
boundary and its tests.
