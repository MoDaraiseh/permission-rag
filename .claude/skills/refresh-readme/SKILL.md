---
name: refresh-readme
description: Update the figures and examples quoted in README.md (the leakage banner, test counts, JSON responses, Mermaid diagrams) from real runs so they match the code. Use after a change that adds tests or attack kinds, changes a response shape, or when asked to update the README.
---

# Refresh the README from real output

Every figure and example in the README comes from a real run. Never edit a number or a JSON
response by hand.

## Leakage banner

1. Run `make test` and keep the output (it must end `LEAKAGE RATE: 0.00%`; if not, stop: that is
   a bug, not a docs task).
2. Replace the block under "The run ends with a banner like this" in README "Quick start" with the
   lines from `LEAKAGE RATE:` to `report: reports/leakage_report.json`, unchanged.
3. Search for other quoted totals: `grep -n "0/[0-9]\+\|passed" README.md evals/README.md`.

## JSON examples

The examples come from the offline generator over the fixture corpus (`tenant_alpha` employee) or
the template corpus. To capture one, add a throwaway test in `tests/leakage/` that uses the `db`
and `client` fixtures, posts the question with the user's key (`db.keys[Who(tenant, role)]`) and
writes the response JSON to the scratchpad. Run it, delete the file, and paste the fields shown in
the README. Say "abridged" or "some fields omitted" when fields are dropped.

## Diagrams

After editing a Mermaid block, render it (mermaid v11 in Playwright's Chromium) and confirm it
parses: a diagram GitHub cannot render is worse than none. Keep labels free of characters Mermaid
treats as syntax (`()`, `{}`, `"` inside labels; use `<br/>` for line breaks).

## Then

Reread any sentence next to a changed figure ("all N kinds", "about M tests") and fix claims the
new numbers no longer support, then run the `verify` skill.
