from collections import Counter
from unittest import TestCase
from unittest.mock import patch

from ahs import history, investigation, rules
from ahs.__main__ import alike, record_attempts
from ahs.examples import step
from ahs.model import Snapshot, Violation


def residual(amount):
    return Violation("OVERPAID-FEE-RECEIVABLE", f"fee receivable {amount}",
                     ["fee_receivable"], deltas={"fee_receivable": amount})


class ReproductionTests(TestCase):
    def setUp(self):
        self.item = dict(kind="progressive", op="creditBalanceRefund", seed=8, generator="v2",
                         rule="OVERPAID-FEE-RECEIVABLE", fields=["fee_receivable"],
                         steps=[step("fee"), dict(step("creditBalanceRefund"), refund_amount="10.00",
                                                  observed={"fee_receivable": "-7.00"})])

    @staticmethod
    def play(client, env, kind, steps, known):
        for action in steps:
            action["result"] = True
        return residual(-7 if len(steps) > 1 else 7), len(steps) - 1

    def test_count_realized_refunds_and_exclude_refusals(self):
        tried = Counter()
        action = dict(step("creditBalanceRefund"), credit_before="0.01", refund_mode="half", refund_amount="0.01")
        record_attempts(tried, [dict(action, result=True), dict(action, result=None), dict(action, result=False),
                                dict(action, result=True, credit_before="0.02")])
        self.assertEqual([tried["creditBalanceRefund", key] for key in ("done", "refused", "skipped", "partial", "full")],
                         [2, 1, 1, 1, 1])

    def test_focus_is_a_plan_filter_not_a_known_seed_list(self):
        fee, repay, refund = step("fee"), step("repay", amount=700), step("creditBalanceRefund")
        self.assertTrue(history.plans_fee_refund([fee, repay, refund]))
        self.assertTrue(history.plans_fee_refund([step("repay", amount=500), fee,
                                                 step("repay", amount=101), refund]))
        self.assertFalse(history.plans_fee_refund([repay, fee, refund]))
        self.assertFalse(history.plans_fee_refund([fee, refund, repay]))
        self.assertFalse(history.plans_fee_refund([fee, step("repay", amount=600), refund]))
        self.assertFalse(history.plans_fee_refund([repay, refund]))

    def test_sign_reversal_is_different_even_for_old_v2_findings(self):
        original = history.saved_signature(self.item)
        self.assertEqual(original, history.signature(residual(-3), self.item["op"]))
        self.assertNotEqual(original, history.signature(residual(7), self.item["op"]))
        self.assertEqual(len(alike([self.item, dict(self.item, directions={"fee_receivable": 1})])), 2)

    def test_variants_pin_direction_when_original_lacks_metadata(self):
        self.item["steps"][-1].pop("observed")
        with patch.object(history, "play", self.play):
            rows = list(investigation.run(None, None, self.item, 8))
        self.assertEqual(rows[0][1], "SAME")
        self.assertIn(("remove step 1", "DIFFERENT"), [r[:2] for r in rows])

    def test_same_rule_at_an_earlier_refund_is_different(self):
        self.item["steps"][0] = step("creditBalanceRefund")
        with patch.object(history, "play", return_value=(residual(-7), 0)):
            rows = list(investigation.run(None, None, self.item, 5))
        self.assertEqual([r[1] for r in rows], ["DIFFERENT"])

    def test_shrinking_does_not_flip_receivable(self):
        with patch.object(history, "play", self.play):
            result = history.shrink(None, None, "progressive", self.item["steps"], self.item["rule"])
        self.assertEqual(len(result[0]), 2)
        self.assertIn("-7", result[2])

    def test_journal_matching_ignores_ids_but_preserves_signs(self):
        def signature(tx, amounts):
            entries = [{"glAccountId": 1, "amount": abs(amount), "transactionId": f"L{tx+i}",
                        "entryType": {"value": "DEBIT" if amount > 0 else "CREDIT"}}
                       for i, amount in enumerate(amounts)]
            snapshot = Snapshot({"status": {"value": "Active"}}, entries)
            with self.assertRaises(Violation) as caught:
                rules.check(snapshot, {}, "progressive")
            return history.signature(caught.exception, "repay")
        self.assertEqual(signature(1, [1, -2]), signature(20, [-7, 4]))
        self.assertNotEqual(signature(1, [-2]), signature(20, [2]))
        self.assertNotEqual(signature(1, [-2]), signature(20, [-2, -2]))

    def test_schedule_direction_comes_from_actual_rule(self):
        def signature(principal):
            snapshot = Snapshot({"status": {"value": "Active"}, "summary": {"principalOutstanding": 600},
                                 "repaymentSchedule": {"periods": [{"period": 1, "principalOutstanding": principal}]}}, [])
            with self.assertRaises(Violation) as caught:
                rules.check(snapshot, {}, "progressive")
            return history.signature(caught.exception, "reAmortize")
        self.assertEqual(signature(450), signature(550))
        self.assertNotEqual(signature(450), signature(750))
