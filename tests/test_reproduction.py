import json
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ahs import history, investigation, rules
from ahs.__main__ import alike, build_parser, record_attempts, shrink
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

    def test_shrunk_output_is_replayable_and_does_not_clobber_input(self):
        with TemporaryDirectory() as folder:
            src, dst = Path(folder)/"findings.json", Path(folder)/"short.json"
            raw = json.dumps([self.item])
            src.write_text(raw)
            args = build_parser().parse_args(["shrink", str(src), "--output", str(dst)])
            with patch("ahs.__main__.connect", return_value=(None, None)), patch.object(history, "play", self.play):
                with patch("builtins.print"):
                    shrink(args)
                saved, = json.loads(dst.read_text())
                self.assertEqual(saved["directions"], {"fee_receivable": -1})
                self.assertEqual(next(investigation.run(None, None, saved, 0))[1], "SAME")
                for path in (src, dst):
                    args.output = str(path)
                    with self.assertRaisesRegex(SystemExit, "already exists"):
                        shrink(args)
                self.assertEqual(src.read_text(), raw)

    def test_report_distinguishes_operation_day_and_payment_date(self):
        text = history.describe("progressive_recalc", [
            step("charge-off", 23, 100), step("repay", 30, 700),
            dict(step("chargeback", 53, 400), chargeback_amount=100), step("repay", 56, 100, back=12)])
        self.assertIn("2026-03-24: charge-off\n", text)
        self.assertIn("chargeback amount 100", text)
        self.assertIn("2026-04-26: repay amount 100 dated 2026-04-14", text)

    def test_journal_names_affected_transaction_and_sums_entries(self):
        entries = [{"glAccountId": 1, "amount": amount, "transactionId": "L9", "entryType": {"value": kind}}
                   for amount, kind in ((100, "DEBIT"), (100, "CREDIT"), (0.01, "CREDIT"), (0.54, "CREDIT"))]
        tx = {"id": 9, "type": {"code": "loanTransactionType.chargeback"}, "date": [2026, 4, 23]}
        snapshot = Snapshot({"status": {"value": "Active"}, "transactions": [tx]}, entries)
        with self.assertRaises(Violation) as caught:
            rules.check(snapshot, {}, "progressive_recalc")
        self.assertIn("L9 chargeback dated 2026-04-23", caught.exception.detail)
        self.assertIn("debits 100.000000, credits 100.550000, difference -0.550000", caught.exception.detail)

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
