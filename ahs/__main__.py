"""Command line:

  python -m ahs search  [--seconds 600] [--seed 1] [--length 14] [--include-known]
  python -m ahs shrink  FINDINGS.json
  python -m ahs replay  [EXAMPLE ...]

Common options, before or after the command:
  --url https://localhost:8443  --user mifos  --password password  --tenant default
"""
import argparse
import collections
import json
import os
import sys
import time

from . import environment, examples, history
from .client import Fineract
from .environment import KINDS


def connect(args):
    fineract = Fineract(args.url, args.user, args.password, args.tenant)
    cache = f".ahs-env-{fineract.host}-{fineract.port}-{args.tenant}.json"
    return fineract, environment.load_or_create(fineract, cache)


def search(args):
    fineract, env = connect(args)
    found = collections.OrderedDict()
    tried = collections.Counter()
    errors = []
    out = f"findings-{args.seed}.json"
    started, seed, histories, errors_in_a_row = time.time(), args.seed, 0, 0
    while time.time() - started < args.seconds:
        kind = KINDS[seed % len(KINDS)]
        steps = history.generate(seed, args.length)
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
        for s in steps[:stop + 1]:
            tried[(s["op"], {True: "done", False: "refused", None: "skipped"}.get(s.get("result")))] += 1
        if failure:
            found.setdefault((kind, failure.rule), []).append({"seed": seed, "steps": steps, "failure": str(failure)})
            save(out, found, args.include_known)  # saved as they are found, so a crash later loses nothing
        seed += 1
        histories += 1
    elapsed = max(time.time() - started, 1)
    print(f"{histories} histories, {fineract.calls} API calls, {elapsed:.0f}s = {histories * 3600 / elapsed:.0f} histories/hour")
    print("operations (done/refused):", " ".join(
        f"{op}:{tried[(op, 'done')]}/{tried[(op, 'refused')]}" for op in sorted({o for o, _ in tried})))
    for (kind, rule), hits in sorted(found.items(), key=lambda x: -len(x[1])):
        print(f"FAIL {kind} {rule} x{len(hits)} first seed {hits[0]['seed']}: {hits[0]['failure'][:300]}")
    if errors:
        print(f"{len(errors)} histories could not run (not findings), first: {errors[0]['error'][:200]}")
    save(out, found, args.include_known)
    print("saved", out)


def save(out, found, include_known):
    with open(out, "w") as f:
        json.dump([{"kind": k, "rule": r, **hits[0], "include_known": include_known} for (k, r), hits in found.items()], f, indent=1)


def shrink(args):
    fineract, env = connect(args)
    with open(args.findings) as f:
        findings = json.load(f)
    for item in findings:
        started = time.time()
        steps = [{k: v for k, v in s.items() if k not in ("result", "refusal")} for s in item["steps"]]
        short, replays, failure = history.shrink(fineract, env, item["kind"], steps, item["rule"], item.get("include_known", False))
        print(f"\n[{item['kind']} {item['rule']}] seed {item['seed']}: {len(item['steps'])} -> {len(short)} steps, "
              f"{replays} replays, {time.time() - started:.0f}s")
        print("  " + failure[:400])
        print("  " + history.describe(item["kind"], short).replace("\n", "\n  "))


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
        steps = [dict(s) for s in ex["steps"]]
        failure, stop = history.play(fineract, env, ex["kind"], steps, include_known=True)
        rule = failure.rule if failure else None
        expected = ex["expect"]
        ok = rule == expected or (expected and rule and rule.startswith(expected))
        problem = not_played(steps[:stop])   # the steps before the failing one, or all of them
        ok = ok and not problem
        failures += not ok
        print(f"{'OK  ' if ok else 'DIFF'} {name} ({ex['ticket']}): expected {expected or 'no failure'}, got {failure or 'no failure'}"
              + (f", but {problem}" if problem else ""))
    sys.exit(1 if failures else 0)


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
    p.set_defaults(run=search)
    p = sub.add_parser("shrink", parents=[after_command], help="shrink the failures in a findings file")
    p.add_argument("findings")
    p.set_defaults(run=shrink)
    p = sub.add_parser("replay", parents=[after_command], help="replay the fixed examples and compare with the expected result")
    p.add_argument("examples", nargs="*", help="example names (default: all)")
    p.set_defaults(run=replay)
    return parser


def main():
    args = build_parser().parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
