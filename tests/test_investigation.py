from copy import deepcopy
from decimal import Decimal
from unittest import TestCase
from unittest.mock import Mock, patch

from ahs import history, investigation
from ahs.examples import step
from ahs.loan import LoanUnderTest, START, refund_amount
from ahs.model import Snapshot, Violation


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


def closed(field):
    return Violation("CLOSED-RECEIVABLE", f"closed loan left {{'{field}': '-7'}}", [field])


class Investigation(TestCase):
    def setUp(self):
        self.item = {"kind": "progressive", "rule": "CLOSED-RECEIVABLE", "op": "creditBalanceRefund",
                     "fields": ["fee_receivable"], "steps": [step("fee"), step("repay", amount=700),
                     dict(step("creditBalanceRefund"), refund_amount="49.70")]}

    def test_original_first_bounded_and_unchanged(self):
        before = deepcopy(self.item)
        def play(f, env, kind, steps, known):
            for s in steps:
                s["result"] = True
            amount = steps[-1]["refund_amount"]
            if amount == "49.69":
                return closed("interest_receivable"), 2
            if amount == "49.71":
                steps[-1]["result"] = None
                return None, 3
            return closed("fee_receivable"), 2

        with patch.object(history, "play", play):
            rows = list(investigation.run(None, None, self.item, 2))
        self.assertEqual(rows[0][0], "original")
        self.assertEqual([r[1] for r in rows], ["SAME", "DIFFERENT", "INVALID"])
        self.assertEqual(before, self.item)

    def test_stop_if_original_does_not_reproduce(self):
        for result, expected in ((RuntimeError("setup"), "ERROR"),
                                 ((closed("fee_receivable"), 0), "DIFFERENT"),
                                 ((Violation("READ-FAILED-fee", "500"), 0), "ERROR")):
            with patch.object(history, "play", side_effect=[result]):
                rows = list(investigation.run(None, None, self.item, 8))
            self.assertEqual([r[1] for r in rows], [expected])

    def test_different_receivable_cannot_shrink(self):
        def play(f, env, kind, steps, known):
            for s in steps:
                s["result"] = True
            return closed("fee_receivable" if steps[0]["op"] == "fee" else "interest_receivable"), len(steps)-1

        with patch.object(history, "play", play):
            short, count, detail = history.shrink(None, None, "progressive", self.item["steps"],
                                                  self.item["rule"], budget=10)
            self.assertEqual([s["op"] for s in short], ["fee", "creditBalanceRefund"])
            self.assertLessEqual(count, 10)
            self.assertIn("fee_receivable", detail)
            self.assertEqual(short[-1]["refund_amount"], "49.70")

    def test_original_replay_pass_and_refusal(self):
        for result, status in ((True, "PASS"), (False, "INVALID"), (None, "INVALID")):
            def play(f, env, kind, steps, known):
                for s in steps:
                    s["result"] = result
                return None, len(steps)
            with patch.object(history, "play", play):
                rows = list(investigation.run(None, None, self.item, 8))
            self.assertEqual([r[1] for r in rows], [status])

    def test_old_file_stops_at_trigger_and_uses_field_from_detail(self):
        self.item.pop("fields")
        self.item["failure"] = str(closed("fee_receivable"))
        for s in self.item["steps"][:2]:
            s["result"] = True
        self.item["steps"].append(step("writeoff"))
        with patch.object(history, "play", return_value=(closed("fee_receivable"), 2)) as play:
            rows = list(investigation.run(None, None, self.item, 0))
        self.assertEqual(len(play.call_args.args[3]), 3)
        self.assertEqual(rows[0][1], "SAME")

    def test_same_op_different_fields_on_final_recheck(self):
        def play(f, env, kind, steps, known):
            for s in steps:
                s["result"] = True
            return closed(next(fields)), len(steps)-1
        fields = iter(["fee_receivable", "interest_receivable"])
        with patch.object(history, "play", play):
            result = history.shrink(None, None, "progressive", self.item["steps"], self.item["rule"], budget=0)
        self.assertEqual(result[2], "NOT REPRODUCED")

    def test_fee_variants_are_independent(self):
        source = [dict(step("fee"), fee_amount=3), dict(step("fee", pick=3), fee_amount=6),
                  dict(step("creditBalanceRefund"), refund_amount="4.00")]
        original = deepcopy(source)
        cases = dict(investigation.variants(source))
        self.assertEqual([s["fee_amount"] for s in cases["swap fees 1/2"][:2]], [6, 3])
        self.assertEqual(cases["step 2 fee due +0d"][1]["pick"], 0)
        self.assertEqual(cases["step 3 refund_amount=3.99"][-1]["refund_amount"], "3.99")
        self.assertEqual(len(cases["remove step 2"]), 2)
        self.assertEqual(source, original)
