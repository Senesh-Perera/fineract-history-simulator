"""A loan under test: creates it, plays one step at a time, and checks what each step changed."""
import collections
import datetime
import json
import uuid
from decimal import Decimal, ROUND_DOWN

from . import known, model, rules
from .client import LOCALE
from .model import CREDITS, Violation, is_type, money

START = datetime.date(2026, 3, 1)

# Operations and how often each is picked.
OPERATIONS = [
    ("repay", 24), ("disburse", 8), ("undo", 14), ("undo_previous", 10), ("undo_last_disbursement", 5),
    ("fee", 6), ("penalty", 4), ("waive_interest", 3), ("waive_charge", 4),
    ("merchantIssuedRefund", 4), ("payoutRefund", 3), ("goodwillCredit", 4), ("interestPaymentWaiver", 3),
    ("chargeback", 6), ("creditBalanceRefund", 5), ("adjust", 6),
    ("writeoff", 2), ("undowriteoff", 2), ("charge-off", 3), ("undo-charge-off", 3),
    ("reAge", 3), ("undoReAge", 3), ("reAmortize", 3), ("undoReAmortize", 3),
    ("cob", 12), ("reprocess", 6),
]

# A step and the step that undoes it: doing both on the same day must leave the loan as it was.
UNDO_PAIRS = {"writeoff": "undowriteoff", "charge-off": "undo-charge-off", "reAge": "undoReAge", "reAmortize": "undoReAmortize"}


def refund_amount(step, available):
    """Saved concrete refunds take priority. Legacy steps keep the original cap and pick."""
    if "refund_amount" in step:
        return Decimal(str(step["refund_amount"]))
    if available <= 0:
        return Decimal(0)
    if "refund_mode" not in step:
        return available if step["pick"] % 2 else min(available, Decimal(str(step["amount"])))
    cent = Decimal("0.01")
    credit = available.quantize(cent, rounding=ROUND_DOWN)
    if credit <= cent:
        return credit
    return {"cent": cent, "half": (credit / 2).quantize(cent, rounding=ROUND_DOWN),
            "less_cent": credit - cent, "full": credit}[step["refund_mode"]]


def new_client(fineract):
    return fineract.ok("POST", "/clients", dict(
        LOCALE, officeId=1, legalFormId=1, firstname="history", lastname=uuid.uuid4().hex[:8],
        active=True, activationDate="2026-01-01", submittedOnDate="2026-01-01"))["clientId"]


class LoanUnderTest:
    def __init__(self, fineract, env, kind, include_known=False):
        """Approve 1000 and disburse 600 on START, on a new client, so histories never share balances."""
        self.fineract, self.env, self.kind, self.include_known = fineract, env, kind, include_known
        product = env["products"][kind]
        terms = {k: product["request"][k] for k in (
            "numberOfRepayments", "repaymentEvery", "repaymentFrequencyType", "interestRatePerPeriod", "amortizationType",
            "interestType", "interestCalculationPeriodType", "transactionProcessingStrategyCode")}
        day = START.isoformat()
        self.id = fineract.ok("POST", "/loans", dict(
            LOCALE, **terms, clientId=new_client(fineract), productId=product["id"], loanType="individual", principal=1000,
            loanTermFrequency=4, loanTermFrequencyType=2, submittedOnDate=day, expectedDisbursementDate=day,
            maxOutstandingLoanBalance=100000))["loanId"]
        fineract.ok("POST", f"/loans/{self.id}?command=approve",
                    dict(LOCALE, approvedOnDate=day, approvedLoanAmount=1000, expectedDisbursementDate=day))
        fineract.ok("POST", f"/loans/{self.id}?command=disburse", dict(LOCALE, actualDisbursementDate=day, transactionAmount=600))
        self.previous = None  # (transaction id, snapshot before it, marker after it, day, operation) of the last undoable step
        self.snapshot = self.read()

    def read(self):
        return model.read(self.fineract, self.id)

    def check(self, snapshot):
        rules.check(snapshot, self.env["gl"], self.kind)

    def step(self, step, today):
        """Play one step. Returns True if Fineract accepted it, False if it refused, None if it did not apply.
        Raises Violation if a rule fails."""
        f, before, op = self.fineract, self.snapshot, step["op"]
        loan, tx = f"/loans/{self.id}", f"/loans/{self.id}/transactions"
        day = max(START, today - datetime.timedelta(step["back"]))   # some steps are back-dated
        active = before.active()
        target = None
        if not self.include_known and known.skip(op, self.kind, before, today, step["amount"]):
            return None

        amount = dict(LOCALE, transactionDate=day.isoformat(), transactionAmount=step["amount"])
        if op in CREDITS[1:]:
            status, body = f.request("POST", f"{tx}?command={op}", amount)
        elif op == "repay":
            status, body = f.request("POST", f"{tx}?command=repayment", amount)
        elif op == "disburse":
            status, body = f.request("POST", f"{loan}?command=disburse",
                                     dict(LOCALE, actualDisbursementDate=today.isoformat(), transactionAmount=step["amount"]))
        elif op in ("fee", "penalty"):
            due = today + datetime.timedelta(step["pick"] * 9)
            status, body = f.request("POST", f"{loan}/charges", dict(
                LOCALE, chargeId=self.env["fee_charge" if op == "fee" else "penalty_charge"],
                amount=step.get("fee_amount", 10) if op == "fee" else 7, dueDate=due.isoformat()))
        elif op == "waive_interest":
            status, body = f.request("POST", f"{tx}?command=waiveinterest",
                                     dict(amount, transactionDate=today.isoformat(), transactionAmount=round(step["amount"] / 50, 2)))
        elif op == "waive_charge":
            open_charges = [c for c in before.charges if money(c.get("amountOutstanding")) > 0]
            if not open_charges:
                return None
            charge = open_charges[step["pick"] % len(open_charges)]
            status, body = f.request("POST", f"{loan}/charges/{charge['id']}?command=waive", {})
        elif op == "undo_last_disbursement":
            status, body = f.request("POST", f"{loan}?command=undolastdisbursal", {})
        elif op == "creditBalanceRefund":
            refund = refund_amount(step, before.overpaid)
            step["credit_before"] = str(before.overpaid)
            step["refund_amount"] = str(refund)
            if refund <= 0 or refund > before.overpaid:
                return None
            status, body = f.request("POST", f"{tx}?command={op}",
                                     dict(LOCALE, transactionDate=today.isoformat(), transactionAmount=float(refund)))
        elif op in ("writeoff", "charge-off"):
            status, body = f.request("POST", f"{tx}?command={op}", dict(LOCALE, transactionDate=today.isoformat()))
        elif op == "undowriteoff":
            status, body = f.request("POST", f"{tx}?command={op}", dict(LOCALE, transactionDate=today.isoformat()))
        elif op in ("undo-charge-off", "undoReAge", "undoReAmortize", "reAmortize"):
            status, body = f.request("POST", f"{tx}?command={op}", {})
        elif op == "reAge":
            start = today + datetime.timedelta(step["pick"] * 5)
            status, body = f.request("POST", f"{tx}?command=reAge", dict(
                LOCALE, frequencyNumber=1, frequencyType="MONTHS", startDate=start.isoformat(), numberOfInstallments=1 + step["pick"]))
        elif op == "cob":
            status, body = f.request("POST", "/jobs/LOAN_COB/inline", {"loanIds": [self.id]})
        elif op == "reprocess":
            status, body = f.request("POST", f"/internal/cob/loan-reprocess/{self.id}", {})
        elif op == "chargeback":
            payments = [t for t in active if is_type(t, *CREDITS)]
            if not payments:
                return None
            payment = payments[step["pick"] % len(payments)]
            step["chargeback_amount"] = min(step["amount"], payment["amount"])
            status, body = f.request("POST", f"{tx}/{payment['id']}?command=chargeback",
                                     {"locale": "en", "transactionAmount": step["chargeback_amount"]})
        else:  # undo, undo_previous, adjust
            if op == "adjust":
                candidates = [t for t in active if is_type(t, "repayment")]
            else:
                candidates = [t for t in active if is_type(t, *CREDITS, "waiveInterest", "creditBalanceRefund", "chargeback")]
            if op == "undo_previous":
                candidates = [t for t in candidates if self.previous and t["id"] == self.previous[0]]
            if not candidates:
                return None
            target = candidates[step["pick"] % len(candidates)]
            status, body = f.request("POST", f"{tx}/{target['id']}?command=undo", dict(
                LOCALE, transactionDate=model.to_date(target["date"]).isoformat(),
                transactionAmount=step["amount"] if op == "adjust" else 0))
            if op == "adjust":
                target = None   # an adjustment replaces the transaction, so the undo rules do not apply

        failure = model.response_failure(op, status, body)
        if failure:
            raise failure
        if status >= 300:
            text = json.dumps(body)
            # A refused step changes nothing.
            after = self.read()
            journal_changed = after.journal_entries() != before.journal_entries()
            if after.balances() != before.balances() or len(after.transactions) != len(before.transactions) or journal_changed:
                raise Violation("REFUSED-CHANGED-" + op,
                                f"{before.balances()} -> {after.balances()}"
                                f"{', journal changed' if journal_changed else ''}: {text[:200]}",
                                before.changed_fields(after) + (["journal"] if journal_changed else []))
            step["refusal"] = f"HTTP {status} {text[:300]}"
            return False

        step["result"] = True  # accepted even if a subsequent check raises
        after = self.snapshot = self.read()
        if op == "creditBalanceRefund":
            totals = rules.ledger(after, self.env["gl"])[0]
            step["observed"] = {"credit": str(after.overpaid), "status": after.status,
                                "fee_receivable": str(totals["fee_receivable"]),
                                "fee_income": str(-totals["fee_income"])}
        same_day = self.previous and self.previous[3] == today

        if op == "reprocess":
            # Reprocessing a loan does not change it (interest on recalculating products excepted).
            self.previous = None
            changed = after.balances() != before.balances() and self.kind != "progressive_recalc"
            if changed or after.balances()[0] != before.balances()[0] or after.money_transactions() != before.money_transactions():
                raise Violation("REPROCESS-CHANGES", f"{before.balances()} -> {after.balances()}; "
                                f"lost {dict(before.money_transactions() - after.money_transactions())} "
                                f"gained {dict(after.money_transactions() - before.money_transactions())}",
                                before.changed_fields(after))

        self.check(after)
        if op == "creditBalanceRefund" and after.status == "Overpaid" and after.overpaid > 0:
            product = self.env["products"][self.kind]["request"]
            if product.get("accountingRule") == 3 and rules.fees_paid(before) and rules.fees_paid(after):
                balance = totals["fee_receivable"]
                if balance:
                    raise Violation("OVERPAID-FEE-RECEIVABLE",
                                    f"overpaid {after.overpaid}, fee receivable {balance}", ["fee_receivable"],
                                    deltas={"fee_receivable": balance})

        # Close of business never removes transactions.
        if op == "cob" and before.money_transactions() - after.money_transactions():
            raise Violation("COB-KEEPS-TRANSACTIONS", str(dict(before.money_transactions() - after.money_transactions())))

        if target:
            undone = (target["type"]["code"].split(".")[-1], model.to_date(target["date"]).isoformat(), str(money(target["amount"])))
            gone = before.money_transactions() - after.money_transactions()
            # Undoing a transaction removes that transaction and nothing else.
            if gone != collections.Counter([undone]) and not is_type(target, "chargeback"):
                waiver_side_effect = all(k == undone or k[0] == "waiver" for k in gone) and undone in gone
                if self.include_known or not waiver_side_effect:
                    raise Violation("UNDO-ONLY", f"removed {dict(gone)}, expected only {undone}")
            # Undoing the step just made, on the same day, restores the balances from before it.
            if same_day and self.previous[0] == target["id"] and self.previous[2] == before.marker() \
                    and self.previous[1].balances() != after.balances():
                if self.include_known or not known.undo_restore_exception(self.kind, active):
                    raise Violation("UNDO-RESTORES-" + self.previous[4],
                                    f"{self.previous[1].balances()} -> {after.balances()}",
                                    self.previous[1].changed_fields(after))

        if op == "undo_last_disbursement":
            # Undoing the last tranche removes only disbursements.
            lost = [k for k in before.money_transactions() - after.money_transactions() if "isbursement" not in k[0]]
            if lost:
                raise Violation("UNDO-LAST-DISBURSEMENT-ONLY", str(lost))

        if self.previous and op == UNDO_PAIRS.get(self.previous[4]) and same_day and self.previous[2] == before.marker() \
                and self.previous[1].balances() != after.balances():
            raise Violation("PAIR-RESTORES-" + self.previous[4],
                            f"{self.previous[1].balances()} -> {after.balances()}",
                            self.previous[1].changed_fields(after))

        undoable = op not in ("undo", "undo_previous", "cob", "reprocess", "undo_last_disbursement", "adjust")
        self.previous = (body.get("resourceId"), before, after.marker(), today, op) if undoable else None
        return True
