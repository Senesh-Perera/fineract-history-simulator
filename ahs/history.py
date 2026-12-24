"""Random histories from a seed, playing them, and shrinking a failing one."""
import datetime
import random

from .loan import OPERATIONS, START, LoanUnderTest
from .model import CREDITS, Violation, money

AMOUNTS = [50, 100, 100.37, 155, 250, 400, 700]


def generate(seed, length=14, version="legacy"):
    """The same seed always gives the same history. Each step has an operation, an amount, how many days
    it is back-dated, a number used to pick a transaction or charge, and the day (from START) it runs on."""
    if version not in ("legacy", "v2"):
        raise ValueError(version)
    rng = random.Random(seed)
    amounts = random.Random(f"v2:{seed}")
    steps, day = [], 0
    for _ in range(length):
        op = rng.choices([o for o, _ in OPERATIONS], [w for _, w in OPERATIONS])[0]
        step = {"op": op, "amount": rng.choice(AMOUNTS), "back": rng.choice([0, 0, 0, 0, 1, 5, 12]), "pick": rng.randrange(6)}
        day += rng.choice([0, 0, 0, 1, 3, 10, 20])
        step["day"] = day
        if version == "v2":
            if op == "fee":
                step["fee_amount"] = amounts.randint(1, 2000) / 100
                step["pick"] = amounts.randrange(6)  # due today or 9..45 days later
            elif op == "creditBalanceRefund":
                step["refund_mode"] = amounts.choice(("cent", "half", "less_cent", "full"))
        steps.append(step)
    return steps


def plans_fee_refund(steps):
    """Cheap heuristic for the 600 initial disbursement. Only live replay proves eligibility."""
    paid = 0
    fee_seen = repayment_after_fee = False
    for step in steps:
        if step["op"] == "fee":
            fee_seen = True
        elif step["op"] == "repay":
            paid += money(step["amount"])
            repayment_after_fee = fee_seen
        elif step["op"] == "creditBalanceRefund" and repayment_after_fee and paid > 600:
            return True
    return False


def play(fineract, env, kind, steps, include_known=False, verify=None):
    """Play a history on a new loan. Returns (Violation or None, index of the failing step or number of steps).
    An optional verify callback checks the final loan after the last step.
    Each step gets 'result': True accepted, False refused (then 'refusal' has the server's answer), None did not apply."""
    fineract.set_business_date(START.isoformat())
    loan = LoanUnderTest(fineract, env, kind, include_known)
    current = 0
    for i, step in enumerate(steps):
        step.pop("refusal", None)
        step.pop("result", None)
        step.pop("observed", None)
        if step["day"] != current:
            current = step["day"]
            fineract.set_business_date((START + datetime.timedelta(current)).isoformat())
        try:
            step["result"] = loan.step(step, START + datetime.timedelta(current))
        except Violation as v:
            return v, i
        except RuntimeError as error:
            # Reading the loan back after a step was refused by the server (for example HTTP 500 on GET):
            # that is a Fineract failure too, so report it like a rule failure and let it be shrunk.
            return Violation("READ-FAILED-" + step["op"], str(error)[:400]), i
    return (verify(loan) if verify else None), len(steps)


def fields(error):
    # Older findings store only the exception text. Single-field rules identify
    # the field in their name. A closed loan may have several residual accounts.
    if error.fields:
        return error.fields
    if error.rule == "CLOSED-RECEIVABLE":
        return tuple(k for k in ("fee_receivable", "interest_receivable", "penalty_receivable") if k in error.detail)
    if error.rule == "OVERPAID-FEE-RECEIVABLE":
        return ("fee_receivable",)
    return ()


def signature(error, op):
    return error.rule, op, fields(error), tuple(sorted(error.directions.items()))


def saved_signature(item):
    error = Violation(item["rule"], item.get("failure", ""), item.get("fields", ()))
    error.directions = item.get("directions", {})
    if "directions" not in item and item.get("steps") and fields(error) == ("fee_receivable",):
        # Earlier v2 refund findings already stored the actual balance.
        balance = item["steps"][-1].get("observed", {}).get("fee_receivable")
        if balance is not None and item["rule"] in ("OVERPAID-FEE-RECEIVABLE", "CLOSED-RECEIVABLE"):
            error = Violation(error.rule, error.detail, fields(error), deltas={"fee_receivable": balance})
    return signature(error, item.get("op"))


def matches_saved(actual, expected):
    # Legacy findings may lack direction. Use this fallback only on initial replay.
    return actual[:3] == expected[:3] and (not expected[3] or actual[3] == expected[3])


def shrink(fineract, env, kind, steps, rule, include_known=False, budget=70, expected=None, confirmed=None):
    """Remove steps and simplify values while the same rule still fails at the same kind of step.
    Returns (shorter steps, number of replays, final failure text)."""
    steps = [dict(s) for s in steps]
    replays = 0

    v, i = play(fineract, env, kind, steps, include_known)
    if not v or v.rule != rule:
        return steps, replays, "NOT REPRODUCED"
    target = signature(v, steps[i]["op"])
    if expected and not matches_saved(target, expected):
        return steps, replays, "NOT REPRODUCED"

    def still_fails(candidate):
        # Several bugs can break the same rule (FINERACT-3595 and -3597 both fail GL-PRINCIPAL), so a
        # shorter history only counts if it also fails at the same operation. Otherwise shrinking could
        # swap the bug that was found for a different one.
        nonlocal replays
        if replays >= budget:
            return False
        candidate = [dict(s) for s in candidate]
        replays += 1
        v, j = play(fineract, env, kind, candidate, include_known)
        return (v is not None and j == len(candidate) - 1 and signature(v, candidate[j]["op"]) == target
                and all(s.get("result") is True for s in candidate[:j]))
    # Keep only steps up to the failure that actually did something.
    steps = [s for s in steps[:i + 1] if s.get("result") or s is steps[i]]

    changed = True
    while changed and replays < budget:
        changed = False
        for k in range(len(steps) - 2, -1, -1):          # try dropping each step (never the failing one)
            candidate = steps[:k] + steps[k + 1:]
            if still_fails(candidate):
                steps, changed = candidate, True
        for step in steps:                                # try plainer values
            for field, plain in (("back", 0), ("pick", 0), ("amount", 100)):
                if "refund_amount" in step and field in ("pick", "amount"):
                    continue
                if step[field] != plain:
                    old, step[field] = step[field], plain
                    if still_fails(steps):
                        changed = True
                    else:
                        step[field] = old
        same_day = [dict(s, day=0) for s in steps]         # try doing everything on one day
        if any(s["day"] for s in steps) and still_fails(same_day):
            steps, changed = same_day, True

    v, j = play(fineract, env, kind, steps, include_known)
    if not v or j != len(steps) - 1 or signature(v, steps[j]["op"]) != target or any(s.get("result") is not True for s in steps[:j]):
        return steps, replays, "NOT REPRODUCED"
    steps = steps[:j + 1]
    if confirmed is not None:
        confirmed.update(directions=v.directions, fields=list(fields(v)), op=steps[j]["op"])
    return steps, replays, str(v)


def describe(kind, steps):
    """Plain Given/When text for a shrunk failure, to be turned into an E2E scenario by hand."""
    lines = [f"Given a {kind.replace('_', ' ')} loan of 1000 approved and 600 disbursed on {START.isoformat()}"]
    for s in steps:
        when = (START + datetime.timedelta(s["day"])).isoformat()
        op = s["op"]
        detail = ""
        if op == "repay" or op in CREDITS[1:]:
            detail = f" amount {s['amount']}"
            if s["back"]:
                booked = START + datetime.timedelta(max(0, s["day"] - s["back"]))
                detail += f" dated {booked.isoformat()}"
        elif op in ("fee", "penalty"):
            amount = s.get("fee_amount", 10) if op == "fee" else 7
            due = START + datetime.timedelta(s["day"] + s["pick"] * 9)
            detail = f" amount {amount} due {due.isoformat()}"
        elif op == "waive_interest":
            detail = f" amount {round(s['amount'] / 50, 2)}"
        elif op == "creditBalanceRefund":
            detail = f" amount {s['refund_amount']}" if "refund_amount" in s else " (unresolved amount)"
        elif op in ("adjust", "disburse"):
            detail = f" amount {s['amount']}"
        elif op == "chargeback":
            detail = f" amount {s['chargeback_amount']}" if "chargeback_amount" in s else f" up to {s['amount']}"
        if op in ("waive_charge", "undo", "undo_previous", "adjust", "chargeback", "reAge"):
            detail += f" (pick {s['pick']})"
        lines.append(f"When on {when}: {op}{detail}")
    return "\n".join(lines)
