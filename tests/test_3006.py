from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch

from ahs import examples, refunds
from ahs.loan import LoanUnderTest, START
from ahs.model import Snapshot, Violation


def state(credit=49.70, receivable=0, income=20, adjustment=False):
    journal = [{"glAccountId": i, "amount": abs(n), "transactionId": "L1",
                "entryType": {"value": "CREDIT" if n < 0 else "DEBIT"}}
               for i, n in ((1, receivable), (2, -income))]
    return Snapshot({
        "status": {"value": "Overpaid" if credit else "Closed (obligations met)"},
        "totalOverpaid": credit, "summary": {"feeChargesOutstanding": 0},
        "repaymentSchedule": {"periods": [{"period": 1, "feeChargesDue": 13}, {"period": 2, "feeChargesDue": 7}]},
        "charges": [{"amount": n, "amountPaid": n, "amountOutstanding": 0} for n in (13, 7)],
        "transactions": [{"id": 1, "type": {"code": "loanTransactionType.accrualAdjustment"}}] if adjustment else [],
    }, journal)


class RefundTests(TestCase):
    def setUp(self):
        self.product = {"accountingRule": 3}
        self.env = {"products": {"progressive": {"request": self.product}}, "fee_charge": 4,
                    "gl": {"fee_receivable": 1, "fee_income": 2}}
        loan = self.loan = LoanUnderTest.__new__(LoanUnderTest)
        loan.env, loan.kind, loan.id = self.env, "progressive", 1
        loan.include_known, loan.previous = True, None
        loan.fineract = Mock()
        loan.fineract.request.return_value = 200, {}
        loan.snapshot = state()
        loan.check = Mock()  # isolate step checks from unrelated GL accounts
        loan.read = Mock(return_value=state(39.70, -7, 13, True))

    def test_fee_override_and_legacy_amount(self):
        for extra, expected in (({}, 10), ({"fee_amount": 13}, 13)):
            self.loan.step(dict(examples.step("fee", amount=700), **extra), START)
            self.assertEqual(self.loan.fineract.request.call_args.args[2]["amount"], expected)

    def test_partial_fails_immediately(self):
        with self.assertRaisesRegex(Violation, "OVERPAID-FEE-RECEIVABLE"):
            self.loan.step(examples.step("creditBalanceRefund", amount=10), START)

    def test_no_partial_rule_without_paid_fees_or_periodic_accounting(self):
        for charges in ([], [{"amount": 13, "amountPaid": 0}], [{"amount": 7, "amountPaid": 7, "penalty": True}]):
            self.loan.snapshot = state()
            self.loan.snapshot.charges = charges
            self.loan.step(examples.step("creditBalanceRefund", amount=10), START)
        self.product["accountingRule"] = 2
        self.loan.step(examples.step("creditBalanceRefund", amount=10), START)

    def replay(self, *results, partial=True):
        self.loan.read.side_effect = [state(), state(), state(), *results]
        with patch.object(refunds, "LoanUnderTest", return_value=self.loan):
            return refunds.run(Mock(), self.env, examples.refund_3006(partial=partial))

    def test_partial_and_remaining(self):
        self.assertEqual(self.replay(state(39.70), state(0))[0], "PASS")
        self.assertEqual([c.args[2]["transactionAmount"] for c in self.loan.fineract.request.call_args_list[-2:]],
                         [10, 39.7])

    def test_first_bad_refund(self):
        for bad in (state(39.70, income=13), state(39.70, adjustment=True), state(0), state(40)):
            outcome, detail = self.replay(bad, state(0))
            self.assertEqual(outcome, "FAIL")
            self.assertIn("step 4", detail)
        self.assertIn("step 5", self.replay(state(39.70), state(0, income=13))[1])

    def test_single_full(self):
        self.assertEqual(self.replay(state(0), partial=False)[0], "PASS")
        self.assertEqual(self.replay(state(0, -7), partial=False)[0], "FAIL")

    def test_matrix_preserves_examples_and_separates_invalid_from_errors(self):
        original = deepcopy(examples.EXAMPLES)
        cases = list(refunds.variants())
        self.assertEqual(len({label for label, _ in cases}), 8)
        self.loan.fineract.request.return_value = 403, {}
        self.loan.read.return_value = state()
        with patch.object(refunds, "LoanUnderTest", return_value=self.loan) as create:
            for _, case in cases:
                self.assertEqual(refunds.run(Mock(), self.env, case)[0], "INVALID")
            self.assertEqual(create.call_count, 8)
            create.side_effect = RuntimeError("setup failed")
            self.assertEqual(refunds.run(Mock(), self.env, cases[0][1])[0], "ERROR")
        self.assertEqual(examples.EXAMPLES, original)

    def test_wrong_installments_are_invalid_before_refunding(self):
        wrong = state()
        wrong.periods = [{"period": 1, "feeChargesDue": 20}]
        self.loan.read.side_effect = [state(), state(), wrong]
        with patch.object(refunds, "LoanUnderTest", return_value=self.loan):
            result, detail = refunds.run(Mock(), self.env, examples.refund_3006())
        self.assertEqual(result, "INVALID")
        self.assertIn("step 3", detail)
        self.assertEqual(self.loan.fineract.request.call_count, 3)

    def test_rejected_refund_is_invalid(self):
        self.loan.fineract.request.side_effect = [(200, {})] * 3 + [(403, {})]
        result, detail = self.replay(state())
        self.assertEqual(result, "INVALID")
        self.assertIn("HTTP 403", detail)

    def test_charged_off_excluded(self):
        self.loan.snapshot.charged_off = True
        self.loan.step(examples.step("creditBalanceRefund", amount=10), START)
