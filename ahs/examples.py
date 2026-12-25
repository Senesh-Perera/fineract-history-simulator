"""Fixed histories for reported problems, with plain controls. `python -m ahs replay` plays them and compares
the rule that fails with `expect` (None means the history must pass every rule)."""


from .model import ITERATION_LIMIT


def step(op, day=0, amount=100, back=0, pick=0):
    return {"op": op, "day": day, "amount": amount, "back": back, "pick": pick}


EXAMPLES = {
    "3595-writeoff-after-payment": {
        "ticket": "FINERACT-3595", "kind": "cumulative", "expect": "GL-PRINCIPAL",
        "directions": {"loan_portfolio": -1},
        "steps": [step("repay", 31, 155), step("writeoff", 100)],
    },
    "3595-control-progressive": {
        "ticket": "FINERACT-3595", "kind": "progressive", "expect": None,
        "steps": [step("repay", 31, 155), step("writeoff", 100)],
    },
    "3596-waive-then-overpay": {
        "ticket": "FINERACT-3596", "kind": "progressive", "expect": "GL-OVERPAID",
        "directions": {"overpayment": 1},
        "steps": [step("waive_interest", 40, 250), step("repay", 45, 700)],
    },
    "3596-control-cumulative": {
        "ticket": "FINERACT-3596", "kind": "cumulative", "expect": None,
        "steps": [step("waive_interest", 40, 250), step("repay", 45, 700)],
    },
    "3597-chargeback-then-disburse": {
        "ticket": "FINERACT-3597", "kind": "progressive", "expect": "SCHEDULE-principalOutstanding",
        "directions": {"principalOutstanding": -1},
        "steps": [step("repay", 31, 155), step("chargeback", 35, 155), step("disburse", 40)],
    },
    "3597-chargeback-refund-adjust": {
        "ticket": "FINERACT-3597", "kind": "progressive", "expect": "GL-PRINCIPAL",
        "directions": {"loan_portfolio": 1},
        "steps": [step("repay", 31, 155), step("chargeback", 35, 155), step("repay", 40, 700),
                  step("creditBalanceRefund", 41, pick=1), step("adjust", 45, 100, pick=1)],
    },
    "3597-control-no-chargeback": {
        "ticket": "FINERACT-3597", "kind": "progressive", "expect": None,
        "steps": [step("repay", 31, 155), step("disburse", 40)],
    },
    "3614-reamortize-then-repay": {
        "ticket": "FINERACT-3614", "kind": "progressive_recalc", "expect": "SERVER-ERROR-repay",
        "diagnostic": ITERATION_LIMIT,
        "steps": [step("repay", 42), step("reAmortize", 42), step("repay", 63, 700)],
    },
    "3614-control-no-reamortize": {
        "ticket": "FINERACT-3614", "kind": "progressive_recalc", "expect": None,
        "steps": [step("repay", 42), step("repay", 63, 700)],
    },
}


# Seed 28 originally failed CLOSED-RECEIVABLE with fee receivable -10.
# These are regression checks for the correct state on develop 94ea7ca5c0.
# The fee operation posts 10. A refund with pick=1 returns the full credit.
def fee_refund(kind="progressive", days=(30, 61), refund_day=64):
    return {
        "ticket": "seed 28",
        "kind": kind,
        "expect": None,
        "fee_income": 10 * len(days),
        "steps": [step("fee", d, 10) for d in days]
                 + [step("repay", 64, 700), step("creditBalanceRefund", refund_day, pick=1)],
    }


def verify_fee_refund(loan, expected_income):
    from .model import Violation
    from . import rules

    s = loan.snapshot
    totals = rules.ledger(s, loan.env["gl"])[0]
    actual = totals["fee_receivable"], -totals["fee_income"]
    if s.status != "Closed (obligations met)" or s.overpaid or actual != (0, expected_income):
        return Violation("FEE-REFUND-STATE", f"{s.status}, overpaid {s.overpaid}, receivable/income {actual}")


EXAMPLES.update({
    "fee-refund-two": fee_refund(),
    "fee-refund-recalc": fee_refund("progressive_recalc"),
    "fee-refund-next-day": fee_refund(refund_day=65),
    "fee-refund-first-only": fee_refund(days=(30,)),
    "fee-refund-second-only": fee_refund(days=(61,)),
    "fee-refund-cumulative": fee_refund("cumulative"),
})


def refund_3006(fees=(13, 7), same=False, partial=True):
    steps = [dict(step("fee", day, amount), fee_amount=amount)
             for day, amount in zip((30, 30 if same else 61), fees)]
    steps.append(step("repay", 64, 700))
    if partial:
        steps.append(step("creditBalanceRefund", 64, 10))
    steps.append(step("creditBalanceRefund", 64, pick=1))
    return {"ticket": "FINERACT-3006", "kind": "progressive", "expect": None,
            "installments": [sum(fees)] if same else list(fees), "steps": steps}


EXAMPLES.update({
    "3006-partial-remaining": refund_3006(),
    "3006-full": refund_3006(partial=False),
})
