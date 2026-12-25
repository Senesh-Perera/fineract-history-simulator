# Account History Simulator (prototype)

A personal GSoC 2027 prototype for Apache Fineract. Not an Apache Software Foundation project.
Apache Fineract is a trademark of the Apache Software Foundation.

A small prototype for the GSoC 2027 idea
"[Random account histories to find money bugs](https://lists.apache.org/thread/o2sppwmkgpmlk9hf3gym5gykfq9bhlv6)"
([write-up](https://gist.github.com/Senesh-Perera/1eb17d1f1e967a5ec4cfe428e9d2a568)).

It plays random loan histories (disburse, repay, undo, refunds, chargebacks, write-off, charge-off, re-age, COB, ...)
against a Fineract test server through the REST API, checks money rules after each accepted step, and tries
to shorten a failure while keeping the same symptom.

This is a Python prototype to test the idea quickly. The GSoC project would rebuild it in Java inside Fineract's
test modules, using `fineract-client-feign`, and print failures as Cucumber scenarios using the existing E2E steps.

## Requirements

- Python 3.10 or later. Standard library only, nothing to install.
- A running Fineract test server with a throwaway database. **Never point it at real data**: it creates GL
  accounts, products, clients and loans, and moves the tenant's business date.

## Usage

```
python -m ahs replay                      # replay the fixed examples below and compare with the expected rule
python -m ahs search --seconds 600        # random histories for 10 minutes; failures saved to findings-<seed>.json
python -m ahs shrink findings-1.json      # shrink the first failure of each kind (--all: every failure)
```

Options for every command: `--url https://localhost:8443`, `--user`, `--password`, `--tenant`.
Options for `search`: `--seconds`, `--seed`, `--length`, `--include-known` (by default the search steers around
failures already found, see `ahs/known.py`).

The first run saves the products it created in `.ahs-env-<host>-<port>-<tenant>.json` and later runs reuse them.
If the database was reset, they are created again.

`search` saves findings and separates inconclusive responses as described below.
Running it again with the same seed writes a new file (`findings-1-2.json`, ...), so
earlier findings are never replaced. By default `shrink` groups by loan type, rule, operation and affected fields because
those are often the same bug.

`replay` requires the expected failure at the specified final step and acceptance of all earlier
steps. Controls must complete every step. An OK for a known failure means the expected
symptom appeared. A healthy build can therefore produce DIFF on an old example.

### Server responses

For FINERACT-3614 the final repayment must return HTTP 500 with the diagnostic
`Loop exceeded 400 iterations` (optionally followed by `. Possible infinite loop.`)
in a recognized message field. A generic 500 at that step
is UNCONFIRMED even if an operator can see the exception in the server log. The prototype
does not read logs. A failure on an earlier step cannot match.

Service errors such as gateway timeouts and incomplete reads are ERROR. Fineract also
uses HTTP 503 for some refused chargebacks and write-off reversals, and HTTP 501 for
unsupported re-amortization. Only the specific operation, status and structured code
pairs in `ahs/model.py` take the ordinary refusal path, which checks the loan again.

Search writes ambiguous responses and service or read failures returned by a step
to `findings-<seed>.json.inconclusive.json` alongside the main file. Setup and connection
exceptions are printed separately. Search exits 2 on incomplete runs of this kind.
Replay exits 1 for any unmatched example. Investigation exits 2 for an ERROR or
UNCONFIRMED result. Neither shrinking nor investigation treats those as a reproduction.

### Seeded search and saved findings

```sh
python -m ahs search --generator v2 --seed 100 --length 14 --count 20 --seconds 600
python -m ahs search --generator lifecycle --seed 100 --length 14 --count 20 --seconds 600
python -m ahs search --generator legacy --seed 100 --length 14 --count 20
python -m ahs search --focus fee-refund --seed 80001 --count 20 --seconds 300
python -m ahs investigate findings-100.json --index 0 --limit 0
python -m ahs investigate findings-100.json --index 0 --limit 8
python -m tests.coverage_probe
```

Search defaults to `v2`. Specify `legacy` to regenerate earlier seeds. Direct Python calls to
`history.generate(seed)` retain the legacy default. The seed and version determine a plan.
The live loan determines which steps apply. The time and optional seed count limits are checked
between histories. Search saves attempted steps through the first failure, including recorded
skips, refusals and accepted operations. It leaves existing files intact.

`lifecycle` uses the same operations, amount choices and backdating as v2. At steps
2, 5, 8 and every third step thereafter it tries to move the business date to one day
before, on or one day after the next reachable installment date. It reads the current
schedule before the step, so a changed schedule affects subsequent choices. Other steps
keep the later of the current business date and their v2 date. Saved findings store the
resolved dates for replay. A deliberate shrinking attempt can still try every step on day zero.

Compare the two generators with the same starting seed, count, length and loan settings.
The final due date metric counts histories with at least one accepted operation on a
business date at or beyond the last due date in the preceding snapshot. A transaction
may be backdated. Reaching that date does not imply a paid-off loan. A second counter
tracks histories with an accepted re-age or re-amortization. Neither counts refusals or skips. The same line also
shows the final due date count without close of business, and how many histories have a repayment dated there.

Use `--focus fee-refund` when you want more attempts at refunds involving fees. It scans
up to 100,000 plans from the starting seed. It selects histories with a fee, a later repayment,
and a subsequent credit refund where planned repayments by then exceed the initial 600 disbursed.
The sequence may include other operations. The filter leaves generated steps unchanged.
`--count` limits attempts sent to the server. The time limit also covers scanning.
This is a targeted sample. Skipped or refused steps may prevent a refund. Compare the
accepted partial and full counts in the output to see what actually ran.

V2 uses a separate seeded random stream for fees and refund choices. Fee amounts range from
0.01 to 20.00 and due dates use offsets of 0, 9, 18, 27, 36 or 45 days. Different offsets can
fall in one installment. At each refund, the simulator reads the current credit and chooses one
cent, half rounded down to cents, the balance less one cent, or all of it. Below one cent it
skips. With one cent every choice returns one cent. A recorded `refund_amount` takes precedence
on replay. A smaller available credit cannot silently reduce that amount. Old JSON without modes
or resolved refunds still uses its original `pick` and cap. The offline probe compares seeds
1 through 10,000 with 14 steps and independently assigns 49.70 to each refund.

`investigate` selects a zero-based finding index. It replays that finding on a new loan first.
Only a SAME result starts variants. Each gets another fresh loan, with one change such as a
one-cent amount shift, fee swap, due-date change or removal. The limit is 0 to 20 variants.
SAME requires the same rule, financial fields and final triggering operation. Where the rule
records a difference, its sign must also match. DIFFERENT means another failure.
PASS means no violation, INVALID flags changed acceptance, and ERROR covers
setup, service and read failures. UNCONFIRMED means the server failure lacked an
identifying diagnostic. Recorded no-ops are reported separately. A legacy record
without an operation cannot establish SAME. Matching the signature does not prove a common cause.

Shrinking rechecks the signature on the final replay. Older files without a triggering operation
use the first replay to establish it. Concrete refund amounts stay fixed when earlier steps are
removed. The operation and field checks may prevent further reduction.

### Replaying a reduced finding across builds

Use an isolated test tenant on each build, with the same product settings. Replace the
filenames and ports below with your own. The input file must contain a finding.

```sh
python -m ahs shrink findings-1448.json --output reduced.json --url https://127.0.0.1:19751
python -m ahs investigate reduced.json --limit 0 --url https://127.0.0.1:19751
python -m ahs investigate reduced.json --limit 0 --url https://127.0.0.1:19752
```

`--output` writes confirmed replays only and refuses to overwrite an existing file.
Use `--all` to try every finding. The seed identifies the original plan. Replay the
saved steps to reproduce the reduced case. Check the printed outcome, since an
investigation can complete normally even when the financial discrepancy persists.

The `directions` map records the sign of each supported difference. Examples include
schedule minus summary, ledger minus loan, and the residual balance on each receivable.
For older JSON the simulator uses a recorded fee balance when available, otherwise
it establishes the direction during the first replay. A sign match does not guarantee
the same root cause. Server errors have no financial direction.

For `JE-BALANCED`, the operation in the report is where the mismatch first appeared.
The journal detail identifies the transaction carrying it. These can differ when a backdated
payment causes Fineract to reprocess an earlier transaction. Matching ignores database IDs
and compares the types of the unbalanced transactions and the signs of their differences. Some older findings
name no transaction type anywhere. Those match on the signs alone, so compare the printed transactions yourself. Inspect the printed amounts
and dates before treating two results as the same accounting problem.

## Rules

Checked after every step (`ahs/rules.py`, `ahs/loan.py`). Each compares two views of the same money; none needs
to know the right amount.

| Rule | Known exceptions |
|---|---|
| Debits equal credits for every transaction | |
| A reversed transaction's journal entries net to zero on each account | |
| Repayment schedule and loan summary agree | Interest on products that recalculate it |
| Charges and loan summary agree | Written-off loans |
| A loan cannot both owe money and be overpaid | |
| A payment's portions add up to its amount | |
| Outstanding principal matches the loan portfolio account | Charged-off loans |
| The overpaid amount matches the overpayment liability account | |
| Cash in the ledger matches the money that moved | |
| A fully paid loan leaves nothing in the receivable accounts | Written-off and charged-off loans |
| A step never fails inside the server (HTTP 500 or a database error) | |
| A refused step changes nothing | |
| Undoing a transaction removes that transaction and nothing else | |
| Undoing a step on the same day restores the balances from before it | |
| Close of business never removes transactions | |

These are a first proposal, to be agreed on the dev list.

## Reported problems it found

| Ticket | Example | Rule that fails |
|---|---|---|
| [FINERACT-3595](https://issues.apache.org/jira/browse/FINERACT-3595) | `3595-writeoff-after-payment` | Principal vs loan portfolio GL (-143.00 vs 0.00) |
| [FINERACT-3596](https://issues.apache.org/jira/browse/FINERACT-3596) | `3596-waive-then-overpay` | Overpaid vs overpayment GL (74.70 vs 69.70) |
| [FINERACT-3597](https://issues.apache.org/jira/browse/FINERACT-3597) | `3597-chargeback-then-disburse`, `3597-chargeback-refund-adjust` | Schedule vs summary (554.43 vs 709.43); principal vs GL (581.70 vs 426.70) |

Each has a control (the same steps on the other loan type, or without the chargeback) that passes every rule.

Found by the random search itself (seed 65 in the test run below), then shrunk from 14 steps to 3:
[FINERACT-3614](https://issues.apache.org/jira/browse/FINERACT-3614). On a progressive loan with interest
recalculation, a repayment after re-amortization fails with HTTP 500 ("Loop exceeded 400 iterations"):
repay 100, re-amortize, repay 700 (example `3614-reamortize-then-repay`).

Seed 28 exposed a fee adjustment after a credit balance refund. On the parent of
[PR #7299](https://github.com/apache/fineract/pull/7299), two fees of 10 in different installments
left Fee Receivable at -10 and fee income at 10 after the full refund. The merge passed.
These regression examples expect a closed loan, no overpayment, zero Fee Receivable and
fee income equal to the fees charged (20 for two fees, 10 for one).

```sh
python -m ahs replay fee-refund-two fee-refund-recalc fee-refund-next-day fee-refund-first-only fee-refund-second-only fee-refund-cumulative
```

Also found while checking these rules for false alarms on healthy loans, not by the random search:
[FINERACT-3613](https://issues.apache.org/jira/browse/FINERACT-3613). On a cumulative loan with interest
recalculation, a payoff quote taken for a future date is too low when an installment falls due in between:
paying it leaves the loan open with 12.43 owing.

## FINERACT-3006 refund checks

Run these against a disposable test tenant. The commands change its business date and create
clients and loans. Run one command at a time.

```sh
python -m ahs replay 3006-partial-remaining 3006-full
python -m ahs investigate-3006
```

The two examples follow the [dev list discussion](https://lists.apache.org/thread/jg72wlkj2ftkkk1nmm0143lgyrw4phyp)
and [PR #7502](https://github.com/apache/fineract/pull/7502). On a progressive periodic accrual loan,
disburse 600, charge 13 and 7 in different installments, then repay 700. The examples verify the
schedule and paid fees before refunding. One refunds 10 then the balance, the other refunds all at
once. After each accepted refund the examples require zero Fee Receivable, fee income 20 and no
active accrual adjustment. The first partial refund must leave the loan Overpaid with the previous
credit less 10. Returning all remaining credit must close it with zero credit.

The investigation runs eight fresh loans covering both fee orders, same or different installments,
and both refund sequences. It leaves the examples unchanged. PASS shows each refund checkpoint.
FAIL shows the first failing refund step (numbered from 1), actual balances and expected state.
INVALID means the setup did not match or a step was refused or skipped. ERROR indicates a setup,
server or read error. Each case stops at its first problem. Any non-pass gives a nonzero exit.

For other histories, an accepted credit balance refund leaving a loan overpaid checks for a
nonzero Fee Receivable under periodic accrual when the fees were fully paid before and after
the refund. This excludes charged-off loans. The existing closed-loan check still applies.
A fee step can set `fee_amount` explicitly. Without it the charge remains 10 regardless of
the generic `amount` field, preserving saved histories and generated seeds.

## A test run

On apache/fineract develop at `dfc69ed7b7`, a laptop and a local PostgreSQL:

- `replay`: all 7 examples gave the expected result.
- `search --seconds 600 --seed 1 --include-known`: 83 histories of 14 steps (498 an hour, about 4,000 API calls),
  7 distinct failures. It found the FINERACT-3595 pattern again by itself, with a different first payment.
- `shrink`: each failure shrank from 14 steps to 2 to 4, in 15 to 67 seconds.

## Tests of the tool itself

`python -m unittest` checks the rules, the generator, the shrinker and the known list. It needs no server.

## Limits

- It checks that amounts agree, not that they are right: a wrong amount that is the same in the schedule, the
  summary and the ledger passes.
- Histories run one at a time, because the business date is tenant-wide.
- The rule list and its exceptions are not agreed yet; some failures may turn out to be expected behaviour.
- Some operations are mostly refused with these settings (for example re-amortize and the internal reprocess
  endpoint), so they are rarely exercised.

## Licence

Apache License 2.0.
