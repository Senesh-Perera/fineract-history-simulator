import contextlib
from copy import deepcopy
import io
import json
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from ahs import __main__ as cli, history, investigation
from ahs.examples import step
from ahs.loan import LoanUnderTest
from ahs.model import ITERATION_LIMIT, Snapshot, response_failure


class DiagnosticTests(TestCase):
    def replay(self, number, status, body):
        """Use real replay, history and error classification. Stub the REST responses."""
        def setup(loan, client, env, kind, known):
            loan.id, loan.kind, loan.fineract = 1, kind, client
            loan.previous, loan.include_known = None, known
            loan.snapshot = Snapshot({"status": {"value": "Active"}}, [])
            loan.read = Mock(return_value=loan.snapshot)
            loan.check = Mock()
            client.request.side_effect = [(200, {})] * (number - 1) + [(status, body)]

        out = io.StringIO()
        args = cli.build_parser().parse_args(["replay", "3614-reamortize-then-repay"])
        with patch.object(cli, "connect", return_value=(Mock(), {})), patch.object(LoanUnderTest, "__init__", setup), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as exit_code:
            cli.replay(args)
        return exit_code.exception.code, out.getvalue().split()[0]

    def test_four_false_matches(self):
        for number, status, expected in ((1, 502, "ERROR"), (1, 500, "DIFF"),
                                         (3, 504, "ERROR"), (3, 500, "UNCONFIRMED")):
            with self.subTest(number=number, status=status):
                self.assertEqual(self.replay(number, status, {"message": "unrelated failure"}), (1, expected))

    def test_correct_diagnostic_requires_correct_step_and_status(self):
        body = {"developerMessage": ITERATION_LIMIT}
        self.assertEqual(self.replay(3, 500, body), (0, "OK"))
        self.assertEqual(self.replay(3, 500, {"message": ITERATION_LIMIT + ". Possible infinite loop."}), (0, "OK"))
        self.assertEqual(self.replay(3, 500, {"message": ITERATION_LIMIT + ". Other error."}), (1, "UNCONFIRMED"))
        self.assertEqual(self.replay(1, 500, body), (1, "DIFF"))
        self.assertEqual(self.replay(3, 503, body), (1, "ERROR"))
        self.assertEqual(self.replay(3, 500, {"path": ITERATION_LIMIT}), (1, "UNCONFIRMED"))
        self.assertEqual(self.replay(3, 500, {"message": "unrelated " + ITERATION_LIMIT}), (1, "UNCONFIRMED"))

    def test_generic_errors_cannot_be_shrunk_or_used_for_investigation(self):
        item = dict(kind="progressive", op="repay", rule="SERVER-ERROR-repay", steps=[step("repay")])
        for status, expected in ((500, "UNCONFIRMED"), (502, "ERROR"), (504, "ERROR")):
            with patch.object(history, "play", return_value=(response_failure("repay", status, {}), 0)):
                result = history.shrink(None, None, item["kind"], item["steps"], item["rule"])
                self.assertEqual(result[2], "NOT REPRODUCED")
                rows = list(investigation.run(None, None, item, 5))
                self.assertEqual([r[1] for r in rows], [expected])

    def test_legacy_server_failure_without_identity_cannot_match_a_named_error(self):
        failure = response_failure("repay", 500, {"message": ITERATION_LIMIT})
        expected = history.saved_signature({"op": "repay", "rule": failure.rule})
        self.assertFalse(history.matches_saved(history.signature(failure, "repay"), expected))

    def test_structured_refusals_require_matching_status_operation_and_all_codes(self):
        key = "userMessageGlobalisationCode"
        for op, status, outer, inner in [
            ("chargeback", 503, "error.msg.platform.service.unavailable", "error.msg.loan.chargeback.operation.not.allowed"),
            ("undowriteoff", 503, "error.msg.platform.service.unavailable", "error.msg.loan.status.not.written.off.update.not.allowed"),
            ("reAmortize", 501, "validation.msg.not.implemented", "not.implemented"),
        ]:
            body = {key: outer, "errors": [{key: inner}]}
            self.assertIsNone(response_failure(op, status, body))
            self.assertTrue(response_failure("repay", status, body).inconclusive)
            self.assertTrue(response_failure(op, 500, body).inconclusive)
            self.assertTrue(response_failure(op, status, {**body, key: "other"}).inconclusive)
            for errors in (None, [], [{key: inner}, {key: "other"}], ["malformed"]):
                self.assertTrue(response_failure(op, status, dict(body, errors=errors)).inconclusive)

    def test_unfinished_operation_is_not_counted_as_skipped(self):
        counts = Counter()
        cli.record_attempts(counts, [step("repay"), dict(step("repay"), result=None)])
        self.assertEqual(counts, {("repay", "skipped"): 1})

    def test_legacy_tail_shared_by_shrink_and_investigation(self):
        steps = [dict(step("repay"), result=True), step("chargeback"), step("fee")]
        self.assertEqual(history.recorded_steps({"steps": steps}), steps[:2])
        self.assertEqual(history.recorded_steps({"steps": steps, "generator": "v2"}), steps)
        self.assertEqual(history.recorded_steps({"steps": steps[1:]}), steps[1:])

    def test_investigation_returns_nonzero_for_inconclusive_replay(self):
        with TemporaryDirectory() as folder, patch.object(cli, "connect", return_value=(Mock(), {})), \
                patch.object(investigation, "run", return_value=[("original", "UNCONFIRMED", "HTTP 500")]), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as exc:
            src = Path(folder) / "case.json"
            src.write_text("[{}]")
            args = cli.build_parser().parse_args(["investigate", str(src)])
            cli.investigate_finding(args)
        self.assertEqual(exc.exception.code, 2)

    def test_ambiguous_history_is_separate_from_financial_findings(self):
        args = cli.build_parser().parse_args(["search", "--count", "1"])
        client = Mock(calls=1)
        with TemporaryDirectory() as folder, patch.object(cli, "connect", return_value=(client, {})), \
                patch.object(history, "play", return_value=(response_failure("repay", 500, {}), 0)), \
                contextlib.redirect_stdout(io.StringIO()), patch.object(history, "generate", return_value=[step("repay")]):
            dest = Path(folder) / "findings-1.json"
            dest.write_text("[]")
            with patch.object(cli, "new_findings_file", return_value=str(dest)), self.assertRaises(SystemExit) as exc:
                cli.search(args)
            self.assertEqual(exc.exception.code, 2)
            self.assertEqual(json.loads(dest.read_text()), [])
            self.assertEqual(json.loads(Path(str(dest) + ".inconclusive.json").read_text())[0]["seed"], 1)


class LifecycleTests(TestCase):
    def test_reachable_offsets_and_replay_freeze(self):
        for offset in (-1, 0, 1):
            action = dict(step("repay"), due_offset=offset)
            self.assertEqual(history.resolve_day(action, 0, [{"dueDate": [2026, 4, 1]}]), 31 + offset)
            saved = json.loads(json.dumps(action))
            self.assertNotIn("due_offset", saved)
            self.assertEqual(history.resolve_day(saved, 0, [{"dueDate": "2026-06-01"}]), 31 + offset)

    def test_changed_schedule_and_no_time_travel(self):
        action = dict(step("reAge", day=15), due_offset=-1)
        periods = [{"dueDate": "2026-04-01"}, {"dueDate": "2026-05-15"}]
        self.assertEqual(history.resolve_day(action, 31, periods), 74)
        self.assertEqual(action["last_due_day"], 75)
        self.assertEqual(history.resolve_day(step("repay", day=3), 74, []), 74)

    def test_seed_changes_dates_only_and_has_no_effect_on_other_versions(self):
        for seed in range(100):
            steps = history.generate(seed, version="lifecycle")
            self.assertEqual(steps, history.generate(seed, version="lifecycle"))
            original = history.generate(seed, version="v2")
            self.assertTrue(any("due_offset" in s for s in steps))
            for s in steps:
                s.pop("due_offset", None)
            self.assertEqual(steps, original)

    def test_counts_accepted_steps_only_once_per_history(self):
        action = dict(step("reAge", day=122), last_due_day=122, result=True)
        self.assertEqual(cli.lifecycle_counts([action, deepcopy(action)]), (True, True, False, True))
        self.assertEqual(cli.lifecycle_counts([dict(action, result=False), dict(action, result=None)]), (False, False, False, False))
        self.assertEqual(cli.lifecycle_counts([dict(action, day=121)]), (False, False, False, True))
        self.assertEqual(cli.lifecycle_counts([dict(action, op="repay", back=0)]), (True, True, True, False))
        self.assertEqual(cli.lifecycle_counts([dict(action, op="repay", back=1)]), (True, True, False, False))
        self.assertEqual(cli.lifecycle_counts([dict(action, op="cob")]), (True, False, False, False))
