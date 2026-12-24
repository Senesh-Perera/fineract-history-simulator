"""Small FINERACT-3006 replay matrix. Each case owns one new loan."""
import datetime

from . import examples, rules
from .loan import LoanUnderTest, START
from .model import Violation, money


def values(loan):
    s = loan.snapshot
    gl = rules.ledger(s, loan.env["gl"])[0]
    adjustments = sum(1 for t in s.active() if t["type"].get("accrualAdjustment")
                      or t["type"].get("code", "").lower().endswith("accrualadjustment")
                      or t["type"].get("value", "").lower() == "accrual adjustment")
    return s.status, s.overpaid, gl["fee_receivable"], -gl["fee_income"], adjustments


def describe(state):
    status, credit, receivable, income, adjustments = state
    return (f"{status}, credit={credit}, receivable={receivable}, "
            f"income={income}, adjustments={adjustments}")


def run(fineract, env, example):
    """Stop at the first difference. An incomplete setup cannot establish a refund failure."""
    trace = []
    where = "setup"
    try:
        fineract.set_business_date(START.isoformat())
        loan = LoanUnderTest(fineract, env, example["kind"], include_known=True)
        if env["products"][loan.kind]["request"].get("accountingRule") != 3:
            return "INVALID", "requires periodic accrual"
        current = START
        for i, original in enumerate(example["steps"], 1):
            step = dict(original)
            op = step["op"]
            where = f"loan {loan.id} step {i} {op}"
            today = START + datetime.timedelta(days=step["day"])
            if current != today:
                fineract.set_business_date(today.isoformat())
                current = today
            before = loan.snapshot
            refund = op == "creditBalanceRefund"
            if refund:
                credit = before.overpaid
                remaining = 0 if step["pick"] else credit - money(step["amount"])
                if credit <= 0 or (not step["pick"] and remaining <= 0) or not rules.fees_paid(before):
                    return "INVALID", f"{where} requires paid fees and sufficient credit, {describe(values(loan))}"
                status = "Overpaid" if remaining else "Closed (obligations met)"
                expected = status, remaining, 0, 20, 0
            try:
                accepted = loan.step(step, today)
            except Violation as error:
                if loan.snapshot is before:
                    return "ERROR", f"{where} {error}"
                detail = f"{where} {error}, {describe(values(loan))}"
                if refund:
                    detail += f" expected {describe(expected)}"
                return ("FAIL" if refund else "INVALID"), detail
            if not accepted:
                return "INVALID", f"{where} {step.get('refusal', 'skipped')}"
            if op == "repay":
                s = loan.snapshot
                due = [money(p.get("feeChargesDue")) for p in s.periods if p.get("feeChargesDue")]
                setup = values(loan)
                if (due != example["installments"] or not rules.fees_paid(s) or s.overpaid <= 0
                        or setup != ("Overpaid", s.overpaid, 0, 20, 0)):
                    return "INVALID", f"{where} fees by installment={due}, {describe(setup)}"
            if refund:
                actual = values(loan)
                trace.append(f"{where} {describe(actual)}")
                if actual != expected:
                    return "FAIL", f"{trace[-1]} expected {describe(expected)}"
        return "PASS", " / ".join(trace)
    except (RuntimeError, OSError, KeyError, ValueError) as error:
        return "ERROR", f"{where} {error}"


def variants():
    for fees in ((13, 7), (7, 13)):
        for same in (False, True):
            for partial in (True, False):
                label = f"{fees[0]}+{fees[1]} {'same' if same else 'different'} {'partial+rest' if partial else 'full'}"
                yield label, examples.refund_3006(fees, same, partial)
