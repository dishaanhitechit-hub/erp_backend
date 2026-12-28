"""Read worker names from a Daily Labour Report sheet (PDF or photo) and match
them to the supplier's workers, so the Bulk Entry popup can tick them.

read_sheet_names(data, filename) -> {"names": [...], "text": str, "method": "ai" | "basic", "warning": str | None}
match_names(names, workers, text) -> {"matched": [...], "unmatched": [...], "unmatchedRows": [...]}
    (all in the sheet's own row order; "serial" is the row number in the sheet)

Claude reads the names when AI is set up (works for scanned sheets and photos
too). Without AI, the PDF text is read line by line: whatever sits between the
Labour ID and the first time on a row is the name (designation dropped).
"""

import base64
import difflib
import json
import logging
import os
import re

from app.modules.hr.recruitment.cv_reader import (
    IMAGE_TYPES,
    MAX_CV_BYTES,
    extract_text,
    file_ext,
)

logger = logging.getLogger(__name__)

ALLOWED_EXT = {"pdf", "jpg", "jpeg", "png", "webp"}
FUZZY_CUTOFF = 0.88

COMMON_DESIGNATIONS = {
    "FITTER", "CARPENTER", "HELPER", "COOK", "MASON", "WELDER", "ELECTRICIAN",
    "PLUMBER", "PAINTER", "RIGGER", "SUPERVISOR", "FOREMAN", "OPERATOR", "DRIVER",
    "LABOUR", "LABOR", "KHALASI", "BARBENDER", "BAR", "BENDER", "GAS", "CUTTER",
    "GRINDER", "SKILLED", "UNSKILLED", "SEMI",
}

SHEET_SCHEMA = {
    "type": "object",
    "properties": {"names": {"type": "array", "items": {"type": "string"}}},
    "required": ["names"],
    "additionalProperties": False,
}

SHEET_SYSTEM = (
    "You read a daily labour report sheet from a construction site. "
    "Return the worker names from the 'Worker Name' column, one per row, in order, "
    "spelled exactly as written. Do not include the supplier name, labour IDs, "
    "designations, times or remarks."
)


class SheetError(ValueError):
    """The file itself can't be used (type, size, unreadable)."""


def norm(name: str) -> str:
    return " ".join(re.sub(r"[^A-Z]", " ", (name or "").upper()).split())


# ─── Reading names ───────────────────────────────────────────────

def _check_file(data: bytes, filename: str) -> str:
    ext = file_ext(filename)
    if ext not in ALLOWED_EXT:
        raise SheetError("Upload the labour sheet as PDF or an image (JPG / PNG).")
    if not data:
        raise SheetError("The file is empty.")
    if len(data) > MAX_CV_BYTES:
        raise SheetError("The file is larger than 10 MB.")
    return ext


def _ai_available() -> bool:
    provider = (os.getenv("AI_PROVIDER") or "claude").strip().lower()
    return provider == "claude" and bool(os.getenv("ANTHROPIC_API_KEY"))


def _ai_read(data: bytes, ext: str) -> list:
    from app.modules.ai.client import get_client, call_with_breaker

    b64 = base64.standard_b64encode(data).decode()
    if ext == "pdf":
        part = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": b64}}
    else:
        part = {"type": "image", "source": {"type": "base64", "media_type": IMAGE_TYPES[ext], "data": b64}}

    client = get_client().with_options(timeout=float(os.getenv("DLR_SHEET_TIMEOUT_SECONDS") or 30))
    msg = call_with_breaker(lambda: client.messages.create(
        model=os.getenv("DLR_SHEET_MODEL") or "claude-haiku-5-5",
        max_tokens=4000,
        system=SHEET_SYSTEM,
        messages=[{"role": "user", "content": [part, {"type": "text", "text": "List the worker names."}]}],
        # output_config isn't a named argument in the SDK version pinned here, so send it raw.
        extra_body={"output_config": {"format": {"type": "json_schema", "schema": SHEET_SCHEMA}}},
    ))
    if msg.stop_reason in ("refusal", "max_tokens"):
        raise RuntimeError(f"AI stopped early ({msg.stop_reason})")
    reply = next((b.text for b in msg.content if getattr(b, "type", "") == "text"), "")
    return [n.strip() for n in json.loads(reply).get("names", []) if n and n.strip()]


TIME_RE = re.compile(r"\b\d{1,2}[.:]\d{2}(?:[.:]\d{2})?\b")


def basic_read(text: str, designations=()) -> list:
    """Names from PDF text, whether a row comes out on one line or one cell
    per line: the name is the text after the Sl No / Labour ID, read up to
    the row's first time, with the designation dropped."""
    drop = COMMON_DESIGNATIONS | {norm(d) for d in designations if d}
    names, after_id = [], []
    for line in (text or "").splitlines():
        m = TIME_RE.search(line)
        before = line[: m.start()] if m else line
        tokens = before.split()
        if tokens and re.search(r"\d", tokens[0]):  # Sl No / Labour ID / hours cell
            after_id = []
            while tokens and re.search(r"\d", tokens[0]):
                tokens.pop(0)
        cell = norm(" ".join(tokens))
        if cell:
            after_id.append(cell)
        if m:
            if after_id:
                words = " ".join(after_id).split()  # a long name may wrap onto two lines
                while len(words) > 1 and words[-1] in drop:
                    words.pop()
                if words and " ".join(words) not in drop:
                    names.append(" ".join(words))
            after_id = []
    return names


def read_sheet_names(data: bytes, filename: str, designations=()) -> dict:
    ext = _check_file(data, filename)
    text = extract_text(data, ext) if ext == "pdf" else ""

    warning = None
    if _ai_available():
        try:
            return {"names": _ai_read(data, ext), "text": text, "method": "ai", "warning": None}
        except Exception as exc:
            logger.warning("AI labour sheet reader failed: %s", exc)
            warning = "AI could not read the sheet just now — names were read from the PDF text."

    if not text:
        raise SheetError("No text could be read from this file (scanned sheet / photo) and AI is not available.")
    return {"names": basic_read(text, designations), "text": text, "method": "basic", "warning": warning}


# ─── Matching ────────────────────────────────────────────────────

def match_names(names, workers, text: str = "") -> dict:
    """workers: [{"manId", "fullName", ...}]. Each worker is matched at most once.
    Results follow the sheet's row order, numbered by "serial"."""
    pool = {w["manId"]: norm(w.get("fullName")) for w in workers}
    by_id = {w["manId"]: w for w in workers}
    used = set()
    seen = set()
    hits = {}  # sheet row -> matched worker

    def entry(man_id, sheet_name, exact):
        used.add(man_id)
        return {"sheetName": sheet_name, "manId": man_id,
                "fullName": by_id[man_id].get("fullName"), "exact": exact}

    # Every named row keeps its place, a repeated name too.
    rows = [(n.strip(), norm(n)) for n in names if norm(n)]
    clean, repeats = [], []
    for i, (raw, key) in enumerate(rows):
        (repeats if key in seen else clean).append((i, raw, key))
        seen.add(key)

    # Exact matches first, so "SAFI SK" can't take "SAFIKUL SK"'s worker.
    rest = []
    for i, raw, key in clean:
        hit = next((mid for mid, wn in pool.items() if mid not in used and wn == key), None)
        if hit is None and len(key.split()) >= 3:  # designation the reader didn't know
            short = key.rsplit(" ", 1)[0]
            hit = next((mid for mid, wn in pool.items() if mid not in used and wn == short), None)
        if hit is not None:
            hits[i] = entry(hit, raw, True)
        else:
            rest.append((i, raw, key))

    # The same name twice: two different workers if the supplier has two.
    for i, raw, key in repeats:
        hit = next((mid for mid, wn in pool.items() if mid not in used and wn == key), None)
        if hit is not None:
            hits[i] = entry(hit, raw, True)

    missing = {}  # sheet row -> name nobody matched
    for i, raw, key in rest:
        best, score = None, 0.0
        for mid, wn in pool.items():
            if mid in used or not wn:
                continue
            s = max(difflib.SequenceMatcher(None, key, wn).ratio(),
                    difflib.SequenceMatcher(None, " ".join(sorted(key.split())),
                                            " ".join(sorted(wn.split()))).ratio())
            if s > score:
                best, score = mid, s
        if best is not None and score >= FUZZY_CUTOFF:
            hits[i] = entry(best, raw, False)
        else:
            missing[i] = raw

    # PDF text fallback: a worker whose full name is written in the sheet
    # but whose row the reader missed (odd column order) still gets ticked.
    # It goes right after the row written just above it in the text; a name found
    # inside a row we already have (a namesake) shares that row's number.
    extra = []  # (row above, position in text, is a row of its own, entry)
    if text:
        lines = [ln for ln in text.splitlines() if TIME_RE.search(ln)]  # worker rows only, not the header
        flat = f" {norm(' '.join(lines))} "
        spans, start = [], 0
        for _, key in rows:
            at = flat.find(f" {key} ", start)
            if at < 0:
                at = flat.find(f" {key} ")
            spans.append((at, at + len(key)))
            if at >= 0:
                start = at + len(key)
        for mid, wn in pool.items():
            at = flat.find(f" {wn} ") if mid not in used and wn else -1
            if at < 0:
                continue
            above = max((i for i, (s, _) in enumerate(spans) if 0 <= s <= at), default=-1)
            own_row = above < 0 or at >= spans[above][1]
            extra.append((above, at, own_row, entry(mid, by_id[mid].get("fullName"), True)))
        extra.sort(key=lambda e: e[:2])

    matched, unmatched_rows, serial = [], [], 0
    for i in range(-1, len(rows)):
        if i >= 0:
            serial += 1
            if i in hits:
                matched.append({**hits[i], "serial": serial})
            elif i in missing:
                unmatched_rows.append({"serial": serial, "sheetName": missing[i]})
        for above, _, own_row, found in extra:
            if above == i:
                serial += own_row
                matched.append({**found, "serial": serial})

    return {"matched": matched, "unmatched": [r["sheetName"] for r in unmatched_rows],
            "unmatchedRows": unmatched_rows}
