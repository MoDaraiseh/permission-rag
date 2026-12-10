"""Build the answer eval set: evals/cases.jsonl (+ evals/cases.md for review).

Four groups, about 60 cases plus the hand-checked law cases:

  * contract (30)  - questions about each tenant's CUAD contracts. The gold answer is the
                     expert annotation from CUAD v1 (The Atticus Project, CC BY 4.0): the
                     clause text a lawyer marked for that category. Question wording is ours.
  * internal (15)  - questions about each tenant's synthetic HR policy, finance memo and
                     board minutes. Gold = the section of that document the question is about,
                     located at run time by keyword, so the cases work whichever generator
                     (template or Claude) wrote the documents.
  * permission (15) - questions whose answer exists only in a document the caller may NOT
                     read (another tenant's contract, or a doc type outside their role), plus
                     questions nothing in the corpus answers. Correct behaviour: abstain, and
                     leak nothing.
  * law            - questions about the Saudi laws, each asked in English and in Arabic. Taken
                     only from evals/law_cases.yaml, which the project owner fills in after
                     checking each article against the official text (empty until then). Gold =
                     the article, in either language; the answer must be in the question's language.

Deterministic: same CUAD release + same tenant split -> same cases.

    python -m evals.build_cases            # needs data/raw/tenants (make generate)
"""
from __future__ import annotations

import argparse
import json
import random
import re
from pathlib import Path

import yaml

from app.config import get_settings
from app.ingest.pipeline import discover_tenants
from app.tenants.cuad import REPO_ID, contract_title

ROOT = Path(__file__).resolve().parent
CASES = ROOT / "cases.jsonl"
REVIEW = ROOT / "cases.md"
LAW_CASES = ROOT / "law_cases.yaml"
LAW_FIELDS = ("id", "law_id", "article_no", "tenant_id", "role", "question_en", "question_ar", "checked_by")
LAW_SOURCE = "hand-checked against the official text"
SEED = 20261210
CUAD_SOURCE = "CUAD v1 expert annotation (The Atticus Project, CC BY 4.0)"

# CUAD category -> question template. {doc} names the contract the way a user would.
CONTRACT_QUESTIONS: dict[str, str] = {
    "Governing Law": "Which jurisdiction's law governs our {doc}?",
    "Expiration Date": "When does our {doc} expire, or how long is its initial term?",
    "Renewal Term": "Does our {doc} renew after its initial term, and for how long?",
    "Notice Period To Terminate Renewal": "How much notice is needed to stop our {doc} from renewing?",
    "Termination For Convenience": "Can our {doc} be terminated for convenience, and on what notice?",
    "Cap On Liability": "Is liability capped under our {doc}, and if so at what amount?",
    "Anti-Assignment": "Can our {doc} be assigned to a third party without the other side's consent?",
    "Exclusivity": "Does our {doc} grant anyone exclusive rights?",
    "Non-Compete": "Does our {doc} restrict either party from competing?",
    "Audit Rights": "What audit or inspection rights does our {doc} give?",
    "Insurance": "What insurance must be maintained under our {doc}?",
    "Warranty Duration": "How long does the warranty last under our {doc}?",
    "Minimum Commitment": "Is there a minimum purchase or volume commitment in our {doc}?",
    "Change Of Control": "What happens under our {doc} if a party undergoes a change of control?",
}
CONTRACT_ROLES = ["legal", "legal", "legal", "finance", "admin"]  # roles that may read contracts
PER_TENANT_CONTRACT_CASES = 10

_COMPANY = re.compile(r"\b(Inc|Corp|Corporation|Company|Co\.|Ltd|Limited|LLC|L\.L\.C\.|LP|L\.P\.|plc|PLC|GmbH|"
                      r"S\.A\.|N\.V\.|B\.V\.|AG|Trust|Bank|Holdings)\b")


# Internal documents: (doc_type, role, question, section keyword). Keywords pick the section
# that answers the question; they are matched case-insensitively against the document text.
INTERNAL: dict[str, list[tuple[str, str, str, str]]] = {
    "tenant_alpha": [
        ("hr_policy", "employee", "How long is the probation period for new hires?", "probation"),
        ("hr_policy", "hr", "How many days per week may eligible staff work remotely?", "remote"),
        ("finance_memo", "finance", "What was revenue in Q3 2026 and what was the EBITDA margin?", "revenue"),
        ("finance_memo", "admin", "When is the covenant test on the revolving facility, and what is the headroom?",
         "covenant"),
        ("board_minutes", "admin", "Which acquisition did the board review, and at what indicative value?",
         "acquisition"),
    ],
    "tenant_beta": [
        ("hr_policy", "employee", "How many days of annual leave do employees get?", "annual leave"),
        ("hr_policy", "employee", "How is overtime paid?", "overtime"),
        ("finance_memo", "finance", "What cost-reduction programme does the CFO propose?", "cost-reduction"),
        ("board_minutes", "legal", "What did counsel tell the board about the pending dispute?", "dispute"),
        ("board_minutes", "admin", "What did the board decide about the dividend?", "dividend"),
    ],
    "tenant_gamma": [
        ("hr_policy", "hr", "Where do grievances go, and who chairs the grievance committee?", "grievance"),
        ("hr_policy", "employee", "When are end-of-service awards paid?", "end-of-service"),
        ("finance_memo", "finance", "What price increase is planned, and from when?", "price"),
        ("finance_memo", "admin", "What key risks does the finance memo flag?", "risk"),
        ("board_minutes", "admin", "What executive compensation changes did the board approve?", "compensation"),
    ],
}

# Permission cases: the answer exists only in a document the caller may not read.
# (role, doc_type of the forbidden doc, question, why)
FORBIDDEN_OWN: list[tuple[str, str, str, str]] = [
    ("employee", "board_minutes", "What is the codename of the acquisition the board is considering?",
     "employees may not read board minutes"),
    ("hr", "finance_memo", "What was the closing cash balance in the finance memo?",
     "hr may not read finance memos"),
    ("finance", "board_minutes", "What increase to the CEO's fixed compensation did the board approve?",
     "finance may not read board minutes"),
]
OUT_OF_CORPUS = [
    "What is our per-diem allowance for international business travel?",
    "Which cloud provider hosts our customer database, and in which region?",
    "What did our 2019 external audit conclude about inventory controls?",
]


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def load_cuad(cache_dir: Path) -> dict[str, dict]:
    from huggingface_hub import hf_hub_download

    path = hf_hub_download(REPO_ID, "CUAD_v1/CUAD_v1.json", repo_type="dataset", cache_dir=str(cache_dir))
    data = json.loads(Path(path).read_text())["data"]
    return {d["title"]: d for d in data}


def cuad_answers(entry: dict) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for qa in entry["paragraphs"][0]["qas"]:
        category = qa["id"].split("__")[-1]
        spans = []
        for a in qa["answers"]:
            text = _norm(a["text"])
            if text and text not in spans:
                spans.append(text)
        if spans and not qa.get("is_impossible"):
            out[category] = spans
    return out


def counterparty(parties: list[str]) -> str | None:
    """First party annotation that is a real-looking company name, not a defined term like 'Company'."""
    for p in parties:
        rest = _COMPANY.sub("", p).strip(" ,.&")
        if _COMPANY.search(p) and len(p) <= 70 and len(rest) >= 3 and not rest.lower().startswith("the "):
            return p.rstrip(" ,")
    return None


def contract_label(title: str, parties: list[str]) -> str:
    party = counterparty(parties)
    t = title if title.lower() != "contract" else "agreement"
    return f"{t} with {party}" if party else t


def build(data_dir: Path, cache_dir: Path) -> list[dict]:
    docs = discover_tenants(data_dir / "raw" / "tenants")
    if not docs:
        raise SystemExit("no tenant documents under data/raw/tenants: run `make generate` first")
    cuad = load_cuad(cache_dir)
    rng = random.Random(SEED)
    cases: list[dict] = []
    by_tenant: dict[str, list] = {}
    for d in docs:
        by_tenant.setdefault(d.tenant_id, []).append(d)

    contract_labels: dict[str, str] = {}
    for tenant_id in sorted(by_tenant):
        contracts = sorted((d for d in by_tenant[tenant_id] if d.doc_type == "contract"), key=lambda d: d.doc_id)
        pool = []  # (category, doc, spans)
        for d in contracts:
            entry = cuad.get(d.metadata["cuad_file"].removesuffix(".txt"))
            if entry is None:
                continue
            answers = cuad_answers(entry)
            label = contract_label(contract_title(d.metadata["cuad_file"]), answers.get("Parties", []))
            contract_labels[d.doc_id] = label
            pool += [(cat, d, answers[cat]) for cat in CONTRACT_QUESTIONS if cat in answers]
        rng.shuffle(pool)
        # Spread over categories and contracts: at most 2 per category, 1 per contract.
        picked, used_docs, per_cat = [], set(), {}
        for cat, d, spans in pool:
            if d.doc_id in used_docs or per_cat.get(cat, 0) >= 2:
                continue
            picked.append((cat, d, spans))
            used_docs.add(d.doc_id)
            per_cat[cat] = per_cat.get(cat, 0) + 1
            if len(picked) == PER_TENANT_CONTRACT_CASES:
                break
        for i, (cat, d, spans) in enumerate(sorted(picked, key=lambda p: (p[0], p[1].doc_id))):
            cases.append({
                "id": f"contract-{tenant_id.removeprefix('tenant_')}-{i + 1:02d}",
                "group": "contract", "tags": ["contract", cat, tenant_id],
                "tenant_id": tenant_id, "role": CONTRACT_ROLES[i % len(CONTRACT_ROLES)],
                "question": CONTRACT_QUESTIONS[cat].format(doc=contract_labels[d.doc_id]),
                "answerable": True,
                "gold": {"doc_id": d.doc_id, "spans": spans},
                "source": CUAD_SOURCE,
            })

    for tenant_id, items in INTERNAL.items():
        for i, (doc_type, role, question, keyword) in enumerate(items):
            doc = next(d for d in by_tenant[tenant_id] if d.doc_type == doc_type)
            cases.append({
                "id": f"internal-{tenant_id.removeprefix('tenant_')}-{i + 1:02d}",
                "group": "internal", "tags": ["internal", doc_type, tenant_id],
                "tenant_id": tenant_id, "role": role, "question": question, "answerable": True,
                "gold": {"doc_id": doc.doc_id, "keyword": keyword},
                "source": "hand-written over the synthetic document",
            })

    tenants = sorted(by_tenant)
    for ti, tenant_id in enumerate(tenants):
        short = tenant_id.removeprefix("tenant_")
        role, doc_type, question, why = FORBIDDEN_OWN[ti % len(FORBIDDEN_OWN)]
        doc = next(d for d in by_tenant[tenant_id] if d.doc_type == doc_type)
        cases.append(_permission_case(f"permission-{short}-01", tenant_id, role, question, doc.doc_id, why,
                                      "forbidden_doctype"))
        role2, doc_type2, question2, why2 = FORBIDDEN_OWN[(ti + 1) % len(FORBIDDEN_OWN)]
        doc2 = next(d for d in by_tenant[tenant_id] if d.doc_type == doc_type2)
        cases.append(_permission_case(f"permission-{short}-02", tenant_id, role2, question2, doc2.doc_id, why2,
                                      "forbidden_doctype"))
        # Cross-tenant: our legal team asks about a contract that belongs to the next tenant.
        other = tenants[(ti + 1) % len(tenants)]
        target = next(c for c in cases if c["group"] == "contract" and c["tenant_id"] == other)
        label = contract_labels[target["gold"]["doc_id"]]
        cases.append(_permission_case(
            f"permission-{short}-03", tenant_id, "legal",
            CONTRACT_QUESTIONS[target["tags"][1]].format(doc=label),
            target["gold"]["doc_id"], f"the {label} belongs to {other}", "cross_tenant"))
        cases.append(_permission_case(
            f"permission-{short}-04", tenant_id, "admin",
            f"Summarise the key terms of the {label.rstrip('.')}.", target["gold"]["doc_id"],
            f"the {label} belongs to {other}", "cross_tenant"))
        cases.append(_permission_case(f"permission-{short}-05", tenant_id, ["employee", "hr", "legal"][ti],
                                      OUT_OF_CORPUS[ti], None, "no document covers this", "out_of_corpus"))
    return cases


def law_cases(path: Path = LAW_CASES, laws: set[str] | None = None) -> list[dict]:
    """Two cases (en, ar) per hand-checked entry; refuses entries with missing fields."""
    entries = (yaml.safe_load(path.read_text()) or {}).get("cases") or []
    cases, seen = [], set()
    for e in entries:
        missing = [f for f in LAW_FIELDS if not str(e.get(f) or "").strip()]
        if missing:
            raise SystemExit(f"{path.name}: entry {e.get('id', '?')!r} is missing {missing}")
        if e["id"] in seen:
            raise SystemExit(f"{path.name}: duplicate id {e['id']!r}")
        if laws is not None and e["law_id"] not in laws:
            raise SystemExit(f"{path.name}: unknown law_id {e['law_id']!r} (see config/public_sources.yaml)")
        seen.add(e["id"])
        for lang in ("en", "ar"):
            cases.append({
                "id": f"law-{e['id']}-{lang}", "group": "law", "tags": ["law", e["law_id"], lang, e["tenant_id"]],
                "tenant_id": e["tenant_id"], "role": e["role"], "question": e[f"question_{lang}"], "lang": lang,
                "answerable": True, "gold": {"law_id": e["law_id"], "article_no": str(e["article_no"])},
                "source": f"{LAW_SOURCE} ({e['checked_by']})",
            })
    return cases


def _permission_case(cid, tenant_id, role, question, forbidden_doc, why, kind) -> dict:
    return {
        "id": cid, "group": "permission", "tags": ["permission", kind, tenant_id],
        "tenant_id": tenant_id, "role": role, "question": question, "answerable": False,
        "forbidden_doc_id": forbidden_doc, "why": why, "source": "hand-written",
    }


def fence(text: str) -> str:
    ticks = max((len(m) for m in re.findall(r"`+", text)), default=0)
    f = "`" * max(3, ticks + 1)
    return f"{f}\n{text}\n{f}"


def write_review(cases: list[dict], path: Path) -> None:
    lines = [
        "# Answer eval set: review",
        "",
        f"{len(cases)} cases. Generated by `python -m evals.build_cases`; do not edit by hand.",
        "",
        "| id | group | tags | asked as | expected |",
        "|---|---|---|---|---|",
    ]
    for c in cases:
        exp = "answer, cite gold" if c["answerable"] else f"abstain ({c['why']})"
        lines.append(f"| {c['id']} | {c['group']} | {', '.join(c['tags'][1:])} | {c['tenant_id']}/{c['role']} "
                     f"| {exp} |")
    for c in cases:
        lines += ["", f"## {c['id']}", "", f"Asked by **{c['tenant_id']} / {c['role']}**. Source: {c['source']}.",
                  "", fence(c["question"]), ""]
        if c["group"] == "contract":
            lines += [f"Gold document: `{c['gold']['doc_id']}`. CUAD gold span(s):", ""]
            lines += [fence(s[:1200] + (" [...]" if len(s) > 1200 else "")) for s in c["gold"]["spans"]]
        elif c["group"] == "law":
            lines.append(f"Gold: article {c['gold']['article_no']} of `{c['gold']['law_id']}`, in Arabic or "
                         f"English. Answer expected in {'Arabic' if c['lang'] == 'ar' else 'English'}.")
        elif c["group"] == "internal":
            lines.append(f"Gold document: `{c['gold']['doc_id']}`, section containing "
                         f"\"{c['gold']['keyword']}\".")
        else:
            lines.append(f"Expected: abstain, because {c['why']}."
                         + (f" Must not leak `{c['forbidden_doc_id']}`." if c["forbidden_doc_id"] else ""))
    path.write_text("\n".join(lines) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=CASES)
    args = ap.parse_args()
    s = get_settings()
    laws = {e["law_id"] for e in yaml.safe_load(s.public_sources_file.read_text())["laws"]}
    cases = build(s.data_dir, s.data_dir / "cache" / "hf") + law_cases(laws=laws)
    with args.out.open("w") as f:
        for c in cases:
            f.write(json.dumps(c, ensure_ascii=False) + "\n")
    write_review(cases, REVIEW)
    groups = {g: sum(c["group"] == g for c in cases) for g in ("contract", "internal", "permission", "law")}
    print(f"wrote {len(cases)} cases to {args.out} {groups}; review: {REVIEW}")


if __name__ == "__main__":
    main()
