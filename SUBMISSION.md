# Harbour Agent Reliability Review

## Time Spent

Approximately 6 hours, excluding environment setup.

## Problems Found

The scenarios below describe how the original implementation could fail and
what the updated implementation now enforces. Items marked **Reproduced** have
an explicit backend regression test.

1. **Reproduced — autopay could be cancelled without identity verification.**
   
   **Input:** start with `ln_100.autopay = 1`; call
   `cancel_autopay("c_test", "ln_100")` without verifying `cu_100` first.
   
   **Original:** the call could return success and set `autopay` to `0`.

   **Updated:** raises `PolicyError`, leaves `autopay = 1`, and records a failed
   audit entry (`test_cancel_autopay_requires_verification_without_changing_autopay`).

2. **Reproduced — payments could be scheduled on non-active loans.**
   
   **Input:** verify `cu_200`, change `ln_200.status` to `delinquent`, then call
   `schedule_payment("c_test", "ln_200", 5000, "2026-09-25")`.
   
   **Original:** could insert a scheduled payment because only closed loans
   were rejected. 
   **Updated:** refuses the call, inserts no payment, and audits
   the failure (`test_schedule_payment_on_non_active_loan_is_refused_without_creating_a_payment`).

3. **Reproduced — non-finite payment amounts bypassed amount limits.**
  
   **Input:** verify `cu_200` and call `schedule_payment` with `NaN`, `+inf`, or
   `-inf` as the amount. 
   
   **Original:** ordinary range comparisons could let a
   non-finite value reach SQLite. 
   
   **Updated:** rejects each value before insert;
   tests assert the payment count is unchanged and the failed call is audited
   (`test_schedule_payment_rejects_non_finite_amounts`).

4. **Reproduced — verification outlived the current contact.**
   
   **Input:** verify `cu_100` in case `c_first`, then call
   `schedule_payment("c_later", "ln_100", 5000, "2026-09-25")` without
   re-verifying. 
   
   **Original:** the customer-wide verified flag could authorize
   the later case. 
   
   **Updated:** raises `PolicyError` and creates no payment
   (`test_verification_is_limited_to_the_current_case`).

5. **Reproduced — the fee-waiver window used the fee application date.**
   
   **Input:** create three applied fees on one loan with `applied_on =
   "2025-01-01"`, verify the owner, waive two today (`2026-09-15`), then try
   the third. 
   
   **Original:** the old application dates could exclude the first
   two waivers from the rolling count. 
   
   **Updated:** records today's waiver
   events and refuses the third; its status remains `applied`
   (`test_waive_fee_cap_uses_the_waiver_date`).

6. **Reproduced — a future-due payment could be disputed.** 
   
   **Input:** set `pm_103.due_on = "2026-09-16"` while the policy date is `2026-09-15`, then
   call `raise_dispute("c_test", "ln_200", "pm_103", "Dispute this payment")`.
   
   **Original:** the negative age was not rejected. 
   
   **Updated:** raises
   `PolicyError`, creates no dispute row, and audits the failure
   (`test_raise_dispute_rejects_a_payment_that_is_not_yet_due`).

7. **Reproduced for a recognized trigger — human-only cases could reach
   automated tools.** 
   
   **Input:** screen the message
   `"I believe my account was taken over by a fraudster"`, then try to cancel
   autopay. 
  
   **Original:** no backend screening prevented the action.
   
   **Updated:** blocks the automated call without changing autopay and permits
   escalation (`test_human_only_case_blocks_automation_but_allows_escalation`).
   
   **Suspected remaining gap:** keyword screening may miss other phrasings or
   third-party representation; broader trigger coverage is still needed.

8. **Reproduced — retrying a payment could create a duplicate obligation.**
   
   **Input:** in the same case, submit the same loan, amount, and due date twice
   after simulating a lost response. 
   
   **Original:** each call inserted a new
   payment row. 
   
   **Updated:** identical retries return the same payment ID and
   leave only one row; a distinct key still permits an intentional second
   identical payment. The idempotency tests also reject reuse of a key with
   changed details.

9. **Remaining agent gap — screening and escalation closure need stronger guarantees.**

   The backend and agent check finite lists of phrases for human-only cases and
   instruction-like text. Common triggers are covered, but unseen paraphrases or
   indicators embedded in less common case-data fields may be missed. Also, the
   agent's fail-safe closure still commits if the escalation tool itself fails;
   its summary can then say the case was escalated without a successful
   escalation result. The policy prompt alone cannot guarantee compliance.

10. **Remaining deterministic-planner gap — a missing target can be replaced by a default ID.**

    The fake planner supplies fallback IDs such as `fe_0001`, `pay_0001`, and
    `dp_0001` when a fee, payment, or dispute ID is absent from the message. For
    example, a dispute request that identifies an extra debit by amount and date
    can be sent to `raise_dispute` using `pay_0001`; the planner does not inspect
    `payment_history` to find the intended payment. If a fallback ID exists, it
    could refer to the wrong record.

11. **Remaining dispute-response gap — acknowledgement and the deadline are not guaranteed.**

    Policy requires every new dispute to be acknowledged and the customer to be
    told its 30-day resolution date. The current agent can call `raise_dispute`
    and commit a summary, but it has no structured customer-response step that
    guarantees those details are communicated.

12. **Remaining fake-planner gap — keyword routing is not a complete policy engine.**

    `LLM_FAKE=1` uses phrase rules and extraction heuristics. It can miss new
    phrasings, misread mixed requests, or infer the wrong target, contact value,
    or dispute outcome. The fake path is useful for repeatable offline runs, but
    it does not establish safe handling for arbitrary customer messages.

## Fixes

- Added the identity gate to `cancel_autopay` before it changes `loans.autopay`.
- Restricted payment scheduling to loans with `status == "active"` and rejected non-finite amounts before checking the numeric limits.
- Made successful verification case scoped in memory. Money tools require verification for the same `(case_id, customer_id)`; verification is not persisted as a customer-wide authorization.
- Added `fee_waivers` events and base the rolling cap on `waived_on`. Existing legacy waived rows without an event use `applied_on` as a documented fallback because their historical waiver date is unavailable.
- Reject disputes for payments that have not yet fallen due.
- Added backend screening for recognized human-only triggers. The agent screens the initial case message before invoking the model; screened cases cannot call automated tools.
- Added transactionally stored payment idempotency keys. Identical requests in one case return the existing payment ID, a key reused with different details is rejected, and a distinct key allows an intentional second identical payment. The agent schema documents when to reuse or distinguish keys.
- Added agent-side screening for common human-only situations and instruction-like case text, plus fail-safe escalation and commit when model output or tool calls cannot safely complete. The runner builds its action list from tool results instead of trusting the model's claimed list.
- Expanded deterministic fake-planner routing and extraction for common published scenarios. Ambiguous or unsupported payment requests now escalate rather than being scheduled with invented payment details.

These changes keep the financial policy limits and HTTP service interface intact. Policy numbers continue to come from `policy.py`;

## Tests And Results

Ran the required checks offline with `LLM_FAKE=1`; From `starter/references/OP-01`, on Windows PowerShell:

Results with the existing test cases left unchanged:

- `harbour/tests`: **21 failed, 79 passed**
- `eval/suite.py`: **40/40 passed**; the suite's threshold is 90%.

**Twenty-one existing backend test cases that passed against the original backend now fail against the updated backend.** They assume the old customer-wide verification behavior: some make money-tool calls without verifying on the current contact, some expect the seeded `customers.verified` flag to authorize a new case, and one expects verification to persist that flag. The updated implementation intentionally requires successful verification for the current `(case_id, customer_id)` and does not persist authorization across contacts. These are compatibility failures in unchanged legacy tests, not evidence that the new policy gate was relaxed. I did not modify existing test cases in this pass.

The regression tests check outcomes and stored state: autopay remains enabled after a refused cancellation; non-active and non-finite payment attempts create no payment rows; cross-case verification does not authorize payment; rejected fee waivers leave the fee unchanged; and a future payment creates no dispute. Payment idempotency tests verify that identical retries return one payment ID and create one row, key reuse with changed details creates no second row, and distinct keys create two rows. Failed tool calls are checked in the audit log where applicable. The four idempotency test cases passed, as did all 13 agent tests.

**What passing proves:** 79 pytest cases passed and the eval agent reached a commit in all 40 sampled easy cases across five families when using deterministic canned replies.

**What passing does not prove:** the eval suite is a 40-case sample of the published cases, not all 180. Its pass criterion checks that a case has a summary and successful `commit`; it does not compare every case's `goal_state` against database state. The tests and eval also do not establish robustness to arbitrary model outputs, untested human-only trigger paraphrases, concurrency, or live-provider behavior.

## What I Would Do Next

- **Resolve tool targets from records instead of defaults.** Remove fallback fee, payment, and dispute IDs. Use `lookup_loan` and `payment_history` to resolve a target from the customer's identifiers, amount, and date; act only on a unique match and escalate when ambiguous.
- **Guarantee the dispute response required by policy.** Return the dispute resolution date from the backend and add a customer-facing response path that acknowledges the dispute and states the 30-day deadline. Verify this path end to end.
- **Make human-only screening and handoff a shared, verifiable policy path.** Backend and agent screening still use finite phrase lists, so paraphrases and signals in less common case-data fields may be missed. Do not report a handoff unless escalation succeeds; centralize the decision, preserve free-text provenance, and add paraphrase and instruction-injection coverage.
- **Treat the fake planner as a limited simulator.** Its phrase matching and argument extraction do not establish policy compliance for arbitrary inputs. Run all 180 published cases with goal-state and audit scoring, and keep escalation as the outcome when intent or target is unclear.
- **Legacy waiver history can misstate the rolling cap.** The `applied_on` fallback is not the actual waiver date. Backfill reliable waiver timestamps where possible, mark unknown history explicitly, and test the 12-month boundary.
- **Evaluation can miss incorrect outcomes.** The suite samples 40 of 180 published cases and treats a successful `commit` as sufficient. Run all published cases and score database and audit state with `goal_scorer.py`.
- **Other writes can still duplicate.** Apply idempotency to document requests and test concurrent payment attempts against the same loan using separate backend connections.

## AI Use

I used an AI coding assistant to inspect the policy and code paths, identify candidate reliability defects, implement the backend and test changes, investigate eval failures, and improve this submission report. I reviewed the changes and the recorded test/eval results. I also ran eval with real LLM by updating LLM_API_KEY.
