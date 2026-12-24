"""Bounded, one-change replays of one saved finding."""
from decimal import Decimal
from http.client import HTTPException
from itertools import islice

from . import history


def variants(steps):
    """Prefer the trigger, then fee order and placement, then earlier inputs."""
    fees = [i for i, s in enumerate(steps) if s["op"] == "fee" and s.get("result", True)]

    def amounts(i):
        s = steps[i]
        key = {"fee": "fee_amount", "creditBalanceRefund": "refund_amount",
               "repay": "amount", "disburse": "amount", "adjust": "amount"}.get(s["op"])
        if not s.get("result", True) or not key or (key == "refund_amount" and not s.get(key)):
            return
        amount = Decimal(str(s.get(key, 10)))
        for delta in (-1, 1):
            new = amount + Decimal(delta) / 100
            if amount > 0 and new > 0:
                changed = dict(s)
                changed[key] = str(new) if key == "refund_amount" else float(new)
                yield f"step {i+1} {key}={new}", steps[:i] + [changed] + steps[i+1:]

    yield from amounts(len(steps) - 1)
    if len(fees) >= 2:
        a, b = fees[-2:]
        left, right = (steps[i].get("fee_amount", 10) for i in (a, b))
        if left != right:
            swapped = list(steps)
            swapped[a] = dict(steps[a], fee_amount=right)
            swapped[b] = dict(steps[b], fee_amount=left)
            yield f"swap fees {a+1}/{b+1}", swapped
    for i in reversed(fees):
        changed = dict(steps[i], pick=0 if steps[i]["pick"] else 4)
        yield f"step {i+1} fee due +{changed['pick'] * 9}d", steps[:i] + [changed] + steps[i+1:]
    for i in reversed(range(len(steps) - 1)):
        yield f"remove step {i+1}", steps[:i] + steps[i+1:]
        yield from amounts(i)


def run(fineract, env, item, limit):
    """Replay first. Freeze resolved amounts before creating independent variants."""
    target = history.saved_signature(item)

    def replay(source, *, original=False):
        nonlocal target
        steps = [dict(s) for s in source]
        try:
            failure, stop = history.play(fineract, env, item["kind"], steps, item.get("include_known", False))
        except (RuntimeError, OSError, HTTPException, ValueError, KeyError) as error:
            return "ERROR", str(error), []
        played = steps[:stop+1]
        if failure and failure.rule.startswith(("SERVER-ERROR-", "READ-FAILED-")):
            return "ERROR", f"step {stop+1} {failure}", []
        for i, step in enumerate(played):
            # Legacy histories did not mark the triggering step as accepted.
            if failure and i == stop and "result" not in step:
                continue
            expected = source[i].get("result", True)
            if expected is not step.get("result"):
                reason = step.get("refusal", "accepted" if step.get("result") else "skipped")
                if "refund_amount" in step:
                    reason += f" amount={step['refund_amount']} credit={step.get('credit_before')}"
                return "INVALID", f"step {i+1} {step['op']} {reason} (expected result {expected})", []
        last = played[-1]
        detail = f"step {len(played)} {last['op']} {failure or ''} {last.get('observed', '')}"
        refused = [i+1 for i, s in enumerate(played) if s.get("result") is False]
        skipped = [i+1 for i, s in enumerate(played) if s.get("result") is None]
        if refused or skipped:
            detail += f" recorded refusals={refused} skips={skipped}"
        if failure and failure.rule.startswith("REFUSED-"):
            return "INVALID", detail, []
        if not failure:
            return "PASS", detail, played
        actual = history.signature(failure, last["op"])
        # A shorter candidate must still reach its final operation. An earlier
        # failure of the same kind is not proof that the original trigger survived.
        if len(played) != len(source) or not (history.matches_saved(actual, target) if original else actual == target):
            return "DIFFERENT", detail, played
        if original:
            target = actual  # Pin direction on first reproduction of a legacy finding.
        return "SAME", detail, played

    source = item["steps"]
    if not source:
        yield "original", "INVALID", "empty finding"
        return
    # Older search files included the unexecuted tail. The first step without
    # a result immediately after the recorded prefix was the failing operation.
    if "generator" not in item and any("result" in s for s in source):
        for i, s in enumerate(source):
            if "result" not in s:
                source = source[:i+1]
                break
    outcome, detail, original = replay(source, original=True)
    yield "original", outcome, detail
    if outcome == "SAME":
        for label, candidate in islice(variants(original), limit):
            outcome, detail, _ = replay(candidate)
            yield label, outcome, detail
