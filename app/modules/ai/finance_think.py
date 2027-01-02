"""
Ask Finance: thinking over several reports at once.

together()  rules in code that compare the answers with each other (money in bank against bills to pay).
advise()    the AI's own conclusion and next steps. OFF unless AI_EXPLAIN=on, because it is the only part
            that sends figures to Sarvam. Vendor, customer, project and bank names go out as "Party 1",
            "Project 2"; document numbers, GSTIN and bank references are never sent. What comes back is
            shown only when every figure in it is one of ours.
"""
import json
import logging
import os
import re

from app.extensions import db
from app.models.bankCash import BankCash
from app.models.project import Project
from app.models.vendor import Vendor
from app.modules.ai.finance_reports import rupees
from app.modules.ai.sarvam import AiError, ask_json

log = logging.getLogger(__name__)
ROWS_SENT = 12
# row fields that may be sent; anything else (numbers of documents, GSTIN, UTR, particulars…) stays here
FIELDS = {"name", "party", "project", "amount", "gst", "ledger", "difference", "result", "days", "total", "count", "before", "now",
          "change", "income", "expense", "side", "group", "reason", "status", "input", "output", "debit", "credit", "inflow", "outflow",
          "received", "paid", "dates", "expected", "adjusted", "waiting", "remaining", "check"}

PROMPT = """You are the finance adviser of an Indian construction company. You get a question and figures from its ERP.
Answer the question from these figures only. Explain what they mean, how they are connected, and what to do next.
Use simple words and short sentences, in the language of the question. Amounts are in INR.
Copy amounts exactly as given; never calculate, round or invent a figure. Say so when the figures are not enough.
Do not give tax or investment advice beyond what the figures show.
Return only JSON: {"answer": "2 or 3 sentences", "reasons": ["..."], "actions": ["..."]} with at most 4 reasons and 4 actions."""


# ── rules ────────────────────────────────────────────────────────

def _total(part):
    return part["summary"]["amount"] if part.get("summary") else None


def together(parts):
    """[text] that no single report can say. parts: [(report, filters asked for?, answer)]"""
    got = {report: _total(answer) for report, narrowed, answer in parts if not narrowed and _total(answer) is not None}
    projects = {json.dumps([f for f in a["filters"] if f[0] == "Project"]) for _, _, a in parts if "filters" in a}
    if len(projects) > 1:
        return []  # not about the same projects
    bank = got.get("bank_balances")
    pay = got.get("unpaid_purchases", got.get("payables"))
    receive = got.get("unpaid_sales", got.get("receivables"))
    out = []
    if bank is not None and pay:
        out.append(f"Bank and cash {rupees(bank)} against {rupees(pay)} to pay: " +
                   (f"enough, {rupees(bank - pay)} is left." if bank >= pay else f"short by {rupees(pay - bank)}."))
        if bank < pay and receive:
            gap = pay - bank
            out.append(f"Customers still have to pay {rupees(receive)}. " + (
                "Collecting it would cover the shortage." if receive >= gap else f"Even after collecting all of it, {rupees(gap - receive)} is missing."))
    elif pay and receive:
        out.append(f"{rupees(receive)} is to come in and {rupees(pay)} is to go out: " +
                   (f"{rupees(receive - pay)} more comes in." if receive >= pay else f"{rupees(pay - receive)} more goes out."))
    return out


# ── the AI's conclusion ──────────────────────────────────────────

def enabled():
    return (os.getenv("AI_EXPLAIN") or "").strip().lower() in ("1", "on", "true", "yes")


def advise(question, answer, user_id, seconds):
    """{answer, reasons, actions} or None. Never fails the question itself."""
    if not enabled() or seconds < 6:
        return None
    facts, real_names = _hide(_facts(answer))
    try:
        said = ask_json(PROMPT, f"Question: {question}\n\nFigures:\n{json.dumps(facts, ensure_ascii=False)}", user_id,
                        "finance_explain", max_tokens=900, timeout=int(min(seconds, 20)))
    except AiError as exc:
        log.info("No AI conclusion: %s", exc)
        return None
    if not said:
        return None
    known = _numbers(json.dumps(facts, ensure_ascii=False)) | _numbers(question)

    def checked(text):
        if not isinstance(text, str) or not text.strip() or not _only_known(text, known):
            return None
        for alias, name in real_names:
            text = re.sub(rf"\b{alias}\b", lambda _: name, text)  # noqa: B023 - used at once
        return text.strip()[:600]

    def many(key):
        items = said.get(key)
        return [t for t in map(checked, items[:4] if isinstance(items, list) else []) if t]

    # a sentence with a wrong figure is left out, the others stay
    sentences = re.split(r"(?<=[.!?।])\s+(?=\D)", said["answer"]) if isinstance(said.get("answer"), str) else []
    out = {"answer": " ".join(t for t in map(checked, sentences) if t), "reasons": many("reasons"), "actions": many("actions")}
    return out if any(out.values()) else None


def _facts(answer):
    parts = []
    for p in answer.get("parts") or [answer]:
        if p.get("message"):
            continue
        fields = [c for c in p["columns"] if c[0] in FIELDS]
        parts.append({
            "report": p["title"], "asked_for": [f"{k}: {v}" for k, v in p["filters"]], "total": p.get("summary"),
            "figures": {label: round(v, 2) for label, v in p.get("cards", [])}, "findings": p.get("findings", []),
            "rows": [{label or "type": r.get(key) for key, label, _ in fields if r.get(key) is not None} for r in p["rows"][:ROWS_SENT]],
        })
    return {"reports": parts, "together": answer.get("findings", []) if answer.get("parts") else []}


def _hide(facts):
    """(facts with names replaced, [(alias, name)])"""
    text = json.dumps(facts, ensure_ascii=False)
    kinds = (("Party", [n for n, in db.session.query(Vendor.ledger_name)]),
             ("Project", [n for row in db.session.query(Project.project_name, Project.project_code) for n in row]),
             ("Account", [n for row in db.session.query(BankCash.bank_name, BankCash.bank_holder_name) for n in row]))
    names = []
    for kind, values in kinds:
        present = {v.strip() for v in values if v and len(v.strip()) > 2 and json.dumps(v.strip(), ensure_ascii=False)[1:-1] in text}
        names += [(kind, n) for n in present]
    names.sort(key=lambda x: (-len(x[1]), x[1]))  # the longest first: "ABC Traders Pvt" before "ABC"
    alias, count = {}, {}
    for kind, n in names:
        if n not in alias:
            count[kind] = count.get(kind, 0) + 1
            alias[n] = f"{kind} {count[kind]}"
    if not alias:
        return facts, []
    finder = re.compile("|".join(rf"(?<!\w){re.escape(n)}(?!\w)" for n in alias))

    def walk(value):
        if isinstance(value, str):
            return finder.sub(lambda m: alias[m.group()], value)
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        return value

    return walk(facts), [(a, n) for n, a in alias.items()]


_NUMBER = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(crores?|cr\b|lakhs?|lacs?|करोड़|लाख|কোটি|লাখ|লক্ষ)?", re.I)
_TIMES = {"c": 1e7, "क": 1e7, "ক": 1e7, "l": 1e5, "ल": 1e5, "ল": 1e5}
_ALIAS = re.compile(r"\b(Party|Project|Account) \d+\b")
_DAYS = {15, 30, 45, 60, 90}


def _numbers(text):
    return {round(float(n.replace(",", "")), 2) for n, _ in _NUMBER.findall(text)}


def _only_known(text, known):
    """True when every figure of the text is one of the given ones (also as "12.5 lakh")."""
    for number, unit in _NUMBER.findall(_ALIAS.sub("", text)):
        value = float(number.replace(",", ""))
        times = _TIMES[unit[0].lower()] if unit else 1
        if not unit and (value <= 10 or value in _DAYS):
            continue  # "3 steps", "within 30 days"
        step = times * 10 ** -len(number.partition(".")[2]) if unit or "." in number else 1
        if not any(abs(k - value * times) <= step / 2 + 0.01 for k in known):
            return False
    return True
