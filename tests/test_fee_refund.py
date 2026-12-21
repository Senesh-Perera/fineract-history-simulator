from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from contextlib import redirect_stdout
from io import StringIO

from ahs import __main__ as cli
from ahs.examples import EXAMPLES
from ahs.examples import verify_fee_refund


class FeeRefundTests(TestCase):
    def test_control_rejects_skipped_or_refused_operations(self):
        for result in (None, False):
            with patch.object(cli, "connect", return_value=(None, None)), patch.object(cli.history, "play") as play:
                def simulate(f, env, kind, steps, **kwargs):
                    for s in steps:
                        s["result"] = True
                    steps[-1]["result"] = result
                    return None, len(steps)
                play.side_effect = simulate
                with self.assertRaises(SystemExit) as exit_code, redirect_stdout(StringIO()):
                    cli.replay(SimpleNamespace(examples=["fee-refund-first-only"]))
                self.assertEqual(exit_code.exception.code, 1)

    def test_checks_income_and_receivable_independently(self):
        s = SimpleNamespace(status="Closed (obligations met)", overpaid=0, journal=[])
        loan = SimpleNamespace(snapshot=s, env={"gl": {}})
        with patch("ahs.rules.ledger") as ledger:
            for name, receivable, income in (("fee-refund-two", 0, 20), ("fee-refund-first-only", 0, 10)):
                for r, i in ((receivable, income), (receivable + 1, income), (receivable, income + 1)):
                    ledger.return_value = ({"fee_receivable": r, "fee_income": -i}, {}, {})
                    self.assertEqual(verify_fee_refund(loan, EXAMPLES[name]["fee_income"]) is None, (r, i) == (receivable, income))
