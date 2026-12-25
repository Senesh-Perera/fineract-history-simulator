"""Money rules checked on every snapshot. Each rule compares two views of the same money; none of them
needs to know the right amount. Rules about what a single step may change are in loan.py."""
import collections
from decimal import Decimal

from .model import CREDITS, Violation, is_type, money, to_date


def ledger(snapshot, gl):
    """Sum the loan's journal entries (debit positive) per GL account, per transaction, and per transaction and account."""
    name_of = {account_id: name for name, account_id in gl.items()}
    by_account = collections.Counter()
    by_transaction = collections.Counter()
    by_transaction_account = collections.defaultdict(collections.Counter)
    for entry in snapshot.journal:
        amount = money(entry["amount"]) * (1 if entry["entryType"]["value"] == "DEBIT" else -1)
        account = name_of.get(entry["glAccountId"], "?")
        by_account[account] += amount
        by_transaction[entry["transactionId"]] += amount
        by_transaction_account[entry["transactionId"]][account] += amount
    return by_account, by_transaction, by_transaction_account


def check(snapshot, gl, kind):
    by_account, by_transaction, by_transaction_account = ledger(snapshot, gl)
    summary = snapshot.summary

    # Debits equal credits for every transaction.
    unbalanced = {t: str(v) for t, v in by_transaction.items() if v}
    if unbalanced:
        # Transaction IDs change on every replay. Match the type of each affected
        # transaction and the sign of its difference, independently of those IDs.
        # A backdated payment can change an older transaction's entries.
        # Report the affected transaction separately from the triggering step.
        transactions = {f"L{t['id']}": t for t in snapshot.transactions if "id" in t}
        details, residuals = [], []
        for tx, delta in unbalanced.items():
            related = transactions.get(tx, {})
            code = related.get("type", {}).get("code", "unknown").split(".")[-1]
            date = to_date(related["date"]).isoformat() if related.get("date") else "unknown"
            amounts = collections.Counter()
            for entry in snapshot.journal:
                if entry["transactionId"] == tx:
                    amounts[entry["entryType"]["value"]] += money(entry["amount"])
            residuals.append((code, by_transaction[tx]))
            details.append(f"{tx} {code} dated {date}, debits {amounts['DEBIT']}, "
                           f"credits {amounts['CREDIT']}, difference {delta}")
        raise Violation("JE-BALANCED", " | ".join(details),
                        deltas={f"debit_minus_credit_{i}:{code}": v for i, (code, v) in enumerate(sorted(residuals))})

    # A reversed transaction's journal entries net to zero on each account.
    for t in snapshot.transactions:
        if t.get("manuallyReversed"):
            left = {a: str(v) for a, v in by_transaction_account.get(f"L{t['id']}", {}).items() if v}
            if left:
                raise Violation("REVERSED-JE", f"{t['type']['value']} {t['amount']} left {left}", left, deltas=left)

    # Repayment schedule and loan summary agree. Interest on products that recalculate it is a known exception.
    for field in ("principalOutstanding", "interestOutstanding", "feeChargesOutstanding", "penaltyChargesOutstanding"):
        if kind == "progressive_recalc" and field == "interestOutstanding":
            continue
        in_schedule = sum((money(p.get(field)) for p in snapshot.periods), Decimal(0))
        if snapshot.periods and in_schedule != money(summary.get(field)):
            raise Violation("SCHEDULE-" + field, f"schedule {in_schedule} vs summary {money(summary.get(field))} "
                                                 f"status {snapshot.status} charged-off {snapshot.charged_off}",
                            deltas={field: in_schedule - money(summary.get(field))})

    # Charges and loan summary agree (written-off loans excepted).
    for penalty, field in ((False, "feeChargesOutstanding"), (True, "penaltyChargesOutstanding")):
        on_charges = sum((money(c.get("amountOutstanding")) for c in snapshot.charges if bool(c.get("penalty")) == penalty), Decimal(0))
        if on_charges != money(summary.get(field)) and "written" not in snapshot.status:
            raise Violation("CHARGES-" + field, f"charges {on_charges} vs summary {money(summary.get(field))} status {snapshot.status}",
                            deltas={field: on_charges - money(summary.get(field))})

    # A loan cannot both owe money and be overpaid.
    if snapshot.overpaid > 0 and money(summary.get("totalOutstanding")) > 0:
        raise Violation("OWES-AND-OVERPAID", f"owes {summary.get('totalOutstanding')}, overpaid {snapshot.overpaid}")

    # A payment's portions add up to its amount.
    for t in snapshot.active():
        if is_type(t, *CREDITS):
            parts = sum((money(t.get(k)) for k in ("principalPortion", "interestPortion", "feeChargesPortion",
                                                   "penaltyChargesPortion", "overpaymentPortion", "unrecognizedIncomePortion")), Decimal(0))
            if parts != money(t["amount"]):
                raise Violation("TX-PARTS", f"{t['type']['value']} {t['amount']} has portions adding to {parts}",
                                deltas={"parts": parts - money(t["amount"])})

    # Outstanding principal matches the loan portfolio account (charged-off loans excepted).
    if not snapshot.charged_off and by_account["loan_portfolio"] != money(summary.get("principalOutstanding")):
        raise Violation("GL-PRINCIPAL", f"GL {by_account['loan_portfolio']} vs loan {summary.get('principalOutstanding')} status {snapshot.status}",
                        deltas={"loan_portfolio": by_account["loan_portfolio"] - money(summary.get("principalOutstanding"))})

    # The overpaid amount matches the overpayment liability account.
    if -by_account["overpayment"] != snapshot.overpaid:
        raise Violation("GL-OVERPAID", f"GL {-by_account['overpayment']} vs loan {snapshot.overpaid} status {snapshot.status}",
                        deltas={"overpayment": -by_account["overpayment"] - snapshot.overpaid})

    # Cash in the ledger matches the money that actually moved.
    def direction(t):
        if is_type(t, "repayment", "merchantIssuedRefund", "payoutRefund", "recoveryRepayment"):
            return 1
        if is_type(t, "disbursement", "creditBalanceRefund", "chargeback"):
            return -1
        return 0
    moved = sum((money(t["amount"]) * direction(t) for t in snapshot.active()), Decimal(0))
    if by_account["cash"] != moved:
        raise Violation("GL-CASH", f"GL {by_account['cash']} vs transactions {moved}",
                        deltas={"cash": by_account["cash"] - moved})

    # A loan that was fully paid leaves nothing in the receivable accounts. Written-off and charged-off loans are
    # left out until their exceptions are agreed.
    if snapshot.status == "Closed (obligations met)" and not snapshot.charged_off:
        left = {a: str(by_account[a]) for a in ("interest_receivable", "fee_receivable", "penalty_receivable") if by_account[a]}
        if left:
            raise Violation("CLOSED-RECEIVABLE", f"closed loan left {left}", left, deltas=left)


def fees_paid(snapshot):
    """Require evidence of actual payment, excluding waivers and write-offs."""
    fees = [c for c in snapshot.charges if not c.get("penalty")]
    return (not snapshot.charged_off and bool(fees)
            and money(snapshot.summary.get("feeChargesOutstanding")) == 0
            and all(money(c.get("amountPaid")) == money(c.get("amount")) > 0
                    and not money(c.get("amountOutstanding")) for c in fees))
