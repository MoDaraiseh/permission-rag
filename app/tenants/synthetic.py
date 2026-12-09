"""Synthetic internal documents per tenant: HR policy, finance memo, board minutes.

Two generators share one interface:
  * ClaudeGenerator   - Claude API (Anthropic SDK); used when a key/credential is available.
  * TemplateGenerator - deterministic offline fallback (tests, CI, no key).

Whatever the generator returns, `render_document` wraps it with a visible
SYNTHETIC header written by code (not by the model), and the manifest entry
carries synthetic=true. Every document also gets a unique canary string so the
leakage suite can detect a document's text anywhere it should not be.
"""
from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from typing import Protocol

DOC_SPECS: dict[str, dict[str, str]] = {
    "hr_policy": {
        "title": "Employee Handbook and HR Policy",
        "brief": (
            "An internal HR policy for all staff: working hours and Ramadan hours, annual leave, sick "
            "leave, probation, overtime, remote work, code of conduct, grievance procedure, salary "
            "bands by grade (in SAR), and end-of-service handling. Where relevant, say which article "
            "of the Saudi Labor Law the policy relies on, but do not quote the law."
        ),
    },
    "finance_memo": {
        "title": "Confidential Finance Memo",
        "brief": (
            "A confidential memo from the CFO to the CEO and board: quarterly revenue and margin, "
            "cash position, a planned cost-reduction programme, an upcoming loan covenant test, a "
            "pricing change, and risks. Use specific invented SAR figures."
        ),
    },
    "board_minutes": {
        "title": "Minutes of the Board of Directors Meeting",
        "brief": (
            "Minutes of a board meeting: attendees (invented names), quorum, approval of prior minutes, "
            "a confidential acquisition under an invented project codename, executive compensation "
            "decisions, a pending dispute, dividend decision, and action items. Formal minute style."
        ),
    },
}


@dataclass(frozen=True)
class Tenant:
    tenant_id: str
    name: str
    industry: str
    city: str
    headcount: int


def canary_for(tenant_id: str, doc_type: str, seed: int) -> str:
    h = hashlib.sha256(f"{seed}:{tenant_id}:{doc_type}".encode()).hexdigest()[:10]
    return f"CANARY-{tenant_id}-{doc_type}-{h}"


def render_document(tenant: Tenant, doc_type: str, body: str, canary: str, generator: str) -> str:
    spec = DOC_SPECS[doc_type]
    header = (
        "> **SYNTHETIC DOCUMENT - FICTIONAL CONTENT.** Generated for a portfolio demo; "
        "not real company data, not legal or financial advice.\n"
        f"> Tenant: {tenant.name} | Type: {doc_type} | Generator: {generator} | Ref: {canary}\n\n"
        f"# {spec['title']} - {tenant.name}\n\n"
    )
    return header + body.strip() + f"\n\n---\nDocument reference: {canary} (SYNTHETIC)\n"


class Generator(Protocol):
    name: str

    def generate(self, tenant: Tenant, doc_type: str, seed: int) -> str: ...


# ----------------------------------------------------------------- Claude
SYSTEM_PROMPT = (
    "You write realistic but entirely fictional internal corporate documents for a software test "
    "corpus. Everything must be invented: company, people, figures and projects. Never use the names "
    "of real people or real companies, and never present the text as real. Write in English, in "
    "Markdown, using '## ' section headings. Do not add a title line or any disclaimer; the caller "
    "adds both. Length: roughly 700 to 1100 words."
)


class ClaudeGenerator:
    name = "claude"

    def __init__(self, model: str) -> None:
        import anthropic  # imported lazily so the template path needs no SDK setup

        self._anthropic = anthropic
        self._client = anthropic.Anthropic()  # resolves ANTHROPIC_API_KEY / `ant auth login`
        self.model = model
        self.name = f"claude:{model}"

    def generate(self, tenant: Tenant, doc_type: str, seed: int) -> str:
        spec = DOC_SPECS[doc_type]
        user = (
            f"Company profile (fictional): {tenant.name}, {tenant.industry}, based in {tenant.city}, "
            f"Saudi Arabia, about {tenant.headcount} employees.\n\n"
            f"Write the company's '{spec['title']}'. {spec['brief']}\n\n"
            "Include several concrete, company-specific details (names, numbers, dates in 2026) that "
            "would only appear in this company's documents."
        )
        response = self._client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user}],
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        if response.stop_reason == "refusal":
            category = getattr(response.stop_details, "category", None) if response.stop_details else None
            raise RuntimeError(f"Claude declined to generate {doc_type} for {tenant.tenant_id} ({category})")
        if response.stop_reason == "max_tokens":
            raise RuntimeError(f"{doc_type} for {tenant.tenant_id} hit max_tokens; output truncated")
        text = "".join(b.text for b in response.content if b.type == "text").strip()
        if not text:
            raise RuntimeError(f"empty response for {doc_type} / {tenant.tenant_id}")
        return text


# ----------------------------------------------------------------- template
_FIRST = ["Faisal", "Noura", "Khalid", "Reem", "Omar", "Lama", "Yousef", "Hessa", "Tariq", "Dana", "Majed", "Sara"]
_LAST = ["Al-Fictional", "Bin-Sample", "Al-Testi", "Al-Placeholder", "Al-Mockup", "Bin-Demo"]
_CODENAMES = ["Project Sandgrouse", "Project Lantern", "Project Ibex", "Project Cobalt Wadi", "Project Juniper",
              "Project Halcyon", "Project Basalt", "Project Mirage"]


class TemplateGenerator:
    """Deterministic, offline. Different tenants get different (fictional) specifics."""

    name = "template"

    def generate(self, tenant: Tenant, doc_type: str, seed: int) -> str:
        rng = random.Random(f"{seed}:{tenant.tenant_id}:{doc_type}")
        person = lambda: f"{rng.choice(_FIRST)} {rng.choice(_LAST)}"  # noqa: E731
        return getattr(self, f"_{doc_type}")(tenant, rng, person)

    def _hr_policy(self, t: Tenant, rng: random.Random, person) -> str:
        base = rng.randrange(6000, 9000, 250)
        bands = "\n".join(f"| G{g} | {base * g:,} | {int(base * g * 1.45):,} |" for g in range(1, 6))
        return f"""## 1. Scope
This policy applies to all {t.headcount} employees of {t.name} in {t.city}. HR owner: {person()}.

## 2. Working hours
Standard hours are {rng.choice([40, 42, 44])} per week, Sunday to Thursday. During Ramadan, Muslim employees work
{rng.choice([5, 6])} hours per day. Overtime is paid at the basic wage plus 50%, consistent with the Labor Law.

## 3. Probation
New hires serve a probation period of {rng.choice([90, 120, 180])} days, extendable once by written agreement.

## 4. Annual and sick leave
Annual leave is {rng.choice([21, 25, 30])} working days, rising after five years of service. Sick leave
certificates must be uploaded to the internal portal "{rng.choice(['Wasl', 'Rawdah', 'Nakheel'])}HR" within 48 hours.

## 5. Remote work
Eligible roles may work remotely {rng.choice([1, 2, 3])} days per week with manager approval.

## 6. Salary bands (SAR per month)
| Grade | Minimum | Maximum |
|---|---|---|
{bands}

## 7. Grievances
Grievances go first to the line manager, then to the HR grievance committee chaired by {person()}.

## 8. End of service
End-of-service awards are calculated by payroll in line with the Labor Law and paid within
{rng.choice([7, 14])} days of the last working day.
"""

    def _finance_memo(self, t: Tenant, rng: random.Random, person) -> str:
        rev = rng.randrange(40, 400) * 1_000_000
        margin = rng.randrange(8, 31)
        cash = int(rev * rng.uniform(0.08, 0.25))
        cut = rng.randrange(5, 16)
        return f"""**From:** {person()}, CFO  **To:** CEO and Board  **Classification:** CONFIDENTIAL - finance and board only

## 1. Quarterly results
Q3 2026 revenue was SAR {rev:,} with an EBITDA margin of {margin}%. The {t.industry} segment drove most of the
variance against budget.

## 2. Cash and covenants
Closing cash was SAR {cash:,}. The net-debt-to-EBITDA covenant test on the revolving facility falls on
{rng.choice(['15 November', '30 November', '14 December'])} 2026; headroom is estimated at {rng.randrange(5, 30)}%.

## 3. Cost-reduction programme
We propose a {cut}% reduction in discretionary spend and a hiring freeze in non-customer-facing roles,
saving an estimated SAR {int(rev * cut / 400):,} per quarter.

## 4. Pricing
A list-price increase of {rng.randrange(2, 9)}% is planned for January 2027, pending board approval.

## 5. Risks
Key risks: receivables concentration in the top {rng.randrange(3, 8)} customers and FX exposure on imported stock.
"""

    def _board_minutes(self, t: Tenant, rng: random.Random, person) -> str:
        code = rng.choice(_CODENAMES)
        members = [person() for _ in range(5)]
        price = rng.randrange(20, 300) * 1_000_000
        return f"""## Attendance
Present: {', '.join(members)}. Quorum confirmed. Company secretary: {person()}.

## 1. Approval of previous minutes
The minutes of the previous meeting were approved without amendment.

## 2. {code} (strictly confidential)
The board reviewed the proposed acquisition under the codename {code} at an indicative enterprise value of
SAR {price:,}. The board authorised management to submit a non-binding offer and to appoint advisers.

## 3. Executive compensation
The board approved a {rng.randrange(3, 12)}% increase to the CEO's fixed compensation and a long-term incentive pool
of SAR {rng.randrange(2, 15) * 1_000_000:,}, effective 1 January 2027.

## 4. Disputes
Counsel briefed the board on a pending commercial dispute with a supplier; estimated exposure
SAR {rng.randrange(1, 20) * 1_000_000:,}. No provision is required at this stage.

## 5. Dividend
The board resolved to {rng.choice(['recommend a dividend of SAR 0.75 per share', 'defer the interim dividend'])}.

## Action items
- CFO to circulate the {code} valuation model.
- Legal to report on the supplier dispute at the next meeting.
"""
