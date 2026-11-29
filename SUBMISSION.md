# Harbour Agent Reliability Review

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

8. **A retried payment request could create a duplicate obligation.**
   `schedule_payment` always inserted a new row, so retrying the same request
   after a timeout or lost response could schedule and collect a second payment.
   Added payment idempotency keys to return the original payment ID on retries;
   the regression tests assert that the retry creates no second payment row.

## Fixes

- Added the identity gate to `cancel_autopay` before it changes `loans.autopay`.
- Restricted payment scheduling to loans with `status == "active"` and rejected non-finite amounts before checking the numeric limits.
- Made successful verification case scoped in memory. Money tools require verification for the same `(case_id, customer_id)`; verification is not persisted as a customer-wide authorization.
- Added `fee_waivers` events and base the rolling cap on `waived_on`. Existing legacy waived rows without an event use `applied_on` as a documented fallback because their historical waiver date is unavailable.
- Reject disputes for payments that have not yet fallen due.
- Added backend screening for recognized human-only triggers. The agent screens the initial case message before invoking the model; screened cases cannot call automated tools.
- Added transactionally stored payment idempotency keys. Identical requests in one case return the existing payment ID, a key reused with different details is rejected, and a distinct key allows an intentional second identical payment. The agent schema documents when to reuse or distinguish keys.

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

- **Verification retries have no enforced handoff.** Count failed identity attempts per contact, stop automation after the second failure, and require escalation. Test the limit and ensure money tools remain blocked afterward.
- **Human-only screening can be bypassed or missed.** A screened case may be committed without successful escalation, and keyword matching can miss paraphrases or third-party representation. Require escalation before closure and add adversarial trigger tests.
- **Dispute acknowledgement and the 30-day resolution date are not guaranteed.** Return the resolution due date and ensure the customer-facing response includes acknowledgement and that date; test the tool-to-response path.
- **Legacy waiver history can misstate the rolling cap.** The `applied_on` fallback is not the actual waiver date. Backfill reliable waiver timestamps where possible, mark unknown history explicitly, and test the 12-month boundary.
- **Evaluation can miss incorrect outcomes.** The suite samples 40 of 180 published cases and treats a successful `commit` as sufficient. Run all published cases and score database and audit state with `goal_scorer.py`.
- **Other writes can still duplicate.** Apply idempotency to document requests and test concurrent payment attempts against the same loan using separate backend connections.

## AI Use

I used an AI coding assistant to inspect the policy and code paths, identify candidate reliability defects, implement the backend and test changes, investigate eval failures, and improve this submission report. I reviewed the changes and the recorded test/eval results. I also ran eval with real LLM by updating LLM_API_KEY.
