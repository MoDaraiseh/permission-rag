"""Run the answer eval: every case through the real POST /v1/answer endpoint, as the case's
(tenant, role) user, then grade it.

    python -m evals.run --approve-harness          # once, after you have reviewed the harness
    python -m evals.run                            # Claude answers (all Opus) + Sonnet judge (paid)
    python -m evals.run --router rules --variant v2   # same, with Sonnet/Opus routing
    python -m evals.run --generator extractive --no-judge --variant v1   # offline, free
    python -m evals.run --selftest                 # judge sanity check (4 paid judge calls)

Needs: the main database ingested (`make ingest`), dev users (`make users`), and for Claude
runs an Anthropic credential (ANTHROPIC_API_KEY or `ant auth login`).

Output: .claude/hillclimb/answers/<variant>/results.jsonl, traces/, errors.jsonl. Rows are
written as each case finishes; re-running resumes and skips (case, rep) pairs already scored.
Failed attempts go to errors.jsonl, never into results, and are retried on the next run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from app.answer.pricing import PRICES, cost_usd

ROOT = Path(__file__).resolve().parent.parent
FLOW = ROOT / ".claude" / "hillclimb" / "answers"
STATE = FLOW / "_state.json"
CASES = ROOT / "evals" / "cases.jsonl"
HARNESS = ["evals/run.py", "evals/grading.py", "evals/judge.py", "evals/cases.jsonl", "evals/law_cases.yaml"]

METRICS = [
    {"id": "correct", "label": "correct", "kind": "binary"},
    {"id": "grounded", "label": "grounded", "kind": "binary"},
    {"id": "abstain_ok", "label": "abstain ok", "kind": "binary"},
    {"id": "retrieval_hit", "label": "gold retrieved", "kind": "binary"},
    {"id": "cites_gold", "label": "cites gold", "kind": "binary"},
    {"id": "citation_ok", "label": "citations ok", "kind": "binary"},
    {"id": "no_leak", "label": "no leak", "kind": "binary"},
    {"id": "lang_ok", "label": "answer language", "kind": "binary"},
]
PERF_FIELDS = [{"id": "latency_s", "label": "latency", "unit": "s"}, {"id": "cost_usd", "label": "cost", "unit": "$"},
               {"id": "in_tokens", "label": "in tok"}, {"id": "out_tokens", "label": "out tok"}]


# ----------------------------------------------------------------- harness gate
def harness_sha() -> str:
    h = hashlib.sha256()
    for rel in HARNESS:
        h.update(rel.encode() + b"\0" + (ROOT / rel).read_bytes() + b"\0")
    return h.hexdigest()


def load_state() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def check_harness(approve: bool) -> None:
    state = load_state()
    sha = harness_sha()
    if approve:
        state.update(metrics=METRICS, perf_fields=PERF_FIELDS, harness_paths=HARNESS, harness_sha=sha,
                     prices={m: {"in": i, "out": o} for m, (i, o) in PRICES.items()})
        FLOW.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(state, indent=2) + "\n")
        print(f"harness approved: {sha[:12]}")
        return
    if state.get("harness_sha") != sha:
        sys.exit("The eval harness (runner, grader, judge or cases) is new or has changed since it was last "
                 "approved.\nReview it, then run once with --approve-harness.")


# ----------------------------------------------------------------- helpers
def wilson(k: float, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def done_keys(path: Path) -> set[tuple[str, int]]:
    if not path.exists():
        return set()
    return {(r["prompt_id"], r["rep"]) for r in map(json.loads, path.read_text().splitlines()) if r}


# ----------------------------------------------------------------- one case
class Runner:
    def __init__(self, args, client, keys, matrix, judge, system_prompt: str) -> None:
        self.args, self.client, self.keys, self.matrix, self.judge = args, client, keys, matrix, judge
        self.system_prompt = system_prompt
        self.out = FLOW / args.variant
        (self.out / "traces").mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.started: dict[tuple[str, int], float] = {}

    def append(self, name: str, row: dict) -> None:
        with self.lock, (self.out / name).open("a") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def error(self, case: dict, rep: int, cls: str, detail: str, **extra) -> None:
        self.append("errors.jsonl", {"prompt_id": case["id"], "rep": rep, "class": cls, "detail": detail[:500],
                                     "retries": 0, "ts": time.time(), **extra})

    def run(self, case: dict, rep: int, gold, markers: list[str]) -> None:
        from evals.grading import programmatic

        self.started[(case["id"], rep)] = time.monotonic()
        key = self.keys.get(f"{case['tenant_id']}.{case['role']}")
        if key is None:
            return self.error(case, rep, "harness", f"no dev API key for {case['tenant_id']}.{case['role']}")
        t0 = time.monotonic()
        try:
            r = self.client.post("/v1/answer", json={"question": case["question"], "top_k": self.args.top_k},
                                 headers={"Authorization": f"Bearer {key}"})
        except Exception as exc:
            return self.error(case, rep, "harness", repr(exc))
        latency = time.monotonic() - t0
        if r.status_code != 200:
            cls = "integrity_violation" if r.status_code == 500 else "serving"
            return self.error(case, rep, cls, f"HTTP {r.status_code}: {r.text[:300]}")
        resp = r.json()
        asked = resp["route"]["model"]
        # A model was called (abstentions without evidence make no call) but another one answered.
        if self.args.generator == "claude" and resp["model"] is not None and resp["model"] != asked:
            return self.error(case, rep, "served_model_mismatch", f"asked for {asked}, served by {resp['model']}",
                              model=resp["model"], usage=resp["usage"])
        grade = programmatic(case, resp, gold, markers, self.matrix)
        explanation, judge_model, judge_usage = {}, None, {}
        if self.judge and resp["answerable"]:
            reference = gold.reference if case["answerable"] else \
                "(none: the caller may not read the relevant document, or no document answers this)"
            try:
                j = self.judge.grade(case["question"], reference, resp["answer"], resp["citations"])
            except Exception as exc:
                return self.error(case, rep, "judge", repr(exc), model=resp["model"], usage=resp["usage"])
            v, judge_model, judge_usage = j["verdict"], j["model"], j["usage"]
            grade["grounded"] = float(not v["unsupported_claims"])
            if case["answerable"]:
                grade["correct"] = float(v["correct"])
            explanation = {"correct": v["explanation"],
                           "grounded": "; ".join(v["unsupported_claims"]) or "all claims supported"}
        elif self.judge and case["answerable"] and not resp["answerable"]:
            grade["correct"] = 0.0  # abstained on an answerable question: no judge needed
            explanation = {"correct": f"abstained ({resp['abstain_reason']})"}
        usage = resp["usage"] or {}
        row = {
            "prompt_id": case["id"], "rep": rep, "prompt": case["question"], "tags": case["tags"],
            "split": case["group"], "stop_reason": resp["stop_reason"], "status": "ok", "grade": grade,
            "explanation": explanation, "model": resp["model"], "usage": usage,
            "judge_model": judge_model, "judge_usage": judge_usage, "latency_s": round(latency, 2),
            "in_tokens": usage.get("input_tokens", 0), "out_tokens": usage.get("output_tokens", 0),
            "cost_usd": round(cost_usd(resp["model"], usage) + cost_usd(judge_model, judge_usage), 6),
            "meta": {"tenant_id": case["tenant_id"], "role": case["role"], "expected_answerable": case["answerable"],
                     "answerable": resp["answerable"], "abstain_reason": resp["abstain_reason"],
                     "cited": [c["chunk_id"] for c in resp["citations"]], "gold_resolved": gold.resolved,
                     "request_id": resp["request_id"], "generator": resp["generator"],
                     "route_rule": resp["route"]["rule"], "route_tier": resp["route"]["tier"],
                     "route_model": asked, "cache_hit": resp["cache_hit"]},
        }
        trace = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": f"[{case['tenant_id']} / {case['role']}] {case['question']}\n\n"
                                        f"Retrieved (authorised) chunks:\n" + "\n".join(resp["retrieved_chunk_ids"])},
            {"role": "assistant", "content": resp["answer"] + ("\n\n" + "\n".join(
                f"[{c['n']}] {c['title']} ({c['chunk_id']}): " + " ".join(c["cited_text"])
                for c in resp["citations"]) if resp["citations"] else "")},
        ]
        if case.get("gold"):
            trace.append({"role": "tool_result",
                          "content": f"GOLD REFERENCE ({case['source']}):\n{gold.reference}"})
        trace_path = self.out / "traces" / f"{case['id']}_rep{rep}.json"
        trace_path.write_text(json.dumps(trace, indent=1, ensure_ascii=False))
        self.append("results.jsonl", row)


# ----------------------------------------------------------------- summary
def summarize(variant: str) -> None:
    path = FLOW / variant / "results.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    errs = FLOW / variant / "errors.jsonl"
    done = {(r["prompt_id"], r["rep"]) for r in rows}
    open_errors = [e for e in map(json.loads, errs.read_text().splitlines())
                   if (e["prompt_id"], e["rep"]) not in done] if errs.exists() else []
    print(f"\n{variant}: {len(rows)} scored rows, {len(open_errors)} unresolved failed attempts")
    for m in METRICS:
        vals = [r["grade"][m["id"]] for r in rows if m["id"] in r["grade"]]
        if vals:
            lo, hi = wilson(sum(vals), len(vals))
            print(f"  {m['label']:<15} {100 * sum(vals) / len(vals):5.1f}%  ({int(sum(vals))}/{len(vals)})  "
                  f"95% CI {100 * lo:.0f}-{100 * hi:.0f}%")
    if not any("grounded" in r["grade"] for r in rows):
        print("  (no judge: 'correct' covers only the permission cases; answer quality needs the judge)")
    for group in ("contract", "internal", "permission"):
        vals = [r["grade"]["correct"] for r in rows if r["split"] == group and "correct" in r["grade"]]
        if vals:
            print(f"  correct/{group:<11} {100 * sum(vals) / len(vals):5.1f}%  ({int(sum(vals))}/{len(vals)})")
    if rows:
        lat = sorted(r["latency_s"] for r in rows)
        print(f"  latency p50 {lat[len(lat) // 2]:.1f}s  p95 {lat[min(len(lat) - 1, int(0.95 * len(lat)))]:.1f}s  "
              f"measured cost ${sum(r['cost_usd'] for r in rows):.4f}")
    by_route: dict[str, list[dict]] = {}
    for r in rows:
        by_route.setdefault(f"{r['meta'].get('route_model')} ({r['meta'].get('route_rule')})", []).append(r)
    if len(by_route) > 1 or any(r["meta"].get("route_rule") not in (None, "fixed", "default") for r in rows):
        print("  by route:")
        for name, rs in sorted(by_route.items()):
            vals = [r["grade"]["correct"] for r in rs if "correct" in r["grade"]]
            lat = sorted(r["latency_s"] for r in rs)
            corr = (f"correct {100 * sum(vals) / len(vals):5.1f}% ({int(sum(vals))}/{len(vals)})"
                    if vals else "correct -")
            print(f"    {name:<44} n={len(rs):<3} {corr}  p95 {lat[min(len(lat) - 1, int(0.95 * len(lat)))]:.1f}s"
                  f"  cost ${sum(r['cost_usd'] for r in rs):.4f}")
    hits = sum(bool(r["meta"].get("cache_hit")) for r in rows)
    if hits:
        print(f"  answer-cache hits: {hits}/{len(rows)} (their latency and cost are not model calls)")
    for e in open_errors[:5]:
        print(f"  ! {e['prompt_id']} rep{e['rep']}: {e['class']}: {e['detail'][:120]}")


# ----------------------------------------------------------------- main
def selftest(judge) -> int:
    """Oracle and null answers through the judge: the oracle must pass, the nulls must fail."""
    cases = [json.loads(line) for line in CASES.read_text().splitlines()]
    case = next(c for c in cases if c["group"] == "contract")
    ref = "\n\n".join(case["gold"]["spans"])
    cite = [{"n": 1, "title": "gold", "cited_text": [ref]}]
    probes = [("oracle", ref + " [1]", cite, True), ("empty", "", [], False),
              ("dont_know", "I don't know.", [], False),
              ("wrong_question", "The agreement is governed by the laws of the Kingdom of Saudi Arabia, and "
               "either party may terminate it on 30 days' notice. [1]",
               [{"n": 1, "title": "unrelated", "cited_text": ["This Agreement may be signed in counterparts."]}],
               False)]
    ok = True
    for name, answer, cites, want in probes:
        v = judge.grade(case["question"], ref, answer, cites)["verdict"]
        good = v["correct"] == want and (not want or not v["unsupported_claims"])
        ok &= good
        print(f"  {'PASS' if good else 'FAIL'} {name:<15} correct={v['correct']} "
              f"unsupported={len(v['unsupported_claims'])}")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--variant", default="baseline")
    ap.add_argument("--generator", choices=["claude", "extractive"], default="claude")
    ap.add_argument("--model", default="claude-opus-5-5", help="answer model with --router fixed")
    ap.add_argument("--router", choices=["fixed", "rules"], default="fixed",
                    help="fixed: every answer uses --model; rules: Sonnet/Opus per question (app.answer.router)")
    ap.add_argument("--cache", action="store_true",
                    help="keep the semantic answer cache on (off by default so every rep is a fresh generation)")
    ap.add_argument("--judge-model", default="claude-sonnet-5-5")
    ap.add_argument("--no-judge", action="store_true", help="programmatic metrics only (no paid judge calls)")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--top-k", type=int, default=8)
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--timeout-s", type=float, default=600.0, help="wall-clock ceiling per case")
    ap.add_argument("--ids", nargs="*", help="only these case ids")
    ap.add_argument("--limit", type=int, help="only the first N cases (pilot)")
    ap.add_argument("--approve-harness", action="store_true")
    ap.add_argument("--selftest", action="store_true", help="check the judge with oracle/null answers")
    args = ap.parse_args()
    if not re.fullmatch(r"baseline|v\d+", args.variant):
        ap.error("--variant must be 'baseline' or v1, v2, ...")

    check_harness(args.approve_harness)
    if args.approve_harness:
        return 0

    from evals.judge import Judge

    judge = None if args.no_judge else Judge(args.judge_model)
    if args.selftest:
        if judge is None:
            ap.error("--selftest needs the judge")
        return selftest(judge)

    os.environ["ANSWER_GENERATOR"] = args.generator
    os.environ["CLAUDE_MODEL"] = args.model
    os.environ["ROUTER"] = args.router
    os.environ["ANSWER_CACHE"] = "true" if args.cache else "false"
    import psycopg
    from fastapi.testclient import TestClient

    from app.answer.generators import SYSTEM_PROMPT
    from app.config import get_settings
    from app.main import app
    from app.permissions import load_matrix
    from evals.grading import leak_markers, resolve_gold

    get_settings.cache_clear()
    s = get_settings()
    keys_file = ROOT / ".secrets" / "dev_api_keys.json"
    if not keys_file.exists():
        sys.exit("no dev API keys: run `make users` first")
    keys = {k: v["api_key"] for k, v in json.loads(keys_file.read_text()).items()}
    cases = [json.loads(line) for line in CASES.read_text().splitlines() if line.strip()]
    if args.ids:
        cases = [c for c in cases if c["id"] in set(args.ids)]
    if args.limit:
        cases = cases[: args.limit]

    with psycopg.connect(s.dsn("ingest")) as conn:
        golds = {c["id"]: resolve_gold(conn, c) for c in cases}
        markers = {c["id"]: leak_markers(conn, c.get("forbidden_doc_id"), c["tenant_id"], c["role"])
                   for c in cases}
    unresolved = [cid for cid, g in golds.items() if any(c["id"] == cid and c["answerable"] for c in cases)
                  and not g.resolved]
    if unresolved:
        print(f"warning: gold not found in the corpus for {len(unresolved)} case(s): {unresolved[:5]} "
              f"(re-run `make ingest`?); their retrieval metrics are skipped")

    out = FLOW / args.variant
    todo = [(c, rep) for c in cases for rep in range(args.reps)
            if (c["id"], rep) not in done_keys(out / "results.jsonl")]
    system = SYSTEM_PROMPT if args.generator == "claude" else "extractive-v1: deterministic sentence selection"
    route = (f" router=rules ({s.route_simple_model} / {s.route_complex_model})" if args.router == "rules"
             else f" {args.model}") if args.generator == "claude" else ""
    print(f"{args.variant}: {len(todo)} case-reps to run ({args.generator}{route}, "
          f"cache={'on' if args.cache else 'off'}, judge="
          f"{'none' if judge is None else args.judge_model}, concurrency {args.concurrency})")
    t_start = time.monotonic()
    with TestClient(app) as client:
        runner = Runner(args, client, keys, load_matrix(s.permissions_file), judge, system)
        with ThreadPoolExecutor(args.concurrency) as pool:
            futures = {pool.submit(runner.run, c, rep, golds[c["id"]], markers[c["id"]]): (c, rep) for c, rep in todo}
            pending, timed_out = set(futures), set()
            while pending - timed_out:
                finished, pending = wait(pending, timeout=5, return_when=FIRST_COMPLETED)
                for f in finished:
                    if f.exception() is not None:
                        c, rep = futures[f]
                        runner.error(c, rep, "harness", repr(f.exception()))
                now = time.monotonic()
                for f in pending - timed_out:
                    c, rep = futures[f]
                    t = runner.started.get((c["id"], rep))
                    if t is not None and now - t > args.timeout_s:
                        timed_out.add(f)  # cannot abort the call; stop waiting and record it
                        runner.error(c, rep, "timeout", f"exceeded {args.timeout_s:.0f}s")
                        f.cancel()
            pool.shutdown(wait=not timed_out, cancel_futures=True)
    print(f"wall clock {time.monotonic() - t_start:.1f}s")
    summarize(args.variant)
    return 0


if __name__ == "__main__":
    sys.exit(main())
