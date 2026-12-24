from decimal import Decimal
from unittest import TestCase
from unittest.mock import Mock

from ahs import history
from ahs.examples import step
from ahs.loan import LoanUnderTest, START, refund_amount
from ahs.model import Snapshot


class Generation(TestCase):
    def test_versions(self):
        for seed in range(40):
            legacy = history.generate(seed)
            self.assertEqual(legacy, history.generate(seed, version="legacy"))
            v2 = history.generate(seed, version="v2")
            self.assertEqual(v2, history.generate(seed, version="v2"))
            self.assertEqual([s["op"] for s in legacy], [s["op"] for s in v2])
            for old, new in zip(legacy, v2):
                self.assertNotIn("fee_amount", old)
                self.assertNotIn("refund_mode", old)
                if new["op"] == "fee":
                    self.assertTrue(0 < new["fee_amount"] <= 20)
                    self.assertIn(new["pick"], range(6))
                elif new["op"] == "creditBalanceRefund":
                    self.assertIn(new["refund_mode"], ("cent", "half", "less_cent", "full"))
                else:
                    self.assertEqual(old, new)

    def test_cents_and_small_balances(self):
        for credit, amounts in (("0", [0]*4), ("0.009", [0]*4), ("0.01", [1]*4),
                                ("0.02", [1, 1, 1, 2]), ("0.05", [1, 2, 4, 5]),
                                ("49.70", [1, 2485, 4969, 4970])):
            for mode, cents in zip(("cent", "half", "less_cent", "full"), amounts):
                self.assertEqual(refund_amount({"refund_mode": mode}, Decimal(credit)), Decimal(cents)/100)

    def test_frozen_and_legacy(self):
        s = step("creditBalanceRefund", amount=10)
        self.assertEqual(refund_amount(s, Decimal("49.70")), 10)
        s["pick"] = 1
        self.assertEqual(refund_amount(s, Decimal("49.70")), Decimal("49.70"))
        s.update(refund_mode="half", refund_amount="24.85")
        self.assertEqual(refund_amount(s, Decimal("99")), Decimal("24.85"))


    def test_accepted_refund_frozen_across_json_even_if_credit_changes(self):
        import json
        loan = LoanUnderTest.__new__(LoanUnderTest)
        loan.fineract = Mock()
        loan.fineract.request.return_value = 200, {}
        loan.id, loan.previous, loan.include_known = 1, None, True
        loan.kind = "progressive"
        loan.env = {"gl": {}, "products": {"progressive": {"request": {"accountingRule": 3}}}}
        loan.check = Mock()

        def snapshot(credit):
            return Snapshot({"totalOverpaid": credit, "status": {"value": "Overpaid"}}, [])

        loan.snapshot = snapshot(49.70)
        loan.read = Mock(return_value=snapshot(24.85))
        action = dict(step("creditBalanceRefund"), refund_mode="half")
        self.assertTrue(loan.step(action, START))
        self.assertEqual(action["refund_amount"], "24.85")
        self.assertEqual(action["observed"]["credit"], "24.850000")
        saved = json.loads(json.dumps(action))
        loan.snapshot = snapshot(100)
        loan.step(saved, START)
        self.assertEqual(loan.fineract.request.call_args.args[2]["transactionAmount"], 24.85)
        loan.snapshot = snapshot(1)
        self.assertIsNone(loan.step(saved, START))
        self.assertEqual(loan.fineract.request.call_count, 2)
