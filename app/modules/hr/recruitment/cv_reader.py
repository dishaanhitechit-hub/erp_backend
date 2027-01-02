"""Read a candidate's CV and pull out the fields of the Add Candidate form.

read_cv(data, filename, job) -> {"fields": {...}, "method": "ai" | "basic", "warning": str | None}

PDF / DOCX / TXT text is extracted here. Claude (CV_READER_MODEL, default
claude-haiku-5-5) turns it into structured fields and, when a vacancy is
given, a 0-100 fit score. Scanned PDFs and photos of a CV go to Claude as a
document / image. When AI is switched off (AI_PROVIDER=off), not configured
or fails, a basic reader still finds the email, mobile and a likely name, so
upload never blocks adding a candidate.
"""

import base64
import io
import json
import logging
import os
import re

logger = logging.getLogger(__name__)

MAX_CV_BYTES = 10 * 1024 * 1024
ALLOWED_EXT = {"pdf", "docx", "txt", "jpg", "jpeg", "png", "webp"}
IMAGE_TYPES = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
MAX_TEXT_CHARS = 40000


class CvError(ValueError):
    """The file itself can't be used (type, size, unreadable)."""


CV_SCHEMA = {
    "type": "object",
    "properties": {
        "is_cv": {"type": "boolean"},
        "name": {"type": "string"},
        "email": {"type": "string"},
        "mobile": {"type": "string"},
        "current_location": {"type": "string"},
        "current_company": {"type": "string"},
        "current_designation": {"type": "string"},
        "total_experience": {"type": "string"},
        "current_ctc": {"type": "string"},
        "expected_ctc": {"type": "string"},
        "notice_period": {"type": "string"},
        "skills": {"type": "array", "items": {"type": "string"}},
        "education": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "degree": {"type": "string"},
                    "institute": {"type": "string"},
                    "year": {"type": "string"},
                },
                "required": ["degree", "institute", "year"],
                "additionalProperties": False,
            },
        },
        "work_history": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "company": {"type": "string"},
                    "designation": {"type": "string"},
                    "from": {"type": "string"},
                    "to": {"type": "string"},
                },
                "required": ["company", "designation", "from", "to"],
                "additionalProperties": False,
            },
        },
        "summary": {"type": "string"},
        "match_score": {"type": "integer"},
        "match_notes": {"type": "string"},
    },
    "required": [
        "is_cv", "name", "email", "mobile", "current_location", "current_company",
        "current_designation", "total_experience", "current_ctc", "expected_ctc",
        "notice_period", "skills", "education", "work_history", "summary",
        "match_score", "match_notes",
    ],
    "additionalProperties": False,
}

CV_SYSTEM = """You read job applicants' CVs (resumes) for the HR team of an Indian \
construction and engineering company, and fill the candidate form from them.

Rules:
- Copy only what the CV says. Use "" (or an empty list) when something is not in the CV. Never guess.
- name: the candidate's full name in normal capitalisation.
- mobile: digits with country code if given, e.g. "+91 9876543210".
- total_experience: total work experience as written or as summed from work_history, e.g. "6 yrs 4 mos". \
"Fresher" if the CV says so.
- current_ctc / expected_ctc / notice_period: only if stated, keep the CV's units (e.g. "6.5 LPA", "30 days").
- current_company / current_designation: the present (or latest) job.
- skills: up to 15 short items — tools, software, trades, certifications (e.g. "AutoCAD", "Quantity Surveying").
- education: highest first.
- work_history: latest first, up to 8 entries; from / to as written ("Mar 2021", "Present").
- summary: 2 plain sentences on who the candidate is, for a recruiter.
- is_cv: false if the document is clearly not a CV / resume (then leave the rest empty).
- match_score / match_notes: if a vacancy is given, score 0-100 how well the CV fits it \
(experience, skills, qualification, location) and give 1-2 sentences on strengths and gaps. \
If no vacancy is given, match_score is -1 and match_notes is ""."""


# ─── Text extraction ─────────────────────────────────────────────

def file_ext(filename):
    return (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""


def check_file(data: bytes, filename: str):
    ext = file_ext(filename)
    if ext == "doc":
        raise CvError("Old .doc files can't be read — save the CV as PDF or DOCX and upload again.")
    if ext not in ALLOWED_EXT:
        raise CvError("Upload the CV as PDF, DOCX, TXT or an image (JPG / PNG).")
    if not data:
        raise CvError("The file is empty.")
    if len(data) > MAX_CV_BYTES:
        raise CvError("The CV is larger than 10 MB.")
    return ext


def extract_text(data: bytes, ext: str) -> str:
    try:
        if ext == "pdf":
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            return "\n".join((page.extract_text() or "") for page in reader.pages[:10]).strip()
        if ext == "docx":
            import docx

            d = docx.Document(io.BytesIO(data))
            lines = [p.text for p in d.paragraphs]
            for table in d.tables:
                for row in table.rows:
                    lines.append(" | ".join(c.text for c in row.cells))
            return "\n".join(lines).strip()
        if ext == "txt":
            return data.decode("utf-8", errors="ignore").strip()
    except Exception as exc:  # a damaged file shouldn't stop the upload
        logger.warning("CV text extraction failed (%s): %s", ext, exc)
    return ""


# ─── Basic reader (no AI) ────────────────────────────────────────

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"\+?\d[\d \t().-]{8,16}\d")   # on one line: the next line is another number
EXP_RE = re.compile(r"(\d{1,2}(?:\.\d)?)\s*\+?\s*(?:years|yrs|year)", re.I)
SKIP_NAME_WORDS = {"resume", "curriculum", "vitae", "cv", "profile", "bio-data", "biodata", "objective"}


def basic_read(text: str) -> dict:
    fields = empty_fields()
    if not text:
        return fields
    email = EMAIL_RE.search(text)
    if email:
        fields["email"] = email.group(0)
    for m in PHONE_RE.finditer(text):
        digits = re.sub(r"\D", "", m.group(0))
        if 10 <= len(digits) <= 13 and digits[-10] in "6789":
            fields["mobile"] = f"+91 {digits[-10:]}"
            break
    exp = EXP_RE.search(text)
    if exp:
        fields["total_experience"] = f"{exp.group(1)} yrs"
    for line in text.splitlines()[:15]:
        line = line.strip(" :-|\t")
        if not line or EMAIL_RE.search(line) or any(ch.isdigit() for ch in line):
            continue
        words = line.replace(".", " ").split()
        if not 1 < len(words) <= 5:
            continue
        if any(w.lower().strip(":") in SKIP_NAME_WORDS for w in words):
            continue
        if all(w[:1].isalpha() for w in words):
            fields["name"] = " ".join(w.capitalize() if w.isupper() else w for w in words)
            break

    for key, rx in LABELLED.items():
        m = rx.search(text)
        if m:
            fields[key] = m.group(1).strip(" .:-|")[:60]

    fields["skills"] = _section_items(text, SKILL_HEADERS)[:15]
    edu = [ln.strip(" -•*·\t") for ln in text.splitlines() if DEGREE_RE.search(ln)]
    fields["education"] = [{"degree": ln[:150], "institute": "", "year": ""} for ln in edu[:4]]
    return fields


LABELLED = {
    "current_ctc": re.compile(r"current\s*(?:ctc|salary|package)\s*[:\-–]?\s*([^\n|;]+)", re.I),
    "expected_ctc": re.compile(r"expected\s*(?:ctc|salary|package)\s*[:\-–]?\s*([^\n|;]+)", re.I),
    "notice_period": re.compile(r"notice\s*period\s*[:\-–]?\s*([^\n|;]+)", re.I),
    "current_location": re.compile(r"(?:current\s*)?location\s*[:\-–]\s*([^\n|;]+)", re.I),
}
SKILL_HEADERS = ("skills", "key skills", "technical skills", "core competencies", "software skills",
                 "software knowledge", "areas of expertise", "competencies")
SECTION_HEADER_RE = re.compile(r"^[A-Z][A-Z &/]{3,40}:?$")
LABEL_LINE_RE = re.compile(r"^[A-Za-z][A-Za-z .]{1,25}:\s")  # "Notice Period: 15 days"
DEGREE_RE = re.compile(
    r"\b(B\.?\s?Tech|B\.?\s?E\b|M\.?\s?Tech|M\.?\s?E\b|Diploma|B\.?\s?Sc|M\.?\s?Sc|MBA|BBA|B\.?\s?Com|M\.?\s?Com|"
    r"ITI|Polytechnic|B\.?\s?Arch|Ph\.?\s?D|Graduat|Post[- ]Graduat|12th|10th|HSC|SSC)", re.I)


def _section_items(text, headers):
    """Items under a heading like 'SKILLS', split on commas / bullets, until the next heading."""
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        head = ln.strip(" :-•*\t").lower()
        if head not in headers:
            continue
        items = []
        for nxt in lines[i + 1:i + 15]:
            s = nxt.strip()
            if not s:
                if items:
                    break
                continue
            if (SECTION_HEADER_RE.match(s) or LABEL_LINE_RE.match(s)) and items:
                break
            for part in re.split(r"[,|•·;]|\s{2,}", s):
                part = part.strip(" -*\t.")
                if 1 < len(part) <= 40:
                    items.append(part)
        return list(dict.fromkeys(items))
    return []


def empty_fields():
    return {
        "name": "", "email": "", "mobile": "", "current_location": "", "current_company": "",
        "current_designation": "", "total_experience": "", "current_ctc": "", "expected_ctc": "",
        "notice_period": "", "skills": [], "education": [], "work_history": [], "summary": "",
        "match_score": None, "match_notes": "",
    }


# ─── AI reader ───────────────────────────────────────────────────

def _ai_available():
    provider = (os.getenv("AI_PROVIDER") or "claude").strip().lower()
    if provider != "claude":
        return False, "AI is switched off on the server — basic details were read, please check the form."
    if not os.getenv("ANTHROPIC_API_KEY"):
        return False, "AI is not set up on the server (no API key) — basic details were read, please check the form."
    return True, None


def _vacancy_text(job):
    if not job:
        return "No vacancy given."
    from .rich_text import to_text

    lines = [f"Vacancy: {job.title}"]
    for label, val in (
        ("Department", job.department), ("Location", job.location),
        ("Experience required", job.experience_required), ("Job type", job.job_type),
        ("Salary band", job.salary_band), ("Description", to_text(job.description)),
        ("Requirements", to_text(job.requirements)),
    ):
        if val:
            lines.append(f"{label}: {val}")
    return "\n".join(lines)


def _ai_read(text, data, ext, job):
    import anthropic
    from app.modules.ai.client import get_client, call_with_breaker

    content = []
    if text and len(text) >= 200:
        content.append({"type": "text", "text": f"CV text:\n\n{text[:MAX_TEXT_CHARS]}"})
    elif ext == "pdf":  # scanned PDF — let the model read the pages
        content.append({
            "type": "document",
            "source": {"type": "base64", "media_type": "application/pdf",
                       "data": base64.standard_b64encode(data).decode()},
        })
    elif ext in IMAGE_TYPES:
        content.append({
            "type": "image",
            "source": {"type": "base64", "media_type": IMAGE_TYPES[ext],
                       "data": base64.standard_b64encode(data).decode()},
        })
    elif text:
        content.append({"type": "text", "text": f"CV text:\n\n{text}"})
    else:
        raise CvError("No text could be read from this CV.")
    content.append({"type": "text", "text": _vacancy_text(job)})

    client = get_client().with_options(timeout=float(os.getenv("CV_READER_TIMEOUT_SECONDS") or 25))
    msg = call_with_breaker(lambda: client.messages.create(
        model=os.getenv("CV_READER_MODEL") or "claude-haiku-5-5",
        max_tokens=4000,
        system=CV_SYSTEM,
        messages=[{"role": "user", "content": content}],
        # output_config isn't a named argument in the SDK version pinned here, so send it raw.
        extra_body={"output_config": {"format": {"type": "json_schema", "schema": CV_SCHEMA}}},
    ))
    if msg.stop_reason in ("refusal", "max_tokens"):
        raise RuntimeError(f"AI stopped early ({msg.stop_reason})")
    reply = next((b.text for b in msg.content if getattr(b, "type", "") == "text"), "")
    out = json.loads(reply)
    if out.get("match_score") is not None and out["match_score"] < 0:
        out["match_score"] = None
    elif out.get("match_score") is not None:
        out["match_score"] = max(0, min(100, int(out["match_score"])))
    return out


def read_cv(data: bytes, filename: str, job=None) -> dict:
    ext = check_file(data, filename)
    text = extract_text(data, ext)

    ok, why_not = _ai_available()
    if ok:
        try:
            out = _ai_read(text, data, ext, job)
            if out.pop("is_cv", True) is False:
                return {"fields": empty_fields(), "method": "ai",
                        "warning": "This file does not look like a CV — please check it."}
            fields = empty_fields()
            fields.update({k: v for k, v in out.items() if k in fields})
            return {"fields": fields, "method": "ai", "warning": None}
        except CvError:
            raise
        except Exception as exc:
            logger.warning("AI CV reader failed: %s", exc)
            why_not = "AI could not read this CV just now — basic details were read, please check the form."

    if not text:
        return {"fields": empty_fields(), "method": "basic",
                "warning": "No text could be read from this file (scanned / image CV) and AI is not available — fill the form by hand."}
    return {"fields": basic_read(text), "method": "basic", "warning": why_not}
