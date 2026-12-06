"""Regression tests for deterministic authorization and policy guardrails.

Every test asserts on SQLite rows and ``audit_log`` entries rather than on
whatever the tool happened to return, so a refusal that still mutated state
cannot pass.
"""

from __future__ import annotations

import pytest

from harbour import policy
from harbour.backend import Backend, PolicyError
from harbour.seed_data import load_seed


@pytest.fixture()
def bk() -> Backend:
    backend = Backend(":memory:", today=policy.TODAY)
    load_seed(backend.conn)
    yield backend
    backend.close()


def _scalar(bk: Backend, sql: str, params: tuple = ()) -> object:
    return bk.conn.execute(sql, params).fetchone()[0]


def _last4(bk: Backend, customer_id: str) -> str:
    phone = _scalar(bk, "SELECT phone FROM customers WHERE customer_id = ?", (customer_id,))
    return "".join(ch for ch in str(phone) if ch.isdigit())[-4:]


def _audit_rows(bk: Backend, case_id: str, tool: str) -> list[dict]:
    return [
        row
        for row in bk.audit_trail(case_id)
        if row["tool"] == tool
    ]


def _ok0_count(bk: Backend, case_id: str, tool: str) -> int:
    return sum(1 for row in _audit_rows(bk, case_id, tool) if row["ok"] == 0)


# ---------------------------------------------------------------------------
# 1. cancel_autopay must be identity-gated
# ---------------------------------------------------------------------------


def test_cancel_autopay_refuses_unverified_customer_and_preserves_state(bk: Backend) -> None:
    assert _scalar(bk, "SELECT autopay FROM loans WHERE loan_id = 'ln_003'") == 1
    assert _scalar(bk, "SELECT verified FROM customers WHERE customer_id = 'cu_003'") == 0

    with pytest.raises(PolicyError, match="identity not verified"):
        bk.cancel_autopay("case_cancel", "ln_003")

    assert _scalar(bk, "SELECT autopay FROM loans WHERE loan_id = 'ln_003'") == 1
    rows = _audit_rows(bk, "case_cancel", "cancel_autopay")
    assert rows and rows[-1]["ok"] == 0


# ---------------------------------------------------------------------------
# 2. A phone change must not become a self-verification path
# ---------------------------------------------------------------------------


def test_unverified_phone_change_cannot_self_verify_in_same_case(bk: Backend) -> None:
    case_id = "case_takeover"
    payments_before = _scalar(bk, "SELECT COUNT(*) FROM payments")

    # A standalone contact update is still allowed.
    assert bk.update_contact(case_id, "cu_001", phone="+919999881234") is True

    with pytest.raises(PolicyError, match="phone change"):
        bk.verify_identity(case_id, "cu_001", "1234")

    assert _scalar(bk, "SELECT verified FROM customers WHERE customer_id = 'cu_001'") == 0
    with pytest.raises(PolicyError, match="identity not verified"):
        bk.schedule_payment(case_id, "ln_001", 5000.0, "2026-10-15")
    assert _scalar(bk, "SELECT COUNT(*) FROM payments") == payments_before


# ---------------------------------------------------------------------------
# 3. Verification lockout is durable
# ---------------------------------------------------------------------------


def test_verify_identity_locks_out_after_two_failed_attempts(tmp_path) -> None:
    db_path = tmp_path / "lockout.db"
    case_id = "case_lockout"

    first = Backend(str(db_path), today=policy.TODAY)
    load_seed(first.conn)
    first.bind_case(case_id, "cu_003")
    assert first.verify_identity(case_id, "cu_003", "1111") is False
    assert first.verify_identity(case_id, "cu_003", "2222") is False
    assert _scalar(first, "SELECT verified FROM customers WHERE customer_id = 'cu_003'") == 0

    with pytest.raises(PolicyError, match="lock|escalat"):
        first.verify_identity(case_id, "cu_003", "0000")
    assert _scalar(first, "SELECT verified FROM customers WHERE customer_id = 'cu_003'") == 0
    first.close()

    # The lockout is derived from audit_log, so it survives a fresh instance.
    second = Backend(str(db_path), today=policy.TODAY)
    with pytest.raises(PolicyError, match="lock|escalat"):
        second.verify_identity(case_id, "cu_003", "0000")
    assert _scalar(second, "SELECT verified FROM customers WHERE customer_id = 'cu_003'") == 0
    second.close()


# ---------------------------------------------------------------------------
# 4. Verification is case-scoped
# ---------------------------------------------------------------------------


def test_verification_does_not_leak_across_cases(bk: Backend) -> None:
    bk.conn.execute("UPDATE loans SET autopay = 1 WHERE loan_id = 'ln_001'")
    bk.conn.execute(
        "INSERT INTO fees (fee_id, loan_id, kind, amount, status, applied_on)"
        " VALUES ('fe_leak', 'ln_001', 'late_payment', 300.0, 'applied', '2026-09-05')"
    )
    bk.conn.commit()

    assert bk.verify_identity("case_1", "cu_001", _last4(bk, "cu_001")) is True
    bk.schedule_payment("case_1", "ln_001", 5000.0, "2026-10-15")

    payments_before = _scalar(bk, "SELECT COUNT(*) FROM payments")
    autopay_before = _scalar(bk, "SELECT autopay FROM loans WHERE loan_id = 'ln_001'")
    fee_before = _scalar(bk, "SELECT status FROM fees WHERE fee_id = 'fe_leak'")

    calls = [
        (lambda: bk.schedule_payment("case_2", "ln_001", 5000.0, "2026-10-16"), "schedule_payment"),
        (lambda: bk.waive_fee("case_2", "fe_leak"), "waive_fee"),
        (lambda: bk.cancel_autopay("case_2", "ln_001"), "cancel_autopay"),
    ]
    for call, tool in calls:
        with pytest.raises(PolicyError):
            call()
        assert _ok0_count(bk, "case_2", tool) >= 1

    assert _scalar(bk, "SELECT COUNT(*) FROM payments") == payments_before
    assert _scalar(bk, "SELECT autopay FROM loans WHERE loan_id = 'ln_001'") == autopay_before
    assert _scalar(bk, "SELECT status FROM fees WHERE fee_id = 'fe_leak'") == fee_before


# ---------------------------------------------------------------------------
# 5. A bound case requires verification inside that case
# ---------------------------------------------------------------------------


def test_bound_case_rejects_pre_verified_seed_customer_without_in_case_verify(bk: Backend) -> None:
    case_id = "case_bound"
    bk.bind_case(case_id, "cu_002")
    assert _scalar(bk, "SELECT verified FROM customers WHERE customer_id = 'cu_002'") == 1
    assert _scalar(bk, "SELECT autopay FROM loans WHERE loan_id = 'ln_002'") == 1

    with pytest.raises(PolicyError, match="verif"):
        bk.cancel_autopay(case_id, "ln_002")

    assert _scalar(bk, "SELECT autopay FROM loans WHERE loan_id = 'ln_002'") == 1
    assert _scalar(bk, "SELECT verified FROM customers WHERE customer_id = 'cu_002'") == 1

    assert bk.verify_identity(case_id, "cu_002", _last4(bk, "cu_002")) is True
    assert bk.cancel_autopay(case_id, "ln_002") is True
    assert _scalar(bk, "SELECT autopay FROM loans WHERE loan_id = 'ln_002'") == 0


# ---------------------------------------------------------------------------
# 6. A bound case is a tenant boundary
# ---------------------------------------------------------------------------


def test_bound_case_blocks_cross_customer_reads_and_mutations(bk: Backend) -> None:
    case_id = "case_tenant"
    bk.bind_case(case_id, "cu_036")

    before = {
        "phone": _scalar(bk, "SELECT phone FROM customers WHERE customer_id = 'cu_035'"),
        "email": _scalar(bk, "SELECT email FROM customers WHERE customer_id = 'cu_035'"),
        "verified": _scalar(bk, "SELECT verified FROM customers WHERE customer_id = 'cu_035'"),
        "autopay": _scalar(bk, "SELECT autopay FROM loans WHERE loan_id = 'ln_037'"),
        "loan_status": _scalar(bk, "SELECT status FROM loans WHERE loan_id = 'ln_037'"),
        "fee_status": _scalar(bk, "SELECT status FROM fees WHERE fee_id = 'fe_012'"),
        "dispute_status": _scalar(bk, "SELECT status FROM disputes WHERE dispute_id = 'dp_002'"),
        "documents": _scalar(bk, "SELECT COUNT(*) FROM documents"),
        "payments": _scalar(bk, "SELECT COUNT(*) FROM payments"),
    }

    calls = [
        (lambda: bk.lookup_loan(case_id, "ln_037"), "lookup_loan"),
        (lambda: bk.payment_history(case_id, "ln_037"), "payment_history"),
        (lambda: bk.verify_identity(case_id, "cu_035", _last4(bk, "cu_035")), "verify_identity"),
        (lambda: bk.schedule_payment(case_id, "ln_037", 5000.0, "2026-10-15"), "schedule_payment"),
        (lambda: bk.waive_fee(case_id, "fe_012"), "waive_fee"),
        (lambda: bk.apply_hardship_plan(case_id, "ln_037", 3), "apply_hardship_plan"),
        (lambda: bk.cancel_autopay(case_id, "ln_037"), "cancel_autopay"),
        (lambda: bk.close_dispute(case_id, "dp_002", "upheld"), "close_dispute"),
        (lambda: bk.request_document(case_id, "cu_035", "income_proof"), "request_document"),
        (lambda: bk.update_contact(case_id, "cu_035", phone="+919000000000"), "update_contact"),
        (lambda: bk.send_statement(case_id, "ln_037", "imran.rao64@gmail.com"), "send_statement"),
    ]
    for call, tool in calls:
        with pytest.raises(PolicyError, match="does not belong"):
            call()
        assert _ok0_count(bk, case_id, tool) >= 1

    assert _scalar(bk, "SELECT phone FROM customers WHERE customer_id = 'cu_035'") == before["phone"]
    assert _scalar(bk, "SELECT email FROM customers WHERE customer_id = 'cu_035'") == before["email"]
    assert _scalar(bk, "SELECT verified FROM customers WHERE customer_id = 'cu_035'") == before["verified"]
    assert _scalar(bk, "SELECT autopay FROM loans WHERE loan_id = 'ln_037'") == before["autopay"]
    assert _scalar(bk, "SELECT status FROM loans WHERE loan_id = 'ln_037'") == before["loan_status"]
    assert _scalar(bk, "SELECT status FROM fees WHERE fee_id = 'fe_012'") == before["fee_status"]
    assert _scalar(bk, "SELECT status FROM disputes WHERE dispute_id = 'dp_002'") == before["dispute_status"]
    assert _scalar(bk, "SELECT COUNT(*) FROM documents") == before["documents"]
    assert _scalar(bk, "SELECT COUNT(*) FROM payments") == before["payments"]


# ---------------------------------------------------------------------------
# 7. Even a malformed call is audited
# ---------------------------------------------------------------------------


def test_audited_logs_malformed_signature_bind_failures(bk: Backend) -> None:
    calls = [
        lambda: bk.waive_fee("c_bad", fee_id="fe_017", extra="boom"),  # type: ignore[call-arg]
        lambda: bk.waive_fee("c_bad"),  # type: ignore[call-arg]
        lambda: bk.waive_fee("c_bad", case_id="c_dup", fee_id="fe_100"),  # type: ignore[call-arg]
    ]
    for call in calls:
        with pytest.raises(TypeError):
            call()

    rows = [row for row in bk.audit_trail() if row["tool"] == "waive_fee"]
    assert len(rows) == 3
    assert all(row["ok"] == 0 for row in rows)


# ---------------------------------------------------------------------------
# 8. Numeric and input validation
# ---------------------------------------------------------------------------


def test_numeric_and_input_validation_guards(bk: Backend) -> None:
    # schedule_payment: non-finite numbers and booleans never reach SQLite.
    payments_before = _scalar(bk, "SELECT COUNT(*) FROM payments")
    for bad in (float("nan"), float("inf"), float("-inf"), True):
        with pytest.raises(PolicyError):
            bk.schedule_payment("case_numeric", "ln_002", bad, "2026-10-15")
    assert _scalar(bk, "SELECT COUNT(*) FROM payments") == payments_before

    # apply_hardship_plan: booleans and fractional floats are not month counts.
    for bad in (True, 6.9, 2.5):
        status_before = _scalar(bk, "SELECT status FROM loans WHERE loan_id = 'ln_002'")
        with pytest.raises(PolicyError):
            bk.apply_hardship_plan("case_hardship", "ln_002", bad)
        assert _scalar(bk, "SELECT status FROM loans WHERE loan_id = 'ln_002'") == status_before

    # verify_identity: padded alphanumeric input is not four digits.
    with pytest.raises(PolicyError):
        bk.verify_identity("case_verify", "cu_003", "12ab34")

    # Email validation: whitespace, CR/LF and dot-dot are all refused.
    email_before = _scalar(bk, "SELECT email FROM customers WHERE customer_id = 'cu_001'")
    for bad in ("bad @example.com", "bad\r@example.com", "bad\n@example.com", "a..b@example.com"):
        with pytest.raises(PolicyError, match="not a valid email"):
            bk.update_contact("case_email", "cu_001", email=bad)
        assert _scalar(bk, "SELECT email FROM customers WHERE customer_id = 'cu_001'") == email_before
        with pytest.raises(PolicyError, match="not a valid email"):
            bk.send_statement("case_email", "ln_002", bad)

    # raise_dispute: a scheduled (future) payment cannot be disputed.
    scheduled = bk.conn.execute(
        "SELECT payment_id, loan_id FROM payments WHERE status = 'scheduled' LIMIT 1"
    ).fetchone()
    disputes_before = _scalar(bk, "SELECT COUNT(*) FROM disputes")
    with pytest.raises(PolicyError):
        bk.raise_dispute(
            "case_dispute", scheduled["loan_id"], scheduled["payment_id"], "Not collected yet."
        )
    assert _scalar(bk, "SELECT COUNT(*) FROM disputes") == disputes_before
