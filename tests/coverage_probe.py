"""Offline coverage probe. Each refund independently starts with 49.70."""
from collections import Counter
from decimal import Decimal

from ahs.history import generate
from ahs.loan import refund_amount


def measure(version):
    fees, placements, refunds = Counter(), Counter(), Counter()
    credit = Decimal("49.70")
    for seed in range(1, 10001):
        for step in generate(seed, 14, version):
            if step["op"] == "fee":
                fees[step.get("fee_amount")] += 1
                placements[step["pick"] * 9] += 1
            if step["op"] == "creditBalanceRefund":
                amount = refund_amount(step, credit)
                refunds[(step.get("refund_mode", "legacy"), str(amount))] += 1
    print(version, "fees", sum(fees.values()), "overrides", sum(fees.values()) - fees[None],
          "distinct overrides", len(set(fees) - {None}), "due offsets", sorted(placements.items()))
    print("refunds", sum(refunds.values()), sorted(refunds.items()))


def candidates():
    """Select plans by inputs only, before any calls to the server."""
    for seed in range(100, 100001):
        fees = repayments = 0
        paid_after_fees = False
        for step in generate(seed, 14, "v2"):
            if step["op"] == "fee":
                fees += 1
            if step["op"] == "repay":
                repayments += step["amount"]
                paid_after_fees |= fees >= 2
            if (step.get("refund_mode") in ("cent", "half", "less_cent")
                    and repayments >= 700 and paid_after_fees):
                yield seed
                break


if __name__ == "__main__":
    from itertools import islice
    print("Targeted seed sample", list(islice(candidates(), 16)))
    for version in ("legacy", "v2"):
        measure(version)
