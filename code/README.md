# Campaign Plan Agent

## Run

From the repository root:

```bash
python3 code/main.py
python3 code/evaluator.py
```

The first command reads `dataset/marketing_requests.csv` and writes `output.csv`.
The second command validates JSON shape, case coverage, budgets, eligible scopes,
campaign ads, ad limits, and evidence-reference structure.

## Evidence and decision logic

The agent joins eligible case scopes to delivery, outcome, and secondary-metric reports.
It applies `as_of` and report settlement dates, rejects unsettled or limit-failing
secondary evidence, and ranks confirmed cost-per-outcome candidates by CPO. It also
supports the `max_confirmed_outcomes` and `net_value` request objectives.

Completed A/B comparisons are linked by delivery and report cutoff. Requests that
call for a creative edit or test receive an explicit proposed arm comparison. Video
segment metrics are used as timestamped creative evidence when available.

## Determinism and cost

The solution makes no model API calls. It is fully deterministic Python/SQLite code.
There is no nondeterministic sampling or external network dependency.
