"""Command line:

  python -m ahs search  [--seconds 600] [--seed 1] [--length 14] [--include-known]
  python -m ahs shrink  FINDINGS.json [--all] [--output SHORT.json]
  python -m ahs replay  [EXAMPLE ...]
  python -m ahs investigate FINDINGS.json [--index 0] [--limit 8]
  python -m ahs investigate-3006

Common options, before or after the command:
  --url https://localhost:8443  --user mifos  --password password  --tenant default
"""
import argparse
import collections
from functools import partial
from http.client import HTTPException
import json
import os
import sys
import time

from . import environment, examples, history, investigation, refunds
from .client import Fineract
from .environment import KINDS
from .model import money


def connect(args):
    fineract = Fineract(args.url, args.user, args.password, args.tenant)
    cache = f".ahs-env-{fineract.host}-{fineract.port}-{args.tenant}.json"
    return fineract, environment.load_or_create(fineract, cache)


def record_attempts(tried, steps):
    for step in steps:
        if "result" not in step:  # interrupted operation, not a skip
            continue
        result = {True: "done", False: "refused", None: "skipped"}.get(step.get("result"))
        tried[(step["op"], result)] += 1
        if step["op"] == "creditBalanceRefund" and result == "done":
            partial = money(step["refund_amount"]) < money(step["credit_before"])
            tried[("creditBalanceRefund", "partial" if partial else "full")] += 1


def lifecycle_counts(steps):
    """Count histories with at least one accepted operation in each category: any operation at the final due date,
    one other than close of business, a repayment dated there, and a re-age or re-amortization."""
    accepted = [s for s in steps if s.get("result") is True]
    late = [s for s in accepted if "last_due_day" in s and s["day"] >= s["last_due_day"]]
    return (bool(late),
            any(s["op"] != "cob" for s in late),
            any(s["op"] == "repay" and s["day"] - s["back"] >= s["last_due_day"] for s in late),
            any(s["op"] in ("reAge", "reAmortize") for s in accepted))


def search(args):
    if args.focus and args.length < 3:
        sys.exit("Fee refund searches need at least three planned steps")
    fineract, env = connect(args)
    findings = []
    inconclusive = []
    lifecycle = [0, 0, 0, 0]
    tried = collections.Counter()
    errors = []
    out = new_findings_file(args.seed)
    started, seed, histories, errors_in_a_row = time.time(), args.seed, 0, 0
    attempted = scanned = 0
    while time.time() - started < args.seconds and (args.count is None or attempted < args.count):
        if args.focus and scanned >= 100000:
            break
        kind = KINDS[seed % len(KINDS)]
        steps = history.generate(seed, args.length, args.generator)
        scanned += 1
        if args.focus and not history.plans_fee_refund(steps):
            seed += 1
            continue
        attempted += 1
        try:
            failure, stop = history.play(fineract, env, kind, steps, args.include_known)
        except Exception as error:  # setup refused, network down, ...: not a finding, but keep going
            errors.append({"seed": seed, "kind": kind, "error": f"{type(error).__name__}: {error}"[:400]})
            print(f"ERROR seed {seed}: {errors[-1]['error'][:200]}")
            errors_in_a_row += 1
            if errors_in_a_row >= 3:
                print("3 errors in a row, stopping: is the server still up?")
                break
            seed += 1
            continue
        errors_in_a_row = 0
        played = steps[:stop + 1]
        record_attempts(tried, played)
        lifecycle = [total + hit for total, hit in zip(lifecycle, lifecycle_counts(played))]
        if failure:
            item = {"kind": kind, "rule": failure.rule, "op": steps[stop]["op"], "seed": seed,
                    "generator": args.generator, "steps": played, "fields": list(history.fields(failure)),
                    "directions": failure.directions, "diagnostic": failure.diagnostic,
                    "failure": str(failure), "include_known": args.include_known}
            if failure.inconclusive:
                print(f"{failure.inconclusive} seed {seed} step {stop+1}: {failure}")
                inconclusive.append(item)
                save(out + ".inconclusive.json", inconclusive)
            else:
                findings.append(item)
                save(out, findings)
        seed += 1
        histories += 1
    elapsed = max(time.time() - started, 1)
    print(f"generator={args.generator}")
    if args.focus:
        print(f"focus={args.focus} scanned={scanned} attempted={attempted}")
    print(f"{histories} histories, {fineract.calls} API calls, {elapsed:.0f}s = {histories * 3600 / elapsed:.0f} histories/hour")
    print("operations (done/refused/skipped):", " ".join(
        f"{op}:{tried[(op, 'done')]}/{tried[(op, 'refused')]}/{tried[(op, 'skipped')]}"
        for op in sorted({o for o, _ in tried})))
    print(f"accepted credit refunds: {tried['creditBalanceRefund', 'partial']} partial, "
          f"{tried['creditBalanceRefund', 'full']} full")
    reached, beyond_cob, repaid, restructured = lifecycle
    print(f"histories with accepted steps on/after last due date: {reached}/{histories} "
          f"(not counting COB: {beyond_cob}/{histories}, repayment dated there: {repaid}/{histories}), "
          f"accepted re-age or re-amortization: {restructured}/{histories}")
    for (kind, rule, op, *_), hits in sorted(alike(findings).items(), key=lambda x: -len(x[1])):
        print(f"FAIL {kind} {rule} at {op} x{len(hits)} first seed {hits[0]['seed']}: {hits[0]['failure'][:300]}")
    if errors:
        print(f"{len(errors)} histories could not run (not findings), first: {errors[0]['error'][:200]}")
    print(f"saved {len(findings)} failures in {out}")
    if inconclusive or errors:
        sys.exit(2)


def new_findings_file(seed):
    """Create an empty findings file under a name that is not taken, so a rerun never replaces earlier findings."""
    number = 1
    while True:
        out = f"findings-{seed}.json" if number == 1 else f"findings-{seed}-{number}.json"
        if os.path.exists(out + ".inconclusive.json"):
            number += 1
            continue
        try:
            with open(out, "x") as f:
                json.dump([], f)
            return out
        except FileExistsError:
            number += 1


def save(out, findings):
    with open(out, "w") as f:
        json.dump(findings, f, indent=1)


def alike(findings):
    """Group failures of the same rule at the same operation on the same kind of loan. They are often one bug, but not
    always, so all of them are saved. Files from older versions have no 'op'."""
    groups = collections.OrderedDict()
    for item in findings:
        groups.setdefault((item["kind"], *history.saved_signature(item)), []).append(item)
    return groups


def shrink(args):
    if args.output and os.path.exists(args.output):
        sys.exit(f"Output already exists: {args.output}")
    fineract, env = connect(args)
    with open(args.findings) as f:
        findings = json.load(f)
    chosen = findings if args.all else [hits[0] for hits in alike(findings).values()]
    failed = 0
    reduced = []
    for item in chosen:
        started = time.time()
        steps = history.recorded_steps(item)   # with their saved results, which shrinking checks first
        try:
            expected = history.saved_signature(item) if item.get("op") else None
            confirmed = {}
            extra = {"confirmed": confirmed} if args.output else {}
            short, replays, failure = history.shrink(fineract, env, item["kind"], steps, item["rule"],
                                                     item.get("include_known", False), expected=expected, **extra)
            if failure == "NOT REPRODUCED":
                failed += 1
            elif args.output:
                # Use the final replayed steps, including resolved refunds and updated observations.
                reduced.append(dict(item, **confirmed, steps=short, failure=failure,
                                    reduced_from=len(item["steps"])))
        except Exception as error:  # network down, server restarting, ...: still try the other findings
            failed += 1
            print(f"\n[{item['kind']} {item['rule']}] seed {item['seed']}: NOT SHRUNK, {type(error).__name__}: {str(error)[:200]}")
            continue
        print(f"\n[{item['kind']} {item['rule']}] seed {item['seed']}: {len(item['steps'])} -> {len(short)} steps, "
              f"{replays} replays, {time.time() - started:.0f}s")
        print("  " + failure[:400])
        print("  " + history.describe(item["kind"], short).replace("\n", "\n  "))
    if args.output and reduced:
        with open(args.output, "x", encoding="utf8") as out:
            json.dump(reduced, out, indent=2)
        print(f"Saved {len(reduced)} reproduced histories in {args.output}")
    if len(chosen) < len(findings):
        print(f"\nnot shrunk: {len(findings) - len(chosen)} more of the same kinds, use --all to shrink them too")
    if failed:
        sys.exit(f"{failed} of {len(chosen)} failures could not be shrunk, run the command again")


def not_played(steps):
    """The first step Fineract did not accept, as text, or None. An example is only meaningful if all of its steps
    were really played: a loan on which nothing happened passes every rule."""
    for number, step in enumerate(steps, 1):
        if step.get("result") is not True:
            return f"step {number} ({step['op']}) " + (
                f"was refused: {step.get('refusal')}" if step.get("result") is False else "did not apply")
    return None


def replay(args):
    fineract, env = connect(args)
    names = args.examples or list(examples.EXAMPLES)
    failures = 0
    for name in names:
        ex = examples.EXAMPLES[name]
        if ex["ticket"] == "FINERACT-3006":
            outcome, detail = refunds.run(fineract, env, ex)
            print(f"{outcome} {name} {detail}")
            failures += outcome != "PASS"
            continue
        steps = [dict(s) for s in ex["steps"]]
        options = {}
        if "fee_income" in ex:
            options["verify"] = partial(examples.verify_fee_refund, expected_income=ex["fee_income"])
        try:
            failure, stop = history.play(fineract, env, ex["kind"], steps, include_known=True, **options)
        except (RuntimeError, HTTPException, OSError) as error:
            print(f"ERROR {name}: {error}")
            failures += 1
            continue
        rule = failure.rule if failure else None
        expected = ex["expect"]
        problem = not_played(steps[:stop])   # the steps before the failing one, or all of them
        required_step = len(steps) - 1 if expected else len(steps)
        outcome = "DIFF"
        if failure and failure.inconclusive == "ERROR":
            outcome = "ERROR"
        elif not problem and rule == expected and stop == required_step:
            if failure and failure.inconclusive:
                outcome = failure.inconclusive
            elif not failure or (failure.diagnostic == ex.get("diagnostic")
                                 and failure.directions == ex.get("directions", failure.directions)):
                outcome = "OK"
        failures += outcome != "OK"
        if outcome == "DIFF" and failure and "directions" in ex and rule == expected:
            problem = problem or f"expected directions {ex['directions']}, got {failure.directions}"
        where = f" at step {stop+1}" if failure and stop < len(steps) else ""
        print(f"{outcome:<4} {name} ({ex['ticket']}): expected {expected or 'no failure'}, got {failure or 'no failure'}{where}"
              + (f", but {problem}" if problem else ""))
    sys.exit(1 if failures else 0)


def investigate_finding(args):
    with open(args.findings) as f:
        items = json.load(f)
    if not 0 <= args.index < len(items) or not 0 <= args.limit <= 20:
        sys.exit("Choose an existing zero-based finding index and a limit from 0 to 20")
    try:
        fineract, env = connect(args)
    except (RuntimeError, OSError, HTTPException, ValueError, KeyError) as error:
        sys.exit(f"ERROR setup {error}")
    inconclusive = False
    for label, outcome, detail in investigation.run(fineract, env, items[args.index], args.limit):
        print(f"{label} {outcome} {detail}", flush=True)
        inconclusive |= outcome in ("ERROR", "UNCONFIRMED")
    if inconclusive:
        sys.exit(2)


def investigate(args):
    try:
        fineract, env = connect(args)
    except (RuntimeError, OSError, KeyError, ValueError) as error:
        sys.exit(f"ERROR setup {error}")
    failed = False
    for label, example in refunds.variants():
        outcome, detail = refunds.run(fineract, env, example)
        print(f"{outcome} {label} {detail}", flush=True)
        failed |= outcome != "PASS"
    sys.exit(int(failed))


COMMON_OPTIONS = {
    "--url": os.environ.get("FINERACT_URL", "https://localhost:8443"),
    "--user": "mifos",
    "--password": "password",
    "--tenant": "default",
}


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m ahs", description="Random loan histories against a Fineract test server.")
    # The same options are accepted after the command too. There they have no default of their own, so leaving
    # one out does not overwrite a value given before the command.
    after_command = argparse.ArgumentParser(add_help=False)
    for option, default in COMMON_OPTIONS.items():
        parser.add_argument(option, default=default)
        after_command.add_argument(option, default=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("search", parents=[after_command], help="run random histories for a while and save the failures found")
    p.add_argument("--seconds", type=int, default=600)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--length", type=int, default=14)
    p.add_argument("--include-known", action="store_true", help="do not steer around known failures")
    p.add_argument("--count", type=int, help="maximum seeds to attempt")
    p.add_argument("--generator", choices=("legacy", "v2", "lifecycle"), default="v2")
    p.add_argument("--focus", choices=("fee-refund",), help="sample plans likely to refund a credit after paying fees")
    p.set_defaults(run=search)
    p = sub.add_parser("shrink", parents=[after_command], help="shrink the failures in a findings file")
    p.add_argument("findings")
    p.add_argument("--all", action="store_true", help="shrink every failure, not only the first of each kind")
    p.add_argument("--output", help="save confirmed shorter histories to a new JSON file")
    p.set_defaults(run=shrink)
    p = sub.add_parser("replay", parents=[after_command], help="replay the fixed examples and compare with the expected result")
    p.add_argument("examples", nargs="*", help="example names (default: all)")
    p.set_defaults(run=replay)
    p = sub.add_parser("investigate-3006", parents=[after_command], help="compare eight fee refund histories")
    p.set_defaults(run=investigate)
    p = sub.add_parser("investigate", parents=[after_command], help="replay a saved finding and nearby variants")
    p.add_argument("findings")
    p.add_argument("--index", type=int, default=0)
    p.add_argument("--limit", type=int, default=8, help="0 for original only, maximum 20")
    p.set_defaults(run=investigate_finding)
    return parser


def main():
    args = build_parser().parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
