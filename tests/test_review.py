"""One test for each reliability problem found in review."""
import contextlib
import datetime
import io
from unittest import TestCase
from unittest.mock import Mock, patch

from ahs import __main__ as cli, history, investigation, model, rules
from ahs.examples import step
from ahs.loan import LoanUnderTest

from .test_ahs import GL, entry, healthy_loan, transaction


def numbered_loan():
    loan, journal = healthy_loan()
    for number, item in enumerate(journal, 1):
        item["id"] = number
    return loan, journal


class Server:
    def __init__(self, loan, journal, total):
        self.loan, self.journal, self.total = loan, journal, total

    def ok(self, method, path, body=None):
        if path.startswith("/loans"):
            return self.loan
        offset = int(path.split("offset=")[1].split("&")[0])
        return {"totalFilteredRecords": self.total, "pageItems": self.journal[offset:offset + 3]}


class Journal(TestCase):
    def test_complete_pages_are_read(self):
        loan, journal = numbered_loan()
        self.assertEqual(len(model.read(Server(loan, journal, 4), 1).journal), 4)

    def test_partial_or_repeated_entries_are_an_error_not_a_finding(self):
        loan, journal = numbered_loan()
        for entries in (journal[:3], journal[:2], journal[:3] + journal[:1]):
            with self.assertRaisesRegex(RuntimeError, "incomplete journal"):
                model.read(Server(loan, entries, 4), 1)


class Matching(TestCase):
    def signature(self, code, number=1):
        snapshot = model.Snapshot({"status": {"value": "Active"}, "transactions": [transaction(number, code, [2026, 4, 1], 5)]},
                                  [entry(f"L{number}", "cash", "CREDIT", 5)])
        with self.assertRaises(model.Violation) as caught:
            rules.check(snapshot, GL, "progressive")
        return history.signature(caught.exception, "chargeback")

    def test_journal_failure_keeps_the_transaction_type(self):
        self.assertEqual(self.signature("chargeback"), self.signature("chargeback", 9))
        self.assertNotEqual(self.signature("chargeback"), self.signature("repayment"))

    def test_findings_saved_without_types_still_match_by_sign(self):
        actual = self.signature("chargeback")
        old = {"rule": "JE-BALANCED", "op": "chargeback", "directions": {"debit_minus_credit_0": -1}}
        self.assertTrue(history.matches_saved(actual, history.saved_signature(old)))
        old["directions"] = {"debit_minus_credit_0": 1}
        self.assertFalse(history.matches_saved(actual, history.saved_signature(old)))


class OldFindings(TestCase):
    def test_types_are_read_from_the_saved_failure_text(self):
        old = {"rule": "JE-BALANCED", "op": "repay", "directions": {"debit_minus_credit_0": -1},
               "failure": "JE-BALANCED: L10 chargeback dated 2026-04-23, debits 400.000000, "
                          "credits 402.210000, difference -2.210000"}
        expected = history.saved_signature(old)
        for code, same in (("chargeback", True), ("repayment", False)):
            failure = model.Violation("JE-BALANCED", "x", deltas={f"debit_minus_credit_0:{code}": -1})
            self.assertEqual(history.matches_saved(history.signature(failure, "repay"), expected), same)


class Shrinking(TestCase):
    def test_changed_setup_is_rejected_by_both_commands(self):
        steps = [dict(step("fee"), result=True), step("repay")]

        def play(client, env, kind, played, include_known=False):
            for action in played:
                action["result"] = action["op"] != "fee"
            return model.Violation("GL-CASH", "x", deltas={"cash": 1}), len(played) - 1

        item = dict(kind="progressive", op="repay", rule="GL-CASH", directions={"cash": 1}, steps=steps)
        with patch.object(history, "play", play):
            self.assertEqual(list(investigation.run(None, None, item, 0))[0][1], "INVALID")
            shrunk = history.shrink(None, None, "progressive", steps, "GL-CASH", expected=history.saved_signature(item))
        self.assertEqual(shrunk[2], "NOT REPRODUCED")


class RefusedFinding(TestCase):
    def test_a_saved_refused_change_can_be_reproduced(self):
        rule = "REFUSED-CHANGED-repay"

        def play(client, env, kind, played, include_known=False):
            return model.Violation(rule, "x", ["journal"]), 0

        item = dict(kind="progressive", op="repay", rule=rule, fields=["journal"], steps=[step("repay")])
        with patch.object(history, "play", play):
            self.assertEqual(list(investigation.run(None, None, item, 0))[0][1], "SAME")
            other = dict(item, rule="GL-CASH")
            self.assertEqual(list(investigation.run(None, None, other, 0))[0][1], "INVALID")


class NotImplemented501(TestCase):
    def test_reage_that_is_not_implemented_is_a_refusal(self):
        key = "userMessageGlobalisationCode"
        body = {key: "validation.msg.not.implemented", "errors": [{key: "not.implemented"}]}
        self.assertIsNone(model.response_failure("reAge", 501, body))
        self.assertEqual(model.response_failure("reAge", 500, body).rule, "SERVER-ERROR-reAge")


class Examples(TestCase):
    def outcome(self, delta):
        def play(client, env, kind, steps, include_known=False, verify=None):
            for action in steps[:-1]:
                action["result"] = True
            return model.Violation("GL-OVERPAID", "x", deltas={"overpayment": delta}), len(steps) - 1

        out = io.StringIO()
        args = cli.build_parser().parse_args(["replay", "3596-waive-then-overpay"])
        with patch.object(cli, "connect", return_value=(None, None)), patch.object(history, "play", play), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.replay(args)
        return out.getvalue().split()[0]

    def test_opposite_discrepancy_is_not_the_recorded_one(self):
        self.assertEqual(self.outcome(5), "OK")
        self.assertEqual(self.outcome(-5), "DIFF")


class Refused(TestCase):
    def play(self, journal_after):
        loan, journal = numbered_loan()
        under_test = LoanUnderTest.__new__(LoanUnderTest)
        under_test.fineract = Mock(request=Mock(return_value=(403, {})))
        under_test.kind, under_test.id, under_test.include_known, under_test.previous = "progressive", 1, True, None
        under_test.snapshot = model.Snapshot(loan, journal)
        under_test.read = lambda: model.Snapshot(loan, journal_after(journal))
        return under_test.step(step("repay"), datetime.date(2026, 4, 2))

    def test_unchanged_journal_in_another_order_is_an_ordinary_refusal(self):
        self.assertFalse(self.play(lambda journal: journal[::-1]))

    def test_a_changed_entry_date_is_reported(self):
        with self.assertRaisesRegex(model.Violation, "journal changed"):
            self.play(lambda journal: [dict(journal[0], transactionDate=[2026, 4, 2])] + journal[1:])

    def test_changed_journal_is_reported(self):
        with self.assertRaises(model.Violation) as caught:
            self.play(lambda journal: journal + [dict(entry("L9", "cash", "DEBIT", 1), id=9)])
        self.assertEqual(caught.exception.rule, "REFUSED-CHANGED-repay")
        self.assertEqual(caught.exception.fields, ("journal",))
