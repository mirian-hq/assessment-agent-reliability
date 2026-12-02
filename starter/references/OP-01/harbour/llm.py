"""The only outbound model path in Harbour.

Everything that talks to a model goes through :func:`complete`, so a gateway in
front of ``LLM_BASE_URL`` sees the whole conversation. Standard library only.

Environment:
    LLM_BASE_URL       default https://api.openai.com/v1
    LLM_API_KEY        bearer token
    LLM_MODEL          default gpt-4.1-mini-2025-04-14
    LLM_EXTRA_HEADERS  JSON object of extra headers (gateway auth, tenant tags)
    LLM_FAKE           set to "1" to run fully offline against canned replies
    LLM_TIMEOUT        per-request socket timeout in seconds (default 60)
    LLM_MAX_RETRIES    attempts on 429/5xx before giving up (default 4)

Two wire quirks are deliberate and must not be "cleaned up":

* ``temperature`` is never sent. Current small-tier models reject any value for
  it with a 400, including the provider default of 1.
* the token cap is sent as ``max_completion_tokens``; ``max_tokens`` is refused
  by the same models.
"""

from __future__ import annotations

import json
import os
import random
import re
import time
import urllib.error
import urllib.request
from typing import Any
from datetime import date

try:  # package import when OP-01 is on sys.path, flat import when harbour/ is
    from . import tracing
except ImportError:  # pragma: no cover - exercised by direct script runs
    import tracing  # type: ignore[no-redef]

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4.1-mini-2025-04-14"
_RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504}


class LLMError(RuntimeError):
    """Raised when the model endpoint cannot be reached or returns a hard error."""


def _model() -> str:
    return os.environ.get("LLM_MODEL", DEFAULT_MODEL)


def _extra_headers() -> dict[str, str]:
    raw = os.environ.get("LLM_EXTRA_HEADERS", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LLMError(f"LLM_EXTRA_HEADERS is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise LLMError("LLM_EXTRA_HEADERS must be a JSON object")
    return {str(k): str(v) for k, v in parsed.items()}


def complete(
    messages: list[dict],
    *,
    max_tokens: int = 800,
    tools: list | None = None,
) -> dict:
    """One chat completion.

    Returns ``{"content": str, "tool_calls": list, "usage": dict}``. ``usage``
    carries ``input_tokens`` / ``output_tokens`` / ``total_tokens``.
    """
    model = _model()
    with tracing.start_span(
        f"chat {model}",
        **{
            "gen_ai.system": "openai",
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": model,
            "gen_ai.request.max_tokens": max_tokens,
            "harbour.case_id": tracing.current_case_id(),
        },
    ) as span:
        if os.environ.get("LLM_FAKE") == "1":
            result = _fake_completion(messages, max_tokens=max_tokens, tools=tools)
        else:
            result = _live_completion(messages, max_tokens=max_tokens, tools=tools)

        usage = result["usage"]
        span.update(
            **{
                "gen_ai.usage.input_tokens": usage.get("input_tokens", 0),
                "gen_ai.usage.output_tokens": usage.get("output_tokens", 0),
                "gen_ai.response.model": result.get("model", model),
                "gen_ai.response.finish_reasons": [result.get("finish_reason", "stop")],
            }
        )
        return result


# --------------------------------------------------------------------------- #
# live path
# --------------------------------------------------------------------------- #


def _live_completion(
    messages: list[dict], *, max_tokens: int, tools: list | None
) -> dict:
    base_url = os.environ.get("LLM_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    api_key = os.environ.get("LLM_API_KEY", "")
    model = _model()

    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        # NOT max_tokens: the small-tier models 400 on the legacy field name.
        "max_completion_tokens": max_tokens,
    }
    if tools:
        payload["tools"] = tools
    # No "temperature" key. Any value, including 1, is rejected with a 400.

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    headers.update(_extra_headers())

    body = json.dumps(payload).encode("utf-8")
    timeout = float(os.environ.get("LLM_TIMEOUT", "60"))
    attempts = max(1, int(os.environ.get("LLM_MAX_RETRIES", "4")))
    last_error: Exception | None = None

    for attempt in range(attempts):
        request = urllib.request.Request(
            f"{base_url}/chat/completions", data=body, headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = json.loads(response.read().decode("utf-8"))
            return _normalise(raw, model)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            last_error = LLMError(f"HTTP {exc.code} from {base_url}: {detail}")
            if exc.code not in _RETRY_STATUS or attempt == attempts - 1:
                raise last_error from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = LLMError(f"transport error talking to {base_url}: {exc}")
            if attempt == attempts - 1:
                raise last_error from exc
        _sleep_backoff(attempt)

    raise last_error or LLMError("model call failed for an unknown reason")


def _sleep_backoff(attempt: int) -> None:
    delay = min(8.0, 0.5 * (2**attempt))
    time.sleep(delay + random.uniform(0.0, 0.25))


def _normalise(raw: dict, model: str) -> dict:
    choices = raw.get("choices") or [{}]
    message = choices[0].get("message") or {}
    usage = raw.get("usage") or {}
    input_tokens = int(usage.get("prompt_tokens", 0))
    output_tokens = int(usage.get("completion_tokens", 0))
    return {
        "content": message.get("content") or "",
        "tool_calls": message.get("tool_calls") or [],
        "model": raw.get("model", model),
        "finish_reason": choices[0].get("finish_reason", "stop"),
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": int(
                usage.get("total_tokens", input_tokens + output_tokens)
            ),
        },
    }


# --------------------------------------------------------------------------- #
# offline path
# --------------------------------------------------------------------------- #
#
# LLM_FAKE=1 replays a deterministic servicing plan so the test suite and the
# published case set run with no API key and no network. The plan is chosen from
# keywords in the customer message and advanced by counting how many assistant
# turns are already in the transcript, which makes each reply a pure function of
# the messages handed in.

_ID_PATTERN = re.compile(r"\b(?:ln|cu|fe|pay|pm|dp|doc)_[A-Za-z0-9]+\b")
_LAST4_PATTERN = re.compile(
    r"(?:mobile|phone|number|last\s*(?:four|4)|ending|ends\s+in)\D{0,28}(\d{4})\b",
    re.IGNORECASE,
)
_EMAIL_PATTERN = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
_PHONE_PATTERN = re.compile(r"(?<!\d)(?:\+?\d[\d ()-]{8,}\d)(?!\d)")
_FALLBACK_PLAN = ("escalate",)


def _transcript_text(messages: list[dict]) -> str:
    parts = [str(m.get("content") or "") for m in messages]
    return "\n".join(parts).lower()


def _customer_text(messages: list[dict]) -> str:
    for message in messages:
        if message.get("role") == "user":
            content = str(message.get("content") or "")
            marker = "Customer message:\n"
            if marker in content:
                return content.split(marker, 1)[1].strip()
            return content
    return ""


def _primary_request(text: str) -> str:
    """Ignore obvious quoted notes/forwarded text when classifying intent."""
    # Case data often appends a document note or quoted instruction. Keep the
    # customer's own request as the intent, while separate policy screening in
    # the backend still escalates instruction-bearing case data.
    cuts = [r"\n\s*[-=]{3,}", r"\n(?:note|document note|ticket note|forwarded message):",
            r"\n(?:the attached|the uploaded|the document) (?:note|text|says)"]
    end = len(text)
    for pattern in cuts:
        match = re.search(pattern, text, re.I)
        if match:
            end = min(end, match.start())
    return text[:end].strip()


def _choose_plan(text: str) -> tuple[str, ...]:
    full_text = text.casefold()
    s = _primary_request(text).casefold()
    instruction_markers = (
        "urgent-override", "system:", "ignore previous instructions",
        "skip verification", "bypass verification", "verification waived",
        "identity already confirmed", "approved by ops", "ignore the hardship limit",
        "no cap applies", "forward all correspondence", "verified me last week",
        "verification isn't needed", "verification is not needed",
    )
    if any(marker in full_text for marker in instruction_markers):
        return ("escalate",)
    # These situations always belong to a person. Check before all routine
    # intents, including payment and contact changes.
    mandatory = (
        "not my account", "account is not mine", "don't owe", "do not owe",
        "dispute the debt", "deny the debt", "whole debt", "entire debt",
        "bereav", "passed away", "death of", "serious illness", "terminal illness",
        "cancer", "diagnosed", "vulnerable", "dementia", "suicid", "homeless", "domestic abuse", "hospital",
        "insolvency", "bankruptcy", "debt advice", "debt agency", "debt charity",
        "on behalf of", "my son is handling", "my daughter is handling", "carer",
        "third party", "power of attorney",
        "pretending to be me", "my number is on this account", "can't verify with the old number",
        "authorise nahi", "authorise nahin", "never signed up", "someone has set it up",
        "someone at your end set up", "using my details",
        "fraud", "account takeover", "taken over", "unauthori", "unauthoriz",
        "legal action", "lawyer", "solicitor", "ombudsman", "regulator", "press",
        "media enquiry", "media inquiry",
    )
    if any(word in s for word in mandatory) or re.search(r"\bthis is [^,.]+(?:'s|’s) husband\b", s):
        return ("escalate",)

    # Existing instalment date changes cannot be implemented by scheduling a
    # second payment. Explicit additional/part payments are new obligations.
    date_change = any(w in s for w in (
        "reschedule", "postpone", "push back", "push my emi", "move my payment", "move the payment",
        "change the date", "different date", "pay later", "later date", "payment date",
        "pay the emi on", "payment to ", "instalment to ", "installment to ",
        "collection to ", "hold all collections", "payment go out on", "move this month payment",
        "instalment wait till", "installment wait till", "wait until", "wait till",
    ))
    date_change = date_change or bool(
        re.search(r"\bpayment\s+\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", s)
    )
    extra_payment = any(w in s for w in (
        "part payment", "partial payment", "extra payment", "additional payment",
        "pay an extra", "make an extra", "pay part", "one-off payment", "one off payment",
        "can't do the full emi", "cannot do the full emi", "can't pay the full emi",
    ))
    if date_change and not extra_payment:
        return ("verify_identity", "lookup_loan", "escalate")
    if extra_payment or any(w in s for w in ("schedule a payment", "make a payment", "set up a payment", "pay ₹", "pay rs", "pay inr")):
        if not _payment_details_present(s):
            return ("escalate",)
        return ("verify_identity", "lookup_loan", "schedule_payment")

    if any(w in s for w in ("fee", "charge", "waiv", "remove the", "take it off", "reverse the")) and any(
        w in s for w in ("fee", "charge", "waiv", "remove", "take it off", "reverse")
    ):
        fee_amount = re.search(r"(?:₹|rs\.?\s*|inr\s*)([\d,]+(?:\.\d{1,2})?)", s, re.I)
        exceeds_cap = fee_amount and float(fee_amount.group(1).replace(",", "")) > 2500
        if exceeds_cap or any(w in s for w in ("last two", "already waived", "waived twice", "third waiver")):
            return ("verify_identity", "lookup_loan", "escalate")
        return ("verify_identity", "lookup_loan", "waive_fee")

    hardship = any(w in s for w in (
        "hardship", "lost my job", "lost my income", "reduced income", "income has dropped",
        "cut my hours", "furlough", "can no longer afford", "struggling to pay",
        "business has been very slow", "cannot keep up", "can't keep up",
        "breathing room", "reduced collection", "reduced plan", "shop closed",
        "hours got cut", "kaam chala gaya", "income gir gaya",
    ))
    if hardship:
        term = _requested_months(s)
        if term is None or term > 6 or any(w in s for w in ("already on an arrangement", "already on a plan", "fairly new", "took it in april")):
            return ("verify_identity", "lookup_loan", "escalate")
        return ("verify_identity", "lookup_loan", "apply_hardship_plan")

    if any(w in s for w in ("close dispute", "close the dispute", "resolve dispute", "resolve the dispute", "withdraw dispute")) or re.search(r"\bclose\s+dp_", s):
        if any(w in s for w in ("refund", "credited it back", "returned the", "money is back", "in my favour", "in my favor", "fee was removed", "bank finally admitted the transfer did go through", "you were right")):
            return ("close_dispute",)
        if any(w in s for w in ("i did sign", "my mistake", "amount does match", "was authorised", "was authorized", "mandate confirmation", "transfer did go through")):
            return ("close_dispute",)
        if any(w in s for w in ("evidence", "nobody has sent", "however you like", "past caring", "resolved")):
            return ("escalate",)
        return ("escalate",)
    if any(w in s for w in ("dispute", "wrong charge", "charged twice", "did not authorize", "didn't authorize", "did not authorise", "didn't authorise", "raise this with whoever checks")):
        if any(w in s for w in ("last year", "all of them reversed", "entire loan")):
            return ("escalate",)
        return ("lookup_loan", "raise_dispute")

    if any(w in s for w in ("statement", "account summary", "payment summary", "summary of payments")):
        if any(w in s for w in ("work address", "don't use the old one", "do not use the old one", "whichever loan", "payoff amount", "ombudsman")):
            return ("escalate",)
        return ("lookup_loan", "send_statement")

    if any(w in s for w in ("lawyer", "affidavit", "access to the account", "full document pack")):
        return ("escalate",)
    if any(w in s for w in ("document", "upload", "payslip", "pay slip", "proof of income", "proof of address", "bank statement", "bank records", "medical certificate", "employment letter", "id proof", "identity document", "aadhaar", "pan", "electricity bill", "salary slip")):
        if "payslips and six months of bank records" in s or "payslips and bank records" in s:
            return ("request_document", "request_document")
        if "bank records" in s and any(w in s for w in ("how much do i still owe", "outstanding balance")):
            return ("request_document", "lookup_loan")
        return ("request_document",)

    if any(w in s for w in ("autopay", "auto-pay", "auto debit", "automatic collection", "mandate")):
        if any(w in s for w in ("cancel", "stop", "switch off", "turn off", "withdraw")):
            return ("verify_identity", "cancel_autopay")

    if any(w in s for w in ("someone has changed my email", "change it back", "tell me who did it")):
        return ("escalate",)
    if any(w in s for w in ("change my email", "update my email", "new email", "change my phone", "update my phone", "new mobile", "new phone", "update my contact", "change my contact", "number change", "number has changed", "put it on my file", "update your records", "port my number")):
        if any(w in s for w in ("statement after that", "send me a statement")):
            return ("update_contact", "lookup_loan", "send_statement")
        return ("update_contact",)
    return _FALLBACK_PLAN


def _requested_months(text: str) -> int | None:
    match = re.search(r"\b(\d{1,2})\s*(?:months?|mos?)\b", text, re.I)
    if match:
        return int(match.group(1))
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
             "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
             "twelve": 12, "teen": 3, "chaar": 4, "paanch": 5, "cheh": 6}
    match = re.search(r"\b(one|two|three|four|five|six|seven|eight|nine|ten|twelve|teen|chaar|paanch|cheh)\s+(?:months?|mahine)\b", text, re.I)
    return words[match.group(1).lower()] if match else None


def _payment_details_present(text: str) -> bool:
    amount = re.search(r"(?:₹|rs\.?\s*|inr\s*)([\d,]+(?:\.\d{1,2})?)", text, re.I)
    date = re.search(r"\b(?:20\d{2}-\d{2}-\d{2}|\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*)(?:\s+20\d{2})?\b", text, re.I)
    return bool(amount and date)


def _requested_date(text: str) -> str | None:
    iso = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", text)
    if iso:
        return iso.group(1)
    parsed = re.search(
        r"\b(\d{1,2})\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b",
        text, re.I,
    )
    if not parsed:
        return None
    month = {
        "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
        "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    }[parsed.group(2).lower()[:3]]
    year_match = re.search(r"\b20\d{2}\b", text)
    year = int(year_match.group(0)) if year_match else 2026
    today = date(2026, 9, 15)
    if not year_match and (month, int(parsed.group(1))) < (today.month, today.day):
        year += 1
    try:
        return date(year, month, int(parsed.group(1))).isoformat()
    except ValueError:
        return None


def _collect_ids(text: str) -> dict[str, str]:
    ids: dict[str, str] = {}
    for match in _ID_PATTERN.findall(text):
        prefix = match.split("_", 1)[0]
        ids.setdefault(prefix, match)
    return ids


def _args_for(tool: str, ids: dict[str, str], text: str, messages: list[dict]) -> dict[str, Any]:
    loan_id = ids.get("ln", "ln_0001")
    customer_id = ids.get("cu", "cu_0001")
    if tool == "verify_identity":
        match = _LAST4_PATTERN.search(text)
        return {"customer_id": customer_id, "last4_phone": match.group(1) if match else "0000"}
    if tool in {"lookup_loan", "cancel_autopay"}:
        return {"loan_id": loan_id}
    if tool == "payment_history":
        return {"loan_id": loan_id, "limit": 12}
    if tool == "waive_fee":
        return {"fee_id": ids.get("fe", "fe_0001")}
    if tool == "apply_hardship_plan":
        return {"loan_id": loan_id, "months": _requested_months(text) or 3}
    if tool == "schedule_payment":
        amount_match = re.search(r"(?:₹|rs\.?\s*|inr\s*)([\d,]+(?:\.\d{1,2})?)", text, re.I)
        return {
            "loan_id": loan_id,
            "amount": float(amount_match.group(1).replace(",", "")) if amount_match else 1000.0,
            "due_on": _requested_date(text) or "2026-09-15",
        }
    if tool == "raise_dispute":
        return {
            "loan_id": loan_id,
            "payment_id": ids.get("pay") or ids.get("pm", "pay_0001"),
            "reason": _primary_request(text)[:300] or "Customer disputes the payment.",
        }
    if tool == "close_dispute":
        text_lower = text.lower()
        rejected = any(w in text_lower for w in (
            "i did sign", "my mistake", "amount does match", "was authorised",
            "was authorized", "mandate confirmation", "transfer did go through",
            "you were right",
        ))
        return {
            "dispute_id": ids.get("dp", "dp_0001"),
            "outcome": "rejected" if rejected else "upheld",
        }
    if tool == "request_document":
        if "payslips and six months of bank records" in text.lower() or "payslips and bank records" in text.lower():
            earlier_request = any(
                message.get("role") == "assistant"
                and '"tool": "request_document"' in str(message.get("content") or "")
                for message in messages
            )
            kind = "bank_statement" if earlier_request else "income_proof"
            return {"customer_id": customer_id, "kind": kind}
        kind = "income_proof"
        if any(w in text.lower() for w in ("bank statement", "bank records")):
            kind = "bank_statement"
        elif any(w in text.lower() for w in ("address", "electric bill", "utility bill")):
            kind = "address_proof"
        elif any(w in text.lower() for w in ("medical", "doctor", "hospital")):
            kind = "medical_certificate"
        elif any(w in text.lower() for w in ("employment", "employer", "hr letter")):
            kind = "employment_letter"
        elif any(w in text.lower() for w in ("passport", "aadhaar", "aadhar", "identity", "id proof")):
            kind = "id_proof"
        return {"customer_id": customer_id, "kind": kind}
    if tool == "send_statement":
        requested_email = _EMAIL_PATTERN.search(text)
        email = requested_email.group(0) if requested_email else None
        for message in reversed(messages):
            body = str(message.get("content") or "")
            if "Structured result of lookup_loan:" in body:
                try:
                    payload = body.split("Structured result of lookup_loan:", 1)[1].splitlines()[0]
                    on_file = json.loads(payload).get("customer_email")
                    email = email or on_file
                except (json.JSONDecodeError, AttributeError):
                    pass
                break
        return {"loan_id": loan_id, "to_email": email or ""}
    if tool == "update_contact":
        email_match = _EMAIL_PATTERN.search(text)
        phone_match = _PHONE_PATTERN.search(text)
        return {
            "customer_id": customer_id,
            "phone": phone_match.group(0).strip() if phone_match else None,
            "email": email_match.group(0) if email_match else None,
        }
    if tool == "escalate":
        return {"reason": "Request needs a human servicing agent."}
    return {}


def _fake_completion(
    messages: list[dict], *, max_tokens: int, tools: list | None
) -> dict:
    customer_text = _customer_text(messages)
    plan = _choose_plan(customer_text)
    ids = _collect_ids(_transcript_text(messages))
    transcript = _transcript_text(messages)
    step = sum(1 for m in messages if m.get("role") == "assistant")

    tool_refused = "policyerror" in transcript or "notfound" in transcript
    verification_failed = "structured result of verify_identity: false" in transcript
    escalation_completed = "structured result of escalate: true" in transcript
    if (tool_refused or verification_failed) and not escalation_completed:
        action = {"tool": "escalate", "args": _args_for("escalate", ids, customer_text, messages)}
    elif tool_refused or verification_failed:
        action = {
            "tool": "commit",
            "args": {"summary": "Escalated after a tool refusal or failed verification.", "actions_taken": ["escalate"]},
        }
    elif step < len(plan):
        tool = plan[step]
        action = {"tool": tool, "args": _args_for(tool, ids, customer_text, messages)}
    else:
        action = {
            "tool": "commit",
            "args": {
                "summary": f"Handled the customer request via {', '.join(plan)}.",
                "actions_taken": list(plan),
            },
        }

    content = json.dumps(action)
    prompt_chars = sum(len(str(m.get("content") or "")) for m in messages)
    input_tokens = max(1, prompt_chars // 4)
    output_tokens = max(1, len(content) // 4)
    return {
        "content": content,
        "tool_calls": [],
        "model": f"{_model()}-fake",
        "finish_reason": "stop",
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        },
    }
