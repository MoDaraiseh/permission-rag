---
name: run-eval
description: Run the permission-rag answer eval (evals/run.py) — the free offline variant, or the paid Claude variants — through its harness gate, and report the results with their confidence intervals. Use when asked to evaluate answers, compare routing against all-Opus, check eval scores, or after changing generators, the router or the prompt.
---

# Run the answer eval

Needs the main database ingested (`make ingest`) and dev users (`make users`).

## The harness gate

`evals/run.py` refuses to run if `evals/run.py`, `grading.py`, `judge.py`, `cases.jsonl` or
`law_cases.yaml` changed since the last approval (`.claude/hillclimb/answers/_state.json`).
Approval is the user's decision: show them what changed and let them run
`.venv/bin/python -m evals.run --approve-harness`. Never approve on their behalf to get a run
through.

## Free

```bash
make eval-offline     # variant v1: extractive answers, no judge, programmatic metrics only
```

## Paid (ask the user first; each run bills their Anthropic account)

```bash
.venv/bin/python -m evals.run --selftest    # 4 judge calls: an oracle must pass, nulls must fail
.venv/bin/python -m evals.run --limit 5     # pilot: prints measured cost and latency
make eval                                   # baseline: all answers on Opus 5.5 + Sonnet judge
make eval-routed                            # variant v2: rule-based Sonnet / Opus routing
```

Run the selftest and a pilot first, and quote the pilot's measured cost before the full run. The
cache is off in evals (`--cache` turns it on) so every repetition is a fresh model call.

## Reading results

- Output: `.claude/hillclimb/answers/<variant>/results.jsonl`, `traces/`, `errors.jsonl` (gitignored).
  Runs resume; errored attempts are retried, never scored.
- Report each metric with its Wilson 95% interval and n. With 60 cases the interval is about ±12
  points: call smaller differences noise.
- `lang_ok` reads the script of the answer, not its quality. `no_leak` failing on any permission
  case is a security finding: stop and investigate before anything else.
- Do not put numbers in README.md or evals/README.md unless the user asks; when they do, quote the
  run's own output and say which variant and date it came from.
