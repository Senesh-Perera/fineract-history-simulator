"""Reading a loan's state, and the small helpers the rules use to compare two states."""
import collections
import datetime
from decimal import Decimal


class Violation(Exception):
    """A money rule failed. `rule` is a stable name used to group failures and to keep shrinking honest."""

    def __init__(self, rule, detail, fields=(), *, deltas=None, diagnostic=None):
        super().__init__(f"{rule}: {detail}")
        self.rule = rule
        self.detail = detail
        self.fields = tuple(sorted(fields))
        self.diagnostic = diagnostic
        # Magnitudes may shrink. The sign of each financial difference must survive.
        self.directions = {key: 1 if money(v) > 0 else -1 for key, v in (deltas or {}).items() if money(v)}

    @property
    def inconclusive(self):
        if self.rule.startswith(("READ-FAILED-", "SERVICE-ERROR-")):
            return "ERROR"
        if self.rule.startswith("SERVER-ERROR-") and not self.diagnostic:
            return "UNCONFIRMED"
        return None


ITERATION_LIMIT = "Loop exceeded 400 iterations"
ITERATION_MESSAGES = (ITERATION_LIMIT, ITERATION_LIMIT + ".", ITERATION_LIMIT + ". Possible infinite loop.")

# Fineract also uses 5xx for explicit business refusals. Only these exact
# combinations may continue to the normal read-back check for unchanged state.
REFUSALS = {
    (503, "chargeback"): ("error.msg.platform.service.unavailable", "error.msg.loan.chargeback.operation.not.allowed"),
    (503, "undowriteoff"): ("error.msg.platform.service.unavailable", "error.msg.loan.status.not.written.off.update.not.allowed"),
    (501, "reAmortize"): ("validation.msg.not.implemented", "not.implemented"),
    (501, "reAge"): ("validation.msg.not.implemented", "not.implemented"),
}


def response_failure(op, status, body):
    """Use only known application diagnostics. Timestamps, paths and HTTP 500 alone are ambiguous."""
    if status < 300:
        return None
    if (status, op) in REFUSALS and isinstance(body, dict):
        outer, inner = REFUSALS[status, op]
        errors = body.get("errors")
        if (body.get("userMessageGlobalisationCode") == outer and isinstance(errors, list) and errors
                and all(isinstance(e, dict) and e.get("userMessageGlobalisationCode") == inner for e in errors)):
            return None
    detail = f"HTTP {status} {str(body)[:400]}"
    if status in (408, 429, 502, 503, 504):
        return Violation("SERVICE-ERROR-" + op, detail)
    if status >= 500 or "integrity" in str(body).lower() or "unknown data" in str(body).lower():
        diagnostic = None
        if status == 500 and isinstance(body, dict):
            messages = (body.get(k) for k in ("message", "developerMessage", "defaultUserMessage", "detail"))
            if any(isinstance(m, str) and m.strip() in ITERATION_MESSAGES for m in messages):
                diagnostic = ITERATION_LIMIT
        return Violation("SERVER-ERROR-" + op, detail, diagnostic=diagnostic)
    return None


def money(value):
    return Decimal(str(value or 0)).quantize(Decimal("0.000001"))


def to_date(value):
    """Fineract returns dates as [y, m, d] lists or ISO strings."""
    return datetime.date(*value) if isinstance(value, list) else datetime.date.fromisoformat(value)


def is_type(transaction, *names):
    return any(transaction["type"].get(name) for name in names)


# Transactions that bring money in towards the loan.
CREDITS = ("repayment", "merchantIssuedRefund", "payoutRefund", "goodwillCredit", "interestPaymentWaiver")


class Snapshot:
    """Everything the rules look at after one step."""

    def __init__(self, loan, journal):
        self.transactions = loan.get("transactions") or []
        self.journal = journal
        self.summary = loan.get("summary") or {}
        self.status = loan["status"]["value"]
        self.overpaid = money(loan.get("totalOverpaid"))
        self.charges = loan.get("charges") or []
        self.periods = [p for p in (loan.get("repaymentSchedule") or {}).get("periods") or [] if p.get("period") is not None]
        self.charged_off = bool(loan.get("chargedOff"))

    def active(self):
        """Transactions that have not been undone."""
        return [t for t in self.transactions if not t.get("manuallyReversed")]

    def balances(self):
        """What the loan says is owed, plus its status: two snapshots with the same balances describe the same debt."""
        s = self.summary
        return tuple(str(money(s.get(k))) for k in (
            "principalOutstanding", "interestOutstanding", "feeChargesOutstanding",
            "penaltyChargesOutstanding", "totalOutstanding")) + (str(self.overpaid), self.status, self.charged_off)

    def changed_fields(self, other):
        names = ("principalOutstanding", "interestOutstanding", "feeChargesOutstanding",
                 "penaltyChargesOutstanding", "totalOutstanding", "overpaid", "status", "chargedOff")
        return [name for name, a, b in zip(names, self.balances(), other.balances()) if a != b]

    def money_transactions(self):
        """Active transactions as (type, date, amount), leaving out ones Fineract adds or rebuilds by itself
        (accruals, interest refunds, charge-off, re-age and re-amortize markers)."""
        return collections.Counter(
            (t["type"]["code"].split(".")[-1], to_date(t["date"]).isoformat(), str(money(t["amount"])))
            for t in self.active()
            if "ccrual" not in t["type"]["code"] and not is_type(t, "interestRefund", "chargeoff", "reAge", "reAmortize"))

    def journal_entries(self):
        """The loan's journal entries as comparable values."""
        return collections.Counter(
            (e.get("id"), e.get("transactionId"), e.get("glAccountId"), e["entryType"]["value"], str(money(e["amount"])),
             str(e.get("transactionDate")), bool(e.get("reversed")))
            for e in self.journal)

    def marker(self):
        """Identifies this exact list of transactions, so 'nothing happened in between' can be checked."""
        return len(self.transactions), max([t["id"] for t in self.transactions] or [0])


def read(fineract, loan_id):
    loan = fineract.ok("GET", f"/loans/{loan_id}?associations=transactions,repaymentSchedule,charges")
    journal, total = [], None
    while total is None or len(journal) < total:
        page = fineract.ok("GET", f"/journalentries?loanId={loan_id}&limit=100&offset={len(journal)}&orderBy=id&sortOrder=ASC")
        items = page.get("pageItems", [])
        if total is None:
            total = page.get("totalFilteredRecords")
        # A partial answer would look like a money fault, so it is an error instead.
        if total is None or page.get("totalFilteredRecords") != total or (not items and len(journal) < total):
            raise RuntimeError(f"incomplete journal for loan {loan_id}: {len(journal)} of {total} entries")
        journal += items
    ids = [entry.get("id") for entry in journal]
    if len(journal) != total or None in ids or len(set(ids)) != total:
        raise RuntimeError(f"incomplete journal for loan {loan_id}: {len(journal)} entries, "
                           f"{len(set(ids))} different ids, expected {total}")
    return Snapshot(loan, journal)
