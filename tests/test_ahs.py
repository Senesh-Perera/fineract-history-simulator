"""Tests that need no Fineract server: python -m unittest"""
import contextlib
import datetime
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from ahs import __main__ as command_line
from ahs import environment, history, known, loan, rules
from ahs.__main__ import build_parser
from ahs.examples import step
from ahs.model import Snapshot, Violation

GL = {name: i for i, name in enumerate((
    "cash", "loan_portfolio", "interest_receivable", "fee_receivable", "penalty_receivable", "overpayment", "interest_income"), 1)}


def entry(transaction, account, side, amount):
    return {"transactionId": transaction, "glAccountId": GL[account], "entryType": {"value": side}, "amount": amount}


def transaction(number, code, date, amount, **fields):
    return dict({"id": number, "type": {"code": "loanTransactionType." + code, "value": code, code: True}, "date": date, "amount": amount}, **fields)


def healthy_loan():
    """600 disbursed, 100 of principal repaid, 500 owed, as Fineract's REST API shows it."""
    loan = {
        "status": {"value": "Active"},
        "transactions": [transaction(1, "disbursement", [2026, 3, 1], 600),
                         transaction(2, "repayment", [2026, 4, 1], 100, principalPortion=100)],
        "summary": {"principalOutstanding": 500, "totalOutstanding": 500},
        "repaymentSchedule": {"periods": [{"dueDate": [2026, 3, 1]},
                                          {"period": 1, "dueDate": [2026, 4, 1], "principalOutstanding": 0},
                                          {"period": 2, "dueDate": [2026, 5, 1], "principalOutstanding": 500}]},
    }
    journal = [entry("L1", "loan_portfolio", "DEBIT", 600), entry("L1", "cash", "CREDIT", 600),
               entry("L2", "cash", "DEBIT", 100), entry("L2", "loan_portfolio", "CREDIT", 100)]
    return loan, journal


def closed_loan():
    loan, journal = healthy_loan()
    loan["status"]["value"] = "Closed (obligations met)"
    loan["summary"] = {}
    loan["repaymentSchedule"]["periods"][2]["principalOutstanding"] = 0
    loan["transactions"].append(transaction(3, "repayment", [2026, 5, 1], 500, principalPortion=500))
    journal += [entry("L3", "cash", "DEBIT", 500), entry("L3", "loan_portfolio", "CREDIT", 500)]
    return loan, journal


class Rules(unittest.TestCase):
    def broken_rule(self, loan, journal, kind="progressive"):
        try:
            rules.check(Snapshot(loan, journal), GL, kind)
        except Violation as violation:
            return violation.rule
        return None

    def test_healthy_loans_pass(self):
        self.assertIsNone(self.broken_rule(*healthy_loan()))
        self.assertIsNone(self.broken_rule(*closed_loan()))

    def test_unbalanced_journal(self):
        loan, journal = healthy_loan()
        journal[0]["amount"] = 601
        self.assertEqual("JE-BALANCED", self.broken_rule(loan, journal))

    def test_reversed_transaction_must_net_to_zero(self):
        loan, journal = healthy_loan()
        loan["transactions"][1]["manuallyReversed"] = True
        self.assertEqual("REVERSED-JE", self.broken_rule(loan, journal))

    def test_schedule_must_match_summary(self):
        loan, journal = healthy_loan()
        loan["repaymentSchedule"]["periods"][2]["principalOutstanding"] = 345
        self.assertEqual("SCHEDULE-principalOutstanding", self.broken_rule(loan, journal))

    def test_principal_must_match_ledger(self):
        loan, journal = healthy_loan()
        loan["summary"]["principalOutstanding"] = loan["repaymentSchedule"]["periods"][2]["principalOutstanding"] = 400
        self.assertEqual("GL-PRINCIPAL", self.broken_rule(loan, journal))

    def test_overpaid_must_match_ledger(self):
        loan, journal = closed_loan()
        loan["totalOverpaid"] = 5
        self.assertEqual("GL-OVERPAID", self.broken_rule(loan, journal))

    def test_closed_loan_leaves_no_receivable(self):
        loan, journal = closed_loan()
        journal += [entry("L4", "interest_receivable", "DEBIT", 0.58), entry("L4", "interest_income", "CREDIT", 0.58)]
        self.assertEqual("CLOSED-RECEIVABLE", self.broken_rule(loan, journal))
        loan["status"]["value"] = "Closed (written off)"
        self.assertIsNone(self.broken_rule(loan, journal))


class History(unittest.TestCase):
    def test_same_seed_gives_the_same_history(self):
        self.assertEqual(history.generate(65), history.generate(65))
        self.assertNotEqual(history.generate(65), history.generate(66))

    def test_days_never_go_back(self):
        for seed in range(50):
            days = [s["day"] for s in history.generate(seed)]
            self.assertEqual(sorted(days), days)

    def test_shrinks_to_the_steps_that_matter(self):
        def play(fineract, env, kind, steps, include_known=False):
            """Fails when 700 is repaid after a repayment and a re-amortize, like FINERACT-3614."""
            seen = []
            for i, s in enumerate(steps):
                s["result"] = True
                if seen == ["repay", "reAmortize"] and s["op"] == "repay" and s["amount"] == 700:
                    return Violation("SERVER-ERROR-repay", "HTTP 500", diagnostic="Loop exceeded 400 iterations"), i
                if s["op"] == ("repay", "reAmortize", None)[len(seen)]:
                    seen.append(s["op"])
            return None, len(steps)

        with mock.patch.object(history, "play", play):
            steps, _, failure = history.shrink(None, None, "progressive_recalc", history.generate(65), "SERVER-ERROR-repay")
        self.assertEqual([("repay", 100), ("reAmortize", 100), ("repay", 700)], [(s["op"], s["amount"]) for s in steps])
        self.assertIn("HTTP 500", failure)

    def test_shrinking_does_not_swap_one_bug_for_another(self):
        def play(fineract, env, kind, steps, include_known=False):
            """Two bugs break the same rule: any write-off, and a disbursement after a chargeback."""
            charged_back = False
            for i, s in enumerate(steps):
                s["result"] = True
                if s["op"] == "writeoff" or s["op"] == "disburse" and charged_back:
                    return Violation("GL-PRINCIPAL", s["op"]), i
                charged_back |= s["op"] == "chargeback"
            return None, len(steps)

        found = [step("repay"), step("chargeback"), step("fee"), step("disburse")]
        with mock.patch.object(history, "play", play):
            steps, _, _ = history.shrink(None, None, "progressive", found, "GL-PRINCIPAL")
        self.assertEqual(["chargeback", "disburse"], [s["op"] for s in steps])


class Known(unittest.TestCase):
    def skips(self, op, kind, extra, today, amount=100):
        loan, journal = healthy_loan()
        loan["transactions"] += extra
        return known.skip(op, kind, Snapshot(loan, journal), datetime.date(*today), amount)

    def test_3597_only_until_the_charged_back_installment_is_due(self):
        chargeback = [transaction(3, "chargeback", [2026, 4, 5], 100)]
        self.assertTrue(self.skips("disburse", "progressive", chargeback, (2026, 5, 1)))
        self.assertFalse(self.skips("disburse", "progressive", chargeback, (2026, 5, 2)))
        self.assertFalse(self.skips("disburse", "progressive", [], (2026, 4, 10)))
        self.assertFalse(self.skips("disburse", "progressive_recalc", chargeback, (2026, 4, 10)))

    def test_3597_adjust_after_chargeback_and_refund(self):
        chargeback = transaction(3, "chargeback", [2026, 4, 5], 100)
        refund = transaction(4, "creditBalanceRefund", [2026, 4, 11], 69.70)
        self.assertTrue(self.skips("adjust", "progressive", [chargeback, refund], (2026, 4, 15)))
        self.assertFalse(self.skips("adjust", "progressive", [chargeback], (2026, 4, 15)))

    def test_3614_only_when_the_principal_is_paid_off(self):
        re_amortize = [transaction(3, "reAmortize", [2026, 4, 12], 0)]
        self.assertTrue(self.skips("repay", "progressive_recalc", re_amortize, (2026, 5, 3), 700))
        self.assertFalse(self.skips("repay", "progressive_recalc", re_amortize, (2026, 5, 3), 400))
        self.assertFalse(self.skips("repay", "progressive_recalc", [], (2026, 5, 3), 700))


class CommandLine(unittest.TestCase):
    def test_common_options_work_before_and_after_the_command(self):
        url = "https://localhost:9"
        for words in (["--url", url, "search"], ["search", "--url", url]):
            args = build_parser().parse_args(words)
            self.assertEqual((url, "mifos", 600), (args.url, args.user, args.seconds))


class Findings(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)

    def run_command(self, words, histories=0, **replaced):
        """Run a command with functions of history replaced, and a clock that lets `search` play `histories` histories."""
        clock = mock.Mock(side_effect=[0] * (histories + 1) + [1000] * 100)
        out = io.StringIO()
        with mock.patch.object(command_line, "connect", return_value=(mock.Mock(calls=0), {})), \
                mock.patch.object(command_line, "time", mock.Mock(time=clock)), \
                mock.patch.multiple(history, **replaced), contextlib.redirect_stdout(out):
            args = build_parser().parse_args(words)
            try:
                args.run(args)
            except SystemExit as stopped:
                out.write(str(stopped))
        return out.getvalue()

    @staticmethod
    def fails(fineract, env, kind, steps, include_known=False):
        return Violation("GL-PRINCIPAL", "x"), 0

    @staticmethod
    def passes(fineract, env, kind, steps, include_known=False):
        return None, len(steps)

    @staticmethod
    def load(name):
        with open(name) as f:
            return json.load(f)

    def test_every_failure_is_saved(self):
        self.run_command(["search"], 7, play=self.fails)
        saved = self.load("findings-1.json")
        self.assertEqual(list(range(1, 8)), [item["seed"] for item in saved])
        self.assertEqual([history.generate(seed)[0]["op"] for seed in range(1, 8)], [item["op"] for item in saved])

    def test_a_rerun_keeps_the_earlier_findings(self):
        self.run_command(["search"], 2, play=self.fails)
        for file, count in (("findings-1-2.json", 0), ("findings-1-3.json", 0)):
            self.assertIn(file, self.run_command(["search"], 2, play=self.passes))
            self.assertEqual(count, len(self.load(file)))
        self.assertEqual(2, len(self.load("findings-1.json")))

    def write(self, *findings):
        with open("some.json", "w") as f:
            json.dump([dict({"kind": "progressive", "rule": "GL-PRINCIPAL", "seed": seed, "steps": [step("repay")], "failure": "x"}, **more)
                       for seed, more in findings], f)

    def shrunk(self, *options, broken=()):
        """How many failures were given to the shrinker, and the output. `broken`: which of them lose the connection."""
        calls = []

        def shrink(fineract, env, kind, steps, rule, include_known=False, expected=None):
            calls.append(rule)
            if len(calls) in broken:
                raise ConnectionRefusedError("server is down")
            return steps, 1, "still fails"
        output = self.run_command(["shrink", "some.json", *options], shrink=shrink)
        return len(calls), output

    def test_shrinks_one_failure_per_operation_unless_asked_for_all(self):
        self.write((1, {"op": "writeoff"}), (2, {"op": "disburse"}), (3, {"op": "writeoff"}))
        count, output = self.shrunk()
        self.assertEqual(2, count)
        self.assertIn("seed 1:", output)
        self.assertIn("seed 2:", output)
        self.assertIn("not shrunk: 1 more", output)
        self.assertEqual(3, self.shrunk("--all")[0])

    def test_shrinks_files_from_older_versions(self):
        self.write((1, {}))
        self.assertEqual(1, self.shrunk()[0])

    def test_one_failed_shrink_does_not_stop_the_others(self):
        self.write((1, {"op": "writeoff"}), (2, {"op": "disburse"}))
        _, output = self.shrunk(broken=(1,))
        self.assertIn("seed 1: NOT SHRUNK, ConnectionRefusedError", output)
        self.assertIn("seed 2: 1 -> 1 steps", output)
        self.assertIn("1 of 2 failures could not be shrunk", output)


class Replay(unittest.TestCase):
    def replay(self, name, play):
        """Exit code and output of `replay` for one example, with `play` instead of a server."""
        out = io.StringIO()
        with mock.patch.object(command_line, "connect", return_value=(None, None)), \
                mock.patch.object(history, "play", play), contextlib.redirect_stdout(out), \
                self.assertRaises(SystemExit) as stopped:
            command_line.replay(build_parser().parse_args(["replay", name]))
        return stopped.exception.code, out.getvalue()

    @staticmethod
    def play(results, failure=None):
        """Every step gets the next of `results`; the failing step has none, as in history.play."""
        def played(fineract, env, kind, steps, include_known=False):
            for s, result in zip(steps, results):
                s["result"] = result
                if result is False:
                    s["refusal"] = "HTTP 403 not allowed"
            return failure, len(results)
        return played

    def test_control_passes_when_every_step_was_accepted(self):
        self.assertEqual(0, self.replay("3595-control-progressive", self.play([True, True]))[0])

    def test_control_does_not_pass_when_a_step_was_refused(self):
        code, output = self.replay("3595-control-progressive", self.play([True, False]))
        self.assertEqual(1, code)
        self.assertIn("step 2 (writeoff) was refused: HTTP 403 not allowed", output)

    def test_control_does_not_pass_when_a_step_did_not_apply(self):
        code, output = self.replay("3595-control-progressive", self.play([None, True]))
        self.assertEqual(1, code)
        self.assertIn("step 1 (repay) did not apply", output)

    def test_expected_failure_needs_the_steps_before_it(self):
        failure = Violation("GL-PRINCIPAL", "-143.00 vs 0.00", deltas={"loan_portfolio": -143})
        self.assertEqual(0, self.replay("3595-writeoff-after-payment", self.play([True], failure))[0])
        self.assertEqual(1, self.replay("3595-writeoff-after-payment", self.play([False], failure))[0])

    def test_a_refused_step_keeps_the_answer_of_the_server(self):
        snapshot = Snapshot(*healthy_loan())
        under_test = loan.LoanUnderTest.__new__(loan.LoanUnderTest)
        under_test.fineract = mock.Mock(request=mock.Mock(return_value=(403, {"error": "not allowed"})))
        under_test.kind, under_test.include_known, under_test.id = "progressive", True, 1
        under_test.previous, under_test.snapshot = None, snapshot
        under_test.read = lambda: snapshot
        refused = step("repay")
        self.assertIs(False, under_test.step(refused, datetime.date(2026, 4, 1)))
        self.assertEqual('HTTP 403 {"error": "not allowed"}', refused["refusal"])


class FakeServer:
    def __init__(self, names, status=200):
        self.names, self.status = names, status

    def request(self, method, path, body=None):
        name = self.names.get(int(path.split("/")[-1]))
        return (self.status, {"name": name}) if name or self.status >= 400 else (404, {})


class SavedSetup(unittest.TestCase):
    SETUP = {"products": {"progressive": {"id": 1, "request": {"name": "prog-old"}}}}

    def load(self, server):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(environment, "create", return_value={"new": True}), \
                mock.patch("builtins.print"):
            path = os.path.join(folder, "setup.json")
            with open(path, "w") as f:
                json.dump(self.SETUP, f)
            env = environment.load_or_create(server, path)
            with open(path) as f:
                self.assertEqual(env, json.load(f))
            return env

    def test_reused_on_the_same_database(self):
        self.assertEqual(self.SETUP, self.load(FakeServer({1: "prog-old"})))

    def test_created_again_after_a_reset(self):
        self.assertEqual({"new": True}, self.load(FakeServer({})))
        self.assertEqual({"new": True}, self.load(FakeServer({1: "another product with the same id"})))

    def test_kept_when_the_server_cannot_answer(self):
        with self.assertRaises(RuntimeError):
            self.load(FakeServer({}, status=401))


if __name__ == "__main__":
    unittest.main()
