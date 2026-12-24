from collections import Counter
from unittest import TestCase

from ahs import history
from ahs.__main__ import record_attempts
from ahs.examples import step


class ReproductionTests(TestCase):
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
