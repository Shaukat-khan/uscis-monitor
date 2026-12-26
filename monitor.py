"""
US Citizenship Ready — civics data monitor
==========================================
Builds civics_data.json from public sources, diffs it against the last
committed snapshot, emails one consolidated alert if anything changed,
and writes the JSON so GitHub Actions can commit it back to the repo.

Required GitHub Secrets:
  GMAIL_USER, GMAIL_PASSWORD, NOTIFY_EMAIL
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import smtplib
import sys
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from io import BytesIO
from typing import Any

import requests
from pypdf import PdfReader

PDF_URL = (
    "https://www.uscis.gov/sites/default/files/document/"
    "questions-and-answers/2025-Civics-Test-128-Questions-and-Answers.pdf"
)
TESTUPDATES_URL = "https://www.uscis.gov/citizenship/testupdates"
LEGISLATORS_URL = (
    "https://unitedstates.github.io/congress-legislators/legislators-current.json"
)
GOVERNORS_WIKI_URL = (
    "https://en.wikipedia.org/wiki/List_of_current_United_States_governors"
)
HOUSE_DIRECTORY_URL = "https://www.house.gov/representatives"
SENATE_DIRECTORY_URL = "https://www.senate.gov/senators/index.htm"
DATA_FILE = "civics_data.json"
UA = (
    "Mozilla/5.0 (compatible; USCitizenshipReadyMonitor/1.0; "
    "+https://github.com/Shaukat-khan/uscis-monitor)"
)

GMAIL_USER = os.environ.get("GMAIL_USER", "")
GMAIL_PASSWORD = os.environ.get("GMAIL_PASSWORD", "")
NOTIFY_EMAIL = os.environ.get("NOTIFY_EMAIL", GMAIL_USER)

STATE_NAMES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR",
    "California": "CA", "Colorado": "CO", "Connecticut": "CT", "Delaware": "DE",
    "Florida": "FL", "Georgia": "GA", "Hawaii": "HI", "Idaho": "ID",
    "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS",
    "Kentucky": "KY", "Louisiana": "LA", "Maine": "ME", "Maryland": "MD",
    "Massachusetts": "MA", "Michigan": "MI", "Minnesota": "MN",
    "Mississippi": "MS", "Missouri": "MO", "Montana": "MT", "Nebraska": "NE",
    "Nevada": "NV", "New Hampshire": "NH", "New Jersey": "NJ",
    "New Mexico": "NM", "New York": "NY", "North Carolina": "NC",
    "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK", "Oregon": "OR",
    "Pennsylvania": "PA", "Rhode Island": "RI", "South Carolina": "SC",
    "South Dakota": "SD", "Tennessee": "TN", "Texas": "TX", "Utah": "UT",
    "Vermont": "VT", "Virginia": "VA", "Washington": "WA",
    "West Virginia": "WV", "Wisconsin": "WI", "Wyoming": "WY",
}


def http_get(url: str, timeout: int = 45) -> requests.Response:
    print(f"GET {url}")
    resp = requests.get(url, headers={"User-Agent": UA}, timeout=timeout)
    resp.raise_for_status()
    return resp


def load_json(path: str) -> dict[str, Any]:
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_json(path: str, data: dict[str, Any]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    print(f"Wrote {path}")


FOOTER_RE = re.compile(
    r"^(?:\d+\s+of\s+\d+|uscis\.gov(?:/citizenship)?/?|www\.uscis\.gov.*|"
    r"m-1778.*|128 civics questions.*)$",
    re.I,
)
VISIT_UPDATES_RE = re.compile(
    r"visit\s+uscis\.gov/citizenship/testupdates",
    re.I,
)
PAGE_NUM_QUESTION_RE = re.compile(r"^\d+\s+of\s+\d+$", re.I)

# PDF answers that only point at testupdates — fill from executive names.
CURRENT_OFFICIAL_QUESTIONS = {
    30: "speaker_of_the_house",
    38: "president",
    39: "vice_president",
    57: "chief_justice",
}


def _is_noise_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    if FOOTER_RE.match(stripped):
        return True
    if PAGE_NUM_QUESTION_RE.match(stripped):
        return True
    if stripped.lower() in {"*", "•"}:
        return True
    return False


def _clean_pdf_text(raw_text: str) -> str:
    kept = []
    for line in raw_text.splitlines():
        if _is_noise_line(line):
            continue
        kept.append(line)
    return "\n".join(kept)


SENIOR_IDS = [2,7,12,20,30,36,38,39,44,52,61,66,74,78,86,94,113,115,121,126]

def parse_questions(raw_text):
    """Separate numbered prompts, bulleted answers, and PDF layout text."""
    questions = {}
    current = None
    heading = re.compile(
        r"^(?:[A-C]:\s|AMERICAN GOVERNMENT$|AMERICAN HISTORY$|SYMBOLS AND HOLIDAYS$)",
        re.I,
    )
    for raw_line in raw_text.splitlines():
        line = " ".join(raw_line.split())
        if _is_noise_line(line) or heading.match(line):
            continue
        match = re.match(r"^(\d{1,3})\.\s+(.+)$", line)
        if match and 1 <= int(match[1]) <= 128:
            number = int(match[1])
            if str(number) in questions:
                raise ValueError(f"Duplicate question ID: {number}")
            current = {"number": number, "question": match[2], "answers": [], "senior": False}
            questions[str(number)] = current
        elif current is not None:
            if line.startswith("For a complete list of tribes,"):
                current.setdefault("notes", []).append(line)
            elif line.startswith(("•", "●", "▪")):
                current["answers"].append(line[1:].strip())
            elif current.get("notes"):
                current["notes"][-1] += " " + line
            elif current["answers"]:
                current["answers"][-1] += " " + line
            else:
                current["question"] += " " + line
    for question in questions.values():
        question["senior"] = question["question"].endswith(("*", "★"))
    # The PDF text layer can emit replacement glyphs for the two quotes in
    # this answer. Restore the quote pair verified against USCIS M-1778.
    if "113" in questions:
        questions["113"]["answers"] = [
            re.sub(
                r"\ufffd(not be judged by the color of their skin, but by the content of their character)\ufffd",
                r"“\1”",
                answer,
            )
            for answer in questions["113"]["answers"]
        ]
    return questions

def question_problems(questions):
    errors = []
    expected = {str(number) for number in range(1, 129)}
    if set(questions) != expected:
        errors.append("128 unique question IDs required")
    for key in sorted(expected & set(questions), key=int):
        entry = questions[key]
        if not isinstance(entry, dict) or entry.get("number") != int(key):
            errors.append(f"Question {key}: wrong ID")
            continue
        prompt, answers = entry.get("question"), entry.get("answers")
        if not isinstance(prompt, str) or not prompt.strip() or "\ufffd" in prompt:
            errors.append(f"Question {key}: malformed prompt")
        if not isinstance(answers, list) or not answers or any(
            not isinstance(answer, str) or not answer.strip() or "\ufffd" in answer
            or re.match(r"^(?:[A-C]:|AMERICAN GOVERNMENT|AMERICAN HISTORY|SYMBOLS AND HOLIDAYS|\d+ of \d+)", answer.strip(), re.I)
            for answer in answers
        ):
            errors.append(f"Question {key}: malformed answer")
        if entry.get("senior") is not (int(key) in SENIOR_IDS):
            errors.append(f"Question {key}: wrong senior marker")
        if key == "97" and (
            not isinstance(prompt, str)
            or not prompt.endswith("are U.S. citizens?")
            or answers != ["14th Amendment"]
        ):
            errors.append("Question 97: expected full citizenship question and 14th Amendment answer")
    return errors


def fetch_civics_questions() -> tuple[dict[str, Any], list[int], str]:
    pdf_bytes = http_get(PDF_URL).content
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
    reader = PdfReader(BytesIO(pdf_bytes))
    pages = [page.extract_text() or "" for page in reader.pages]
    questions = parse_questions("\n".join(pages))
    seniors = sorted(
        q["number"] for q in questions.values() if q.get("senior")
    )
    return questions, seniors, pdf_sha


def _looks_like_person_name(text: str) -> bool:
    t = text.strip()
    if not t or len(t) > 80:
        return False
    low = t.lower()
    if any(
        junk in low
        for junk in (
            "answers will vary",
            "visit ",
            "nine",
            "republican",
            "democrat",
            "party",
            "birth name",
            "governor of",
            "list of",
            "mayor of",
            "seal of",
            "flag of",
        )
    ):
        return False
    if re.search(r"\d", t):
        return False
    # Require at least a first + last, not a last-name-only USCIS shortcut.
    parts = [p for p in re.split(r"\s+", t) if p]
    return len(parts) >= 2


def _best_person_name(candidates: list[str]) -> str:
    people = [c.strip() for c in candidates if _looks_like_person_name(c)]
    if not people:
        return ""
    # Prefer the most complete form ("Donald J. Trump" over "Donald Trump").
    return max(people, key=lambda n: (len(n), n))


def _names_for_heading(html: str, heading_regex: str) -> str:
    """Take names from the list under one 2025-test heading, not the next question."""
    pattern = re.compile(
        heading_regex + r".*?(?:<ul[^>]*>(.*?)</ul>|(?:<li[^>]*>.*?</li>\s*)+)",
        re.I | re.S,
    )
    match = pattern.search(html)
    if not match:
        return ""
    block = match.group(0)
    # Stop before the next numbered civics heading if the regex overran.
    nxt = re.search(r"(?:<p[^>]*>)?\s*\d{1,3}\.\s+", block[20:], flags=re.I)
    if nxt:
        block = block[: 20 + nxt.start()]
    items = re.findall(r"<li[^>]*>(.*?)</li>", block, flags=re.I | re.S)
    names = []
    for item in items:
        text = re.sub(r"<[^>]+>", " ", item)
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            names.append(text)
    return _best_person_name(names)


def fetch_executive() -> dict[str, Any]:
    html = http_get(TESTUPDATES_URL).text
    marker = "2025 Naturalization Civics Test"
    pos = html.find(marker)
    section = html[pos:] if pos >= 0 else html
    # Do not search for "President of the United States now" — that substring
    # also matches "Vice President of the United States now".
    executive = {
        "president": _names_for_heading(
            section,
            r"What is the name of the President of the United States now",
        ),
        "vice_president": _names_for_heading(
            section,
            r"What is the name of the Vice President of the United States now",
        ),
        "speaker_of_the_house": _names_for_heading(
            section,
            r"What is the name of the Speaker of the House of Representatives now",
        ),
        "chief_justice": _names_for_heading(
            section,
            r"Who is the Chief Justice of the United States now",
        ),
        "source": TESTUPDATES_URL,
    }
    print("Executive:", {k: v for k, v in executive.items() if k != "source"})
    return executive


def apply_current_officials(
    questions: dict[str, Any], executive: dict[str, Any]
) -> dict[str, Any]:
    for number, field in CURRENT_OFFICIAL_QUESTIONS.items():
        name = (executive.get(field) or "").strip()
        if not name:
            continue
        key = str(number)
        if key not in questions:
            continue
        questions[key]["answers"] = [name]
    return questions


def _official_name(entry: dict[str, Any]) -> str:
    name = entry.get("name") or {}
    official = name.get("official_full")
    if official:
        return official
    parts = [name.get("first"), name.get("middle"), name.get("last")]
    return " ".join(p for p in parts if p).strip()


def fetch_congress() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    data = http_get(LEGISLATORS_URL).json()
    senators: list[dict[str, Any]] = []
    reps: list[dict[str, Any]] = []
    for person in data:
        terms = person.get("terms") or []
        if not terms:
            continue
        current = terms[-1]
        if current.get("end") and current["end"] < datetime.now(timezone.utc).date().isoformat():
            continue
        rec = {
            "name": _official_name(person),
            "state": current.get("state"),
            "party": current.get("party"),
            "url": current.get("url"),
        }
        if current.get("type") == "sen":
            rec["class"] = current.get("class")
            senators.append(rec)
        elif current.get("type") == "rep":
            district = current.get("district")
            rec["district"] = "At-Large" if district in (0, "0", None) else str(district)
            reps.append(rec)
    senators.sort(key=lambda r: (r["state"] or "", r["name"]))
    reps.sort(key=lambda r: (r["state"] or "", r["district"], r["name"]))
    print(f"Congress: {len(senators)} senators, {len(reps)} representatives")
    return senators, reps


SORTNAME_RE = re.compile(
    r"\{\{\s*sortname\s*\|([^}|]+)\|([^}|]+)(?:\|([^}]+))?\}\}",
    re.I,
)
GOVERNOR_OF_LINK_RE = re.compile(
    r"\[\[Governor of ([^|\]]+)\|([^\]]+)\]\]",
    re.I,
)
WIKI_LINK_RE = re.compile(r"\[\[([^\]|#]+)(?:\|([^\]]+))?\]\]")


def _sortname_display(first: str, last: str, extra: str | None) -> str:
    first, last = first.strip(), last.strip()
    extra = (extra or "").strip()
    extra_low = extra.lower()
    if extra and not extra_low.startswith("dab=") and extra_low not in (
        "nolink",
        "nolink=1",
    ):
        if _looks_like_person_name(extra):
            return extra
    return f"{first} {last}".strip()


def parse_governors_wikitext(wikitext: str) -> list[dict[str, Any]]:
    """Read person names from the state-governors table, not office page titles."""
    section = re.search(
        r"==\s*State governors\s*==(.*?)==\s*Territory governors\s*==",
        wikitext,
        flags=re.S | re.I,
    )
    body = section.group(1) if section else wikitext
    table = re.search(r"\{\|(.*?)\|\}", body, flags=re.S)
    if not table:
        return []
    governors: dict[str, str] = {}
    for raw_row in re.split(r"\n\|-", table.group(1)):
        state_code = None
        for _office, label in GOVERNOR_OF_LINK_RE.findall(raw_row):
            label = label.strip()
            if label in STATE_NAMES:
                state_code = STATE_NAMES[label]
                break
        if not state_code:
            continue
        name = ""
        sort_match = SORTNAME_RE.search(raw_row)
        if sort_match:
            name = _sortname_display(*sort_match.groups())
        if not _looks_like_person_name(name):
            for target, display in WIKI_LINK_RE.findall(raw_row):
                target = target.strip()
                if target.lower().startswith(
                    ("file:", "governor of", "list of", "category:")
                ):
                    continue
                candidate = (display or target).strip()
                if candidate in STATE_NAMES:
                    continue
                if _looks_like_person_name(candidate):
                    name = candidate
                    break
        if _looks_like_person_name(name):
            governors[state_code] = name

    rows = [
        {"state": code, "name": governors[code], "state_name": name}
        for name, code in STATE_NAMES.items()
        if code in governors
    ]
    rows.sort(key=lambda r: r["state"])
    return rows


def fetch_governors() -> list[dict[str, Any]]:
    api = "https://en.wikipedia.org/w/api.php"
    print(f"GET {api} (governors wikitext)")
    resp = requests.get(
        api,
        params={
            "action": "parse",
            "page": "List_of_current_United_States_governors",
            "prop": "wikitext",
            "format": "json",
            "redirects": 1,
        },
        headers={"User-Agent": UA},
        timeout=45,
    )
    resp.raise_for_status()
    wikitext = resp.json()["parse"]["wikitext"]["*"]
    rows = parse_governors_wikitext(wikitext)
    missing = [code for code in STATE_NAMES.values() if code not in {r["state"] for r in rows}]
    print(f"Governors: {len(rows)}")
    if missing:
        raise RuntimeError(
            f"Governor scrape returned {len(rows)} states, missing {missing}"
        )
    return rows


def _comparison_text(value: str) -> str:
    value = unicodedata.normalize("NFC", value)
    value = value.translate(str.maketrans("‘’“”", "''\"\""))
    value = "".join(char for char in value if unicodedata.category(char) != "Cf")
    return " ".join(value.split())


_REPORT_PUNCTUATION = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "‛": "'",
    "“": '"', "”": '"', "„": '"', "‟": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "―": "-", "−": "-",
})


def _report_text(value: str) -> str:
    """Normalize text only for matching seats and deciding what to report."""
    value = unicodedata.normalize("NFKC", _comparison_text(value))
    return " ".join(value.translate(_REPORT_PUNCTUATION).split())


def canonicalize(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: canonicalize(v) for k, v in sorted(obj.items())}
    if isinstance(obj, list):
        return [canonicalize(v) for v in obj]
    if isinstance(obj, str):
        return _report_text(obj)
    return obj



def _index_by(rows: list[dict[str, Any]], *keys: str) -> dict[str, dict[str, Any]]:
    out = {}
    for row in rows:
        key = "|".join(_report_text(str(row.get(k, ""))) for k in keys)
        out[key] = row
    return out


def diff_named(
    category: str,
    old_rows: list[dict[str, Any]],
    new_rows: list[dict[str, Any]],
    key_fields: tuple[str, ...],
    label_fn,
) -> list[str]:
    old_map = _index_by(old_rows, *key_fields)
    new_map = _index_by(new_rows, *key_fields)
    changes = []
    for key in sorted(set(old_map) | set(new_map)):
        if key not in old_map:
            changes.append(f"{category}: added {label_fn(new_map[key])}")
        elif key not in new_map:
            changes.append(f"{category}: removed {label_fn(old_map[key])}")
        else:
            old = old_map[key]
            new = new_map[key]
            label = label_fn(new)
            if canonicalize(old.get("name")) != canonicalize(new.get("name")):
                changes.append(f"{category}: {label} changed from {old.get('name')} to {new.get('name')}")
            if canonicalize(old.get("party")) != canonicalize(new.get("party")):
                changes.append(
                    f"{category}: {label} party changed from {old.get('party')} to {new.get('party')}"
                )
    return changes



def find_changes(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    changes: list[str] = []

    old_q = old.get("civics_questions") or {}
    new_q = new.get("civics_questions") or {}
    for key in sorted(set(old_q) | set(new_q), key=lambda x: int(x) if str(x).isdigit() else 0):
        if key not in old_q:
            changes.append(f"Question {key} added")
        elif key not in new_q:
            changes.append(f"Question {key} removed")
        elif canonicalize(old_q[key]) != canonicalize(new_q[key]):
            if canonicalize(old_q[key].get("question")) != canonicalize(new_q[key].get("question")):
                changes.append(f"Question {key} text updated")
            else:
                changes.append(f"Question {key} answer updated")

    if canonicalize(old.get("seniors_questions")) != canonicalize(
        new.get("seniors_questions")
    ):
        changes.append("65+/seniors question list updated")

    old_ex = old.get("executive") or {}
    new_ex = new.get("executive") or {}
    labels = {
        "president": "President of the United States",
        "vice_president": "Vice President",
        "speaker_of_the_house": "Speaker of the House",
        "chief_justice": "Chief Justice of the Supreme Court",
    }
    for field, label in labels.items():
        if canonicalize(old_ex.get(field)) != canonicalize(new_ex.get(field)):
            changes.append(
                f"New {label}: {new_ex.get(field) or '(empty)'} "
                f"(was {old_ex.get(field) or '(empty)'})"
            )

    changes += diff_named(
        "governors",
        old.get("governors") or [],
        new.get("governors") or [],
        ("state",),
        lambda r: f"Governor of {r.get('state_name') or r.get('state')}",
    )
    changes += diff_named(
        "senators",
        old.get("senators") or [],
        new.get("senators") or [],
        ("state", "class"),
        lambda r: f"Senator {r.get('name')} ({r.get('state')})",
    )
    changes += diff_named(
        "representatives",
        old.get("representatives") or [],
        new.get("representatives") or [],
        ("state", "district"),
        lambda r: f"Representative {r.get('state')}-{r.get('district')} ({r.get('name')})",
    )
    return changes


def format_email(changes: list[str], new: dict[str, Any]) -> str:
    lines = [
        "US Citizenship Ready data update",
        "=" * 60,
        f"Generated: {new.get('generated_at')}",
        f"Total changes: {len(changes)}",
        "",
        "What changed:",
    ]
    for change in changes:
        lines.append(f"  - {change}")
    lines += [
        "",
        "Live JSON:",
        "https://raw.githubusercontent.com/Shaukat-khan/uscis-monitor/main/civics_data.json",
        "",
        f"Civics questions: {len(new.get('civics_questions') or {})}",
        f"Seniors questions: {len(new.get('seniors_questions') or [])}",
        f"Governors: {len(new.get('governors') or [])}",
        f"Senators: {len(new.get('senators') or [])}",
        f"Representatives: {len(new.get('representatives') or [])}",
        f"Executive: {new.get('executive')}",
    ]
    return "\n".join(lines)


def send_email(subject: str, body: str) -> None:
    if not GMAIL_USER or not GMAIL_PASSWORD:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            raise RuntimeError("Monitor email configuration is missing")
        print("No email credentials — printing alert:")
        print(subject)
        print(body)
        return
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = GMAIL_USER
    msg["To"] = NOTIFY_EMAIL
    msg.attach(MIMEText(body, "plain"))
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(GMAIL_USER, GMAIL_PASSWORD)
            server.sendmail(GMAIL_USER, NOTIFY_EMAIL, msg.as_string())
        print(f"Alert email sent to {NOTIFY_EMAIL}")
    except Exception as exc:
        print(f"Failed to send email: {exc}")
        raise



HOUSE_CLERK_ROSTER_URL = "https://clerk.house.gov/xml/lists/MemberData.xml"


def clerk_house_roster(raw, contact_rows, today):
    root = ET.fromstring(raw)
    if root.findtext("./title-info/congress-num") != str(119 + (today.year - 2025) // 2):
        raise ValueError("House Clerk roster is from the wrong Congress")
    published = datetime.strptime(root.attrib["publish-date"], "%B %d, %Y").date()
    if published > today:
        raise ValueError("House Clerk roster has a future publication date")
    contacts = {(row["state"], row["district"]): row for row in contact_rows}
    seen = set()
    rows = []
    for member in root.findall("./members/member"):
        code = member.findtext("statedistrict") or ""
        if not re.fullmatch(r"[A-Z]{2}\d{2}", code):
            raise ValueError("House Clerk roster contains an invalid seat")
        state = "AS" if code[:2] == "AQ" else code[:2]
        district = "At-Large" if code[2:] == "00" else str(int(code[2:]))
        seat = (state, district)
        if seat in seen:
            raise ValueError(f"House Clerk roster duplicated {seat}")
        seen.add(seat)
        info = member.find("member-info")
        if info is None or info.findtext("official-name") is None:
            raise ValueError(f"Missing House Clerk officeholder data for {seat}")
        name = info.findtext("official-name").strip()
        incumbent = contacts.get(seat, {})
        if not name:
            if info.findtext("bioguideID") or info.findtext("sworn-date"):
                raise ValueError(f"Ambiguous House Clerk vacancy for {seat}")
            rows.append({
                "name": f"Vacant ({state}-{district})",
                "state": state,
                "district": district,
                "party": None,
                "url": None,
                "vacant": True,
            })
            continue
        sworn = info.find("sworn-date")
        if sworn is None or not sworn.get("date") or not info.findtext("bioguideID"):
            raise ValueError(f"No sworn officeholder recorded for {seat}")
        if datetime.strptime(sworn.get("date"), "%Y%m%d").date() > today:
            raise ValueError(f"House Clerk recorded a future oath for {seat}")
        party_code = (info.findtext("party") or "").strip()
        party = {"D": "Democrat", "R": "Republican", "I": "Independent"}.get(party_code, party_code)
        same_name = _comparison_text(name).casefold() == _comparison_text(incumbent.get("name") or "").casefold()
        rows.append({"name": name, "state": state, "district": district,
                     "party": party, "url": incumbent.get("url") if same_name else None})
    if len(rows) != 441:
        raise ValueError(f"Expected 441 House seats including delegates and vacancies, got {len(rows)}")
    return sorted(rows, key=lambda row: (row["state"], row["district"])), published.isoformat()


def build_dataset() -> dict[str, Any]:
    questions, seniors, pdf_sha = fetch_civics_questions()
    executive = fetch_executive()
    questions = apply_current_officials(questions, executive)
    senators, contacts = fetch_congress()
    representatives, roster_date = clerk_house_roster(
        http_get(HOUSE_CLERK_ROSTER_URL).content, contacts, datetime.now(timezone.utc).date()
    )
    governors = fetch_governors()
    _assert_clean(questions, executive, governors)
    _assert_congress_complete(senators, representatives)
    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sources": {
            "civics_pdf": PDF_URL,
            "civics_pdf_sha256": pdf_sha,
            "testupdates": TESTUPDATES_URL,
            "legislators": LEGISLATORS_URL,
            "governors": GOVERNORS_WIKI_URL,
            "house": HOUSE_DIRECTORY_URL,
            "house_clerk_roster": HOUSE_CLERK_ROSTER_URL,
            "house_clerk_published_at": roster_date,
            "senate": SENATE_DIRECTORY_URL,
        },
        "civics_questions": questions,
        "seniors_questions": seniors,
        "executive": executive,
        "governors": governors,
        "senators": senators,
        "representatives": representatives,
    }


def _assert_clean(
    questions: dict[str, Any],
    executive: dict[str, Any],
    governors: list[dict[str, Any]] | None = None,
) -> None:
    failures = question_problems(questions)
    if failures:
        raise ValueError("Invalid USCIS question bank: " + "; ".join(failures))
    missing = [str(i) for i in range(1, 129) if str(i) not in questions]
    empty = [
        k
        for k in (str(i) for i in range(1, 129))
        if not (questions.get(k) or {}).get("answers")
    ]
    noisy = []
    for k, q in questions.items():
        joined = " ".join(q.get("answers") or [])
        if any(FOOTER_RE.fullmatch(answer.strip()) for answer in q["answers"]):
            noisy.append(k)
        if "uscis.gov" in joined.lower() and int(k) in CURRENT_OFFICIAL_QUESTIONS:
            noisy.append(k)
    print(
        f"Validation: missing={missing or 'none'} "
        f"empty_answers={empty or 'none'} footer_noise={noisy or 'none'}"
    )
    if missing or empty or noisy:
        raise ValueError("Incomplete or malformed civics answers")
    for field in (
        "president",
        "vice_president",
        "speaker_of_the_house",
        "chief_justice",
    ):
        value = executive.get(field)
        print(f"Validation executive.{field}={value!r}")
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Missing or invalid executive.{field}")
    if governors is not None:
        codes = [row.get("state") for row in governors]
        names = [row.get("name") or "" for row in governors]
        missing = [code for code in STATE_NAMES.values() if code not in codes]
        junk = [
            f"{row.get('state')}:{row.get('name')}"
            for row in governors
            if not _looks_like_person_name(str(row.get("name") or ""))
        ]
        print(f"Validation governors={len(governors)} missing={missing or 'none'}")
        if missing or junk or len(governors) != 50:
            raise RuntimeError(
                f"Governors invalid: count={len(governors)} missing={missing} junk={junk}"
            )
        if len(set(codes)) != 50 or len(set(names)) != 50:
            raise RuntimeError("Governors look duplicated or incomplete")


def _assert_congress_complete(senators, representatives):
    senate_states = Counter(row.get("state") for row in senators)
    if senate_states != Counter({state: 2 for state in STATE_NAMES.values()}):
        raise ValueError("Senate source must provide two current senators per state; review any vacancy")
    for rows, fields in ((senators, ("state", "class")), (representatives, ("state", "district"))):
        for row in rows:
            is_vacancy = fields[1] == "district" and row.get("vacant") is True
            valid_name = (
                row.get("name") == f"Vacant ({row.get('state')}-{row.get('district')})"
                if is_vacancy else _looks_like_person_name(row.get("name") or "")
            )
            if not all(row.get(field) for field in fields) or not valid_name:
                raise ValueError("Congress source contains an incomplete officeholder")
        seats = {tuple(row.get(field) for field in fields) for row in rows}
        if len(seats) != len(rows):
            raise ValueError("Congress source contains duplicate seats")


def _assert_safe_publish(previous, current):
    reviewed = previous.get("sources", {}).get("civics_pdf_sha256")
    if not reviewed or reviewed != current.get("sources", {}).get("civics_pdf_sha256"):
        raise ValueError("The USCIS question PDF differs from the reviewed snapshot; review before publishing")
    if datetime.fromisoformat(current["generated_at"]) < datetime.fromisoformat(previous["generated_at"]):
        raise ValueError("Candidate predates the published snapshot")
    old_roster_date = previous.get("sources", {}).get("house_clerk_published_at", "")
    new_roster_date = current.get("sources", {}).get("house_clerk_published_at", "")
    if old_roster_date and new_roster_date < old_roster_date:
        raise ValueError("House Clerk roster predates the previous official snapshot")
    old_seats = {(row["state"], row["district"]) for row in previous["representatives"]}
    new_seats = {(row["state"], row["district"]) for row in current["representatives"]}
    missing = sorted(old_seats - new_seats)
    if missing:
        raise ValueError(f"House source omitted previously published seats; verify vacancies: {missing}")


def maybe_simulate(data: dict[str, Any]) -> dict[str, Any]:
    clone = json.loads(json.dumps(data))
    for row in clone.get("governors") or []:
        if row.get("state") == "OH":
            row["name"] = "SIMULATED TEST GOVERNOR"
            break
    return clone


def main() -> int:
    print("=" * 60)
    print("US Citizenship Ready data monitor")
    print("=" * 60)
    try:
        previous = load_json(DATA_FILE)
        current = build_dataset()
        _assert_safe_publish(previous, current)
    except Exception as exc:
        send_email(
            "US Citizenship Ready monitor failed",
            f"Could not build civics_data.json.\n\nError: {exc}",
        )
        raise

    simulate = os.environ.get("SIMULATE_CHANGE") == "1"
    if simulate:
        print("SIMULATE_CHANGE=1 — Ohio governor only, file stays real")
        simulated = maybe_simulate(current)
        changes = find_changes(current, simulated)
        body = format_email(changes, simulated)
        print(body)
        send_email(
            f"[SIMULATED] US Citizenship Ready data updated — {len(changes)} change(s)",
            body,
        )
        return 0

    changes = find_changes(previous, current) if previous else []
    save_json(DATA_FILE, current)
    if changes and (output := os.environ.get("GITHUB_OUTPUT")):
        with open(output, "a", encoding="utf-8") as stream:
            stream.write("civics_changed=true\n")

    if not previous:
        print("No previous snapshot — saved baseline. No email.")
        return 0

    if not changes:
        print("No reportable changes.")
        if os.environ.get("SEND_HEARTBEAT") == "1":
            send_email(
                "US Citizenship Ready monitor still running",
                format_email([], current),
            )
        return 0

    print(f"{len(changes)} change(s) found")
    body = format_email(changes, current)
    print(body)
    send_email(
        f"US Citizenship Ready data changes detected — {len(changes)} change(s)",
        body,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
