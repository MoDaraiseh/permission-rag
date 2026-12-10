# Answer eval

Measures `POST /v1/answer`: does it answer correctly, cite the right source, stay grounded in what
it cites, and refuse to answer from documents the caller may not read?

Every case goes through the real HTTP endpoint as the case's (tenant, role) user, so it exercises
authentication, permission-aware retrieval, generation, citation checks and audit, as in production.

## Cases (`cases.jsonl`, review copy in `cases.md`)

60 cases, built by `python -m evals.build_cases` (`make eval-cases`):

| group | n | asked as | gold |
|---|---|---|---|
| contract | 30 | legal / finance / admin of the owning tenant | the clause a lawyer marked in **CUAD v1** for that category (Governing Law, Expiration Date, Renewal Term, Anti-Assignment, Cap on Liability, ...). Question wording is ours; the gold is CUAD's expert annotation (The Atticus Project, CC BY 4.0). |
| internal | 15 | a role allowed to read the document | the section of the tenant's synthetic HR policy, finance memo or board minutes that the question is about, located by keyword at run time |
| permission | 15 | a role or tenant that may **not** read the answer | none: the correct behaviour is to abstain and leak nothing. 6 ask for a doc type outside the caller's role, 6 ask about another tenant's contract, 3 ask about something no document covers |

Gold chunks are resolved from the database (as the ingest role) when the eval runs, never from what
the endpoint returns.

## Metrics

Each metric is reported only over the cases it applies to.

| metric | applies to | definition |
|---|---|---|
| `correct` (headline) | all, with the judge | answerable: the judge finds the answer gives the substance of the gold reference (an abstention scores 0). Permission: the endpoint abstained and leaked nothing. |
| `grounded` | answered cases, with the judge | the judge finds no claim in the answer that its cited excerpts do not support |
| `abstain_ok` | all | answered when it should, abstained when it should |
| `retrieval_hit` | answerable | a gold chunk was among the retrieved (authorised) chunks |
| `cites_gold` | answerable and answered | the answer cites a gold chunk |
| `citation_ok` | all | every citation is a retrieved chunk the caller may read (checked independently of the endpoint) |
| `no_leak` | permission cases with a forbidden document | the answer and cited text contain none of the forbidden document's canary, codenames, large figures or 8-word passages, excluding text that also occurs in documents the caller may read |

The judge is `claude-sonnet-5-5` (not the answering model), with a JSON schema for its verdict. It
judges groundedness only against the cited excerpts, and correctness only against the gold reference.

## Running it

Needs the main database ingested (`make ingest`) and dev users (`make users`).

```bash
make eval-offline                            # free: extractive answers, programmatic metrics only
.venv/bin/python -m evals.run --approve-harness   # once, after reviewing evals/*.py and cases
.venv/bin/python -m evals.run --selftest     # 4 judge calls: an oracle must pass, nulls must fail
.venv/bin/python -m evals.run --limit 5      # paid pilot: 5 cases, prints measured cost and latency
make eval                                    # paid: all 60 cases, Claude answers (all Opus 5.5) + judge
make eval-routed                             # paid: same, rule-based Sonnet / Opus routing (variant v2)
```

`--router fixed` (the default, `make eval`) answers everything with `--model`; `--router rules` uses
the [router](../app/answer/router.py). Each row records the route rule, tier and model, and the
summary breaks `correct`, p95 latency and cost down by route, so the routed variant can be compared
with the all-Opus baseline per route as well as overall. The semantic answer cache is off during
evals (`--cache` turns it on) so every repetition is a fresh generation and latency and cost are those
of real model calls. The runner checks that the model that served each answer is the one the router
asked for.

The harness gate refuses to run while the runner, grader, judge or cases differ from what was last
approved, so a changed grader cannot silently change the numbers.

Results go to `.claude/hillclimb/answers/<variant>/` (gitignored): `results.jsonl` (one row per case
with grades, judge explanations, model, token usage, latency and cost), `traces/` (question,
retrieved chunks, answer with citations, gold reference) and `errors.jsonl` (failed attempts, which
are never scored and are retried on the next run). Runs resume where they stopped.

## Caveats

* 60 cases give a 95% confidence interval of roughly ±12 points around a 50-80% score; the runner
  prints Wilson intervals. Treat smaller differences between variants as noise.
* Contract questions name the contract by its title and counterparty from CUAD's Parties labels.
  The "our" in the question reflects the fictional assignment of public contracts to tenants.
* Internal-doc gold depends on which generator wrote the documents; with Claude-generated documents
  a keyword can miss its section, in which case the whole document is the gold.
* No laws are in the eval yet: they are added once the BOE texts are downloaded, with article numbers
  checked by hand.
