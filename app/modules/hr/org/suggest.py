"""A ready-made draft tree for a project that has none, guessed from the designation names.

Only a starting point: it is shown on the page as an unsaved draft and has no effect on who sees
whose tasks until someone with the edit right checks and saves it (service.save_draft).
"""
import re

# first match wins, top to bottom. (rank, words) — rank 0 = top of the project
_RANKS = [
    (0, r"director|chairman|president|proprietor|owner|partner|founder|ceo|cmd|md"),
    (5, r"trainee|intern|apprentice|helper|driver|peon|guard|security|guest|office boy|labou?r|attendant|cook"),
    (4, r"foreman|supervisor|surveyor|store ?keeper|clerk|operator|technician|mechanic|electrician|data entry|typist|cashier"),
    (1, r"general manager|vice president|head|chief|gm|agm|dgm|vp|avp|hod"),
    (2, r"manager|in[ -]?charge|principal|superintendent|controller|pm|apm"),
    (3, r"engineer|officer|executive|accountant|architect|coordinator|co-ordinator|lead|planner|analyst|developer|designer|auditor"),
]
_OTHER = 3
_JUNIOR = re.compile(r"\b(assistant|asst|deputy|junior|jr|sub)\b")
_AREAS = {
    "accounts": r"account|bill|financ|audit|tax|cash",
    "hr": r"\bhr\b|human resource|admin|payroll|recruit",
    "store": r"store|purchase|procure|material|inventory|logistic",
    "site": r"site|civil|project|engineer|survey|safety|quality|\bqc\b|\bqa\b|foreman|construction|mechanical|electrical|planning",
    "it": r"\bit\b|software|system|data|developer",
}


def rank(name):
    n = " ".join((name or "").lower().split())
    base = next((r for r, words in _RANKS if re.search(rf"\b(?:{words})\b", n)), _OTHER)
    return min(5, base + 1) if _JUNIOR.search(n) and base < 4 else base


def _areas(name):
    n = (name or "").lower()
    return {a for a, words in _AREAS.items() if re.search(words, n)}


def suggest(roles):
    """roles: [{designationId, designation, teamId, …}] → the same dicts with id (negative) and parentId.
    A role goes under someone of a higher rank: from the same line of work if there is one,
    otherwise under the nearest manager; same section (HO / Site) first."""
    items = sorted(({**r, "_rank": rank(r["designation"]), "_areas": _areas(r["designation"])} for r in roles),
                   key=lambda r: (r["_rank"], (r["designation"] or "").lower(), r["teamId"] or 0))
    for i, r in enumerate(items):
        r["id"] = -(i + 1)
    out = []
    for r in items:
        above = [b for b in items if b["_rank"] < r["_rank"]]
        related = [b for b in above if b["_areas"] & r["_areas"]]
        pool = related or [b for b in above if b["_rank"] <= 2] or above
        boss = max(pool, key=lambda b: (b["_rank"], b["teamId"] == r["teamId"], b["id"])) if pool else None
        out.append({**{k: v for k, v in r.items() if not k.startswith("_")},
                    "parentId": boss["id"] if boss else None})
    return out
