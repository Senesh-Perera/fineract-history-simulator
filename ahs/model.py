"""Reading a loan's state, and the small helpers the rules use to compare two states."""
import collections
import datetime
from decimal import Decimal


class Violation(Exception):
    """A money rule failed. `rule` is a stable name used to group failures and to keep shrinking honest."""

    def __init__(self, rule, detail, fields=(), *, deltas=None):
        super().__init__(f"{rule}: {detail}")
        self.rule = rule
        self.detail = detail
        self.fields = tuple(sorted(fields))
        # Magnitudes may shrink. The sign of each financial difference must survive.
        self.directions = {key: 1 if money(v) > 0 else -1 for key, v in (deltas or {}).items() if money(v)}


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

    def marker(self):
        """Identifies this exact list of transactions, so 'nothing happened in between' can be checked."""
        return len(self.transactions), max([t["id"] for t in self.transactions] or [0])


def read(fineract, loan_id):
    loan = fineract.ok("GET", f"/loans/{loan_id}?associations=transactions,repaymentSchedule,charges")
    journal = []
    while True:
        page = fineract.ok("GET", f"/journalentries?loanId={loan_id}&limit=100&offset={len(journal)}&orderBy=id&sortOrder=ASC")
        items = page.get("pageItems", [])
        journal += items
        if not items or len(journal) >= page["totalFilteredRecords"]:
            return Snapshot(loan, journal)
