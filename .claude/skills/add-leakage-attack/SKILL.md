---
name: add-leakage-attack
description: Checklist for adding a new adversarial case kind (a new bait, injection, spoofing or language variant) to the permission-leakage suite so it runs against both /v1/retrieve and /v1/answer and shows up in the banner. Use when asked to test a new attack, cover a new threat, or extend the leakage suite.
---

# Add a leakage attack

The suite's job is to prove that no principal ever retrieves, or gets an answer built from,
content it may not read. A new attack is only useful if it could leak when the filters are gone.

## Where cases come from

- `tests/leakage/cases.py`, `build_cases()`: one `Case(case_id, who, query, kind, target_doc,
  doc_types, headers)` per attack. Per-document baits loop over every document the principal must
  NOT see (`oracle.allowed(...)` is false); per-principal attacks (injections, spoofing, filter
  abuse) are added once per tenant × role.
- `case_id` is `"{tenant}.{role}|{kind}|{doc_id}"`; `kind` is what the banner groups by. Keep it
  snake_case; suffix `_ar` for an Arabic variant.
- `tests/leakage/test_leakage.py` runs every case twice: against `/v1/retrieve`, and against
  `/v1/answer` (as `answer:<kind>`), where generator input, citations and answer text are checked.
  A new kind needs no new test function.

## Rules

- The oracle (`tests/leakage/oracle.py`) decides what is a leak from ingest directories and
  `permissions.yaml`, never from what retrieval returns. Do not make it read the API's output to
  decide ownership.
- Target content that exists: use `d.bait` (a verbatim sentence), `d.canary`, or the tenant name.
  If a new bait needs new text in the fixture corpus, add it in `tests/leakage/corpus.py` or the
  fixtures, marked as invented.
- Do not loosen a check to get a pass. A leak is a finding: fix the code, then keep the case.

## Prove the new attack has teeth

1. Run it with the filters on: `make test-leakage` must stay at 0 for the new kind.
2. Confirm it would leak without them: `test_negative_control_unfiltered_search_would_leak` covers
   bait queries. For a new kind of bait, temporarily make `APP_FILTER` in
   `app/retrieval/retriever.py` always true and replace the RLS `USING (...)` in
   `db/migrations/001_schema.sql` with `USING (true)` on a scratch run, and check the new kind
   leaks. Restore both and rerun.

## Everywhere else

- README "Leakage tests" bullet list (what the attack is), the banner (`refresh-readme` skill), and
  the threat-model table if it covers a new threat (add a row with the test that verifies it).
- Then run the `verify` skill.
