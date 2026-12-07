"""Canonical Agent Ref parsing, lookup and scoring. No UI or database imports."""

import asyncio
import hashlib
import html
from pathlib import Path
import re
import regex as unicode_re
import urllib.parse
from difflib import SequenceMatcher
import unicodedata
import xml.etree.ElementTree as ET
import os
import threading
import time

VALIDATOR_VERSION = "2026.12.07.4"
# Normalize line endings so Windows and Linux identify the same source.
VALIDATOR_SHA256 = hashlib.sha256(Path(__file__).read_text(encoding="utf-8").encode("utf-8")).hexdigest()

# =========================
# Configuration
# =========================

TRUSTED_BASE_DOMAINS = {
    # Global / UN / MDBs
    "who.int", "un.org", "unicef.org", "worldbank.org", "oecd.org",
    # US gov
    "cdc.gov", "nih.gov", "ncbi.nlm.nih.gov", "epa.gov", "data.gov",
    # UK
    "gov.uk", "nhs.uk", "digital.nhs.uk", "ukhsa.gov.uk",
    # EU
    "europa.eu", "ecdc.europa.eu",
    # Academia/courseware (non-journal)
    "openstax.org", "open.edu", "coursera.org", "edx.org",
    # Known research resources
    "ukbiobank.ac.uk",
    # Additional likely trusted org/report sources
    "unaids.org", "saude.gov.br", "bvsms.saude.gov.br",
}

ORG_SOURCE_HINTS = {
    "world health organization", "who", "unaids", "ministry", "department",
    "government", "gov", "national", "programme", "program", "report",
    "reports", "repository", "data repository", "dataset", "data",
    "fact sheet", "statistics", "observatory", "health observatory",
    "agency", "organisation", "organization", "office for", "nhs", "ukhsa"
}

SUFFICIENT_MATCH_LABEL = "✅ Sufficient match"
CITATION_DETAILS_LABEL = "🟠 Citation details need checking"
MAJOR_MISMATCH_LABEL = "🔴 Major mismatch"
UNVERIFIED_LABEL = "🟡 Could not verify"
MANUAL_REVIEW_LABEL = "🟡 Manual review — web source"

AI_URL_NOTE = "AI tracking parameter detected: utm_source=chatgpt"

LEADING_LIST_MARKER_RE = re.compile(
    r"^\s*(?:[\u2022\u2023\u25E6\u2043\u2219•◦▪▸►●*\-–—]+|\d+[.)\]]|[A-Za-z][.)\]])\s*",
    flags=re.UNICODE
)

JOURNAL_NORMALIZATION = {
    "sleep med rev": "sleep medicine reviews",
    "nat rev neurosci": "nature reviews neuroscience",
    "psychol bull": "psychological bulletin",
    "am j clin nutr": "american journal of clinical nutrition",
    "british journal of sports medicine": "british journal of sports medicine",
    "bmc pediatrics": "bmc pediatrics",
    "progress in brain research": "progress in brain research",
    "science": "science",
    "sleep": "sleep",
    "patient education and counseling": "patient education and counseling",
    "nature reviews neuroscience": "nature reviews neuroscience",
    "immunogenetics": "immunogenetics",
}

DEFAULT_HEADERS = {
    "User-Agent": "OU-RefChecker/1.0",
    "Accept": "application/json",
}

# =========================
# Helpers & Normalizers
# =========================

async def fetch_pubmed_esearch_by_doi(client, doi_val: str):
    """Returns PubMed ESearch JSON for a DOI query."""
    url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
    params = {"db": "pubmed", "term": f"{doi_val}[AID]", "retmode": "json"}
    return await get_with_backoff(client, url, params=params, timeout=20)

def parse_esearch_first_pmid(resp_json) -> str:
    try:
        idlist = resp_json.get("esearchresult", {}).get("idlist", [])
        return idlist[0] if idlist else ""
    except Exception:
        return ""

REVIEW_TITLE_PATTERNS = [
    r"\bsystematic review\b",
    r"\bmeta-analys(?:is|es)\b",
    r"\bscoping review\b",
    r"\bumbrella review\b",
    r"\bnarrative review\b",
    r"\bliterature review\b",
    r"\breview of\b",
    r"\breview\b",
]

def infer_review_from_title(title: str) -> bool:
    t = (title or "").lower()
    if not t:
        return False
    for pat in REVIEW_TITLE_PATTERNS:
        if re.search(pat, t):
            if re.search(r"\bpeer review\b", t):
                continue
            return True
    return False

def classify_review_from_pubtypes(pubtypes: list[str]) -> tuple[bool, str]:
    """Returns (is_review, notes)."""
    pts = [p.strip().lower() for p in (pubtypes or []) if p and str(p).strip()]
    if not pts:
        return False, "no pubtypes"

    strong = {"systematic review", "review", "meta-analysis", "scoping review", "umbrella review"}
    if any(p in strong for p in pts):
        return True, "pubtype match"

    if any("review" in p for p in pts):
        return True, "pubtype contains 'review'"

    return False, "pubtypes present but no review label"

def sanitize_prefix(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", (s or "").strip())
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return (s + "_") if s else ""

def strip_leading_list_marker(ref: str) -> str:
    if not ref:
        return ref
    return LEADING_LIST_MARKER_RE.sub("", ref).strip()

def normalise_broken_url_spacing(text: str) -> str:
    """
    Fix only obvious URL line/spacing breaks without swallowing citation text
    such as (Accessed 24 April 2026).
    """
    if not text:
        return text

    fixed_lines = []
    for line in re.split(r"\r?\n", text):
        # Fix spaces immediately after a hyphen inside a URL on the same line.
        # Example: https://site.org/abc- def -> https://site.org/abc-def
        line = re.sub(r"(https?://\S*?)-[ \t]+(\S+)", r"\1-\2", line)

        # Fix spaces inside explicit DOI URLs only, not after the URL.
        # Example: https://doi.org/10.1000/abc 123 -> https://doi.org/10.1000/abc123
        def _fix_doi_url(match):
            url = match.group(0)
            return re.sub(r"[ \t]+", "", url)

        line = re.sub(
            r"https?://(?:dx\.)?doi\.org/10\.\d{4,9}/[^\s<>\]]+",
            _fix_doi_url,
            line,
            flags=re.I
        )

        fixed_lines.append(line)

    return "\n".join(fixed_lines)

def clean_ref(ref: str) -> str:
    s = ref or ""
    s = strip_leading_list_marker(s)
    s = normalise_broken_url_spacing(s)
    s = s.replace("\u00a0", " ")

    s = re.sub(r"\[(?:Online|online)\]", "", s, flags=re.I)
    s = re.sub(r"\bAvailable at\b.*?$", "", s, flags=re.I)
    s = re.sub(r"\b(?:Accessed|Assessed)(?: date)?\b.*?$", "", s, flags=re.I)
    s = " ".join(s.split())
    return s.strip(" .")


def extract_first_author(ref: str) -> str:
    authors = extract_author_surnames(ref)
    return authors[0] if authors else ""

YEAR_TOKEN_RE = re.compile(
    r"\b(?P<year>1[89]\d{2}|20\d{2})(?P<suffix>[a-z])?\b",
    flags=re.I,
)

ET_AL_PATTERN = r"\bet(?:\s*\.\s*|\s+)al\b\.?"
ET_AL_RE = re.compile(ET_AL_PATTERN, flags=re.I)

AUTHOR_NAME_INITIAL = r"[\p{Lu}\p{Lt}\p{Lo}]"
AUTHOR_NAME_WORD = rf"{AUTHOR_NAME_INITIAL}[\p{{L}}\p{{M}}'’\x60\-]*"
AUTHOR_FAMILY_NAME = (
    rf"(?:(?:[Dd]e|[Dd]el|[Dd]er|[Dd]i|[Dd]a|[Dd]os|[Dd]u|"
    rf"[Vv]an|[Vv]on|[Ll]a|[Ll]e)\s+){{0,3}}{AUTHOR_NAME_WORD}"
)
_AUTHOR_INITIALS = r"\p{Lu}\p{M}*\.?(?:[\s-]*\p{Lu}\p{M}*\.?){0,7}"
_COLLECTIVE_NAME = rf"(?:{AUTHOR_NAME_WORD}\s+){{1,6}}(?:Collaboration|Consortium|Team|Group)"
_NAMED_AUTHOR = (
    rf"(?P<surname>{_COLLECTIVE_NAME}|{AUTHOR_FAMILY_NAME})"
    rf"(?:\s*,\s*(?:{AUTHOR_NAME_WORD}\s+)?{_AUTHOR_INITIALS}|\s+{_AUTHOR_INITIALS}|\.(?=\s*,))?"
)
_ABBREVIATED_AUTHORS_RE = unicode_re.compile(
    rf"^{_NAMED_AUTHOR}(?:\s*(?:[,;&]|\band\b)\s*{_NAMED_AUTHOR})*"
    rf"(?:\s*[,;]\s*|\s+)(?P<abbreviation>(?i:{ET_AL_PATTERN}))"
)
_ABBREVIATED_AUTHOR_YEAR_RE = re.compile(rf"\s*\(\s*{YEAR_TOKEN_RE.pattern}\s*\)", re.I)


def abbreviated_author_prefix(ref: str):
    """Recognise the marker only after a structurally valid author list."""
    text = strip_leading_list_marker(ref or "").lstrip(" \"'“”‘’")
    match = _ABBREVIATED_AUTHORS_RE.match(text)
    if match:
        before = text[:match.start("abbreviation")].rstrip()
        after = text[match.end():].lstrip(" ,.;")
        # A full stop can end the byline in citations that place the year
        # after the title. Require a comma, a year, or a visible title quote
        # to distinguish an abbreviation from a title beginning with it.
        if before.endswith(".") and after and not (
            YEAR_TOKEN_RE.match(after.lstrip("( ")) or after[0] in "\"'\u2018\u201c"
        ):
            return None
    return match


def reference_uses_et_al(ref: str) -> bool:
    return abbreviated_author_prefix(ref) is not None


def extract_author_surnames(ref: str) -> list[str]:
    """Extract every explicitly supplied author surname before the title/year.

    The parser covers surname-first Harvard forms, initial-based Vancouver
    forms, a final given-name-first author, and organisational authors. It does
    not invent the omitted names represented by ``et al.``.
    """
    text = strip_leading_list_marker(ref or "").lstrip(" \"'“”‘’")
    if not text:
        return []

    abbreviation = abbreviated_author_prefix(text)
    if abbreviation:
        return abbreviation.captures("surname")

    boundaries = []
    year_match = YEAR_TOKEN_RE.search(text)
    if year_match:
        boundaries.append(year_match.start())
    quote_positions = [
        position
        for marker in ("‘", "'", "“", '"')
        if (position := text.find(marker, 1)) >= 0
    ]
    if quote_positions:
        boundaries.append(min(quote_positions))

    prefix = text[: min(boundaries)] if boundaries else text[:350]
    prefix = prefix.strip(" ,.;:()[]")
    if not prefix:
        return []

    collective = re.match(r"^(.+?\b(?:Collaboration|Consortium|Team))(?=,|$)", prefix, re.I)
    if collective:
        remainder = prefix[collective.end():].strip(" ,.;:()")
        return [collective.group(1)] + (extract_author_surnames(remainder + " (2000)") if remainder else [])

    # The supplied surname-period-initials style is equivalent to a comma.
    # Limit this to author tokens, not periods in titles or arbitrary prose.
    prefix = unicode_re.sub(
        r"(^|[,;]\s*|\band\s+|&\s+)([\p{Lu}][\p{L}\p{M}'’\-]+)\.\s+"
        r"(?=[\p{Lu}](?:[\p{Lu}.\s\-]*)(?:,|;|$))",
        r"\1\2, ", prefix,
    )

    leading_organisation = text.split(".", 1)[0].strip(" ,.;:()[]")
    if not year_match and len(leading_organisation.split()) >= 2 and re.search(
        r"\b(?:university|organisation|organization|service|institute|agency|"
        r"department|ministry|council|centers?|nhs|unicef|who)\b",
        leading_organisation,
        flags=re.I,
    ):
        return [leading_organisation]

    # Use Unicode character properties instead of a hand-maintained Latin
    # range. This accepts accented and non-Latin letters, including combining
    # marks, while retaining the existing capitalised-name guard. ``Lo``
    # covers scripts whose letters have no upper/lower-case distinction.
    name_initial = AUTHOR_NAME_INITIAL
    name_word = AUTHOR_NAME_WORD
    family_name = AUTHOR_FAMILY_NAME
    surnames: list[str] = []

    # Surname-first forms: ``Paisley, M.F.`` or ``Stern, Claudio D``.
    for match in unicode_re.finditer(
        rf"(?:^|,\s*|\band\s+|&\s+)({family_name})"
        rf"\s*,\s*(?={name_initial})",
        prefix,
        flags=unicode_re.UNICODE,
    ):
        surnames.append(match.group(1).strip())

    # Vancouver forms: ``Bekaii-Saab TS, Yaeger R, Spira AI``.
    leading_full_given_names = bool(
        unicode_re.match(
            rf"^{name_word},\s*{name_word}(?:\s+{name_initial}\.?)?\s*,",
            prefix,
        )
    )
    first_comma_position = prefix.find(",")
    for match in unicode_re.finditer(
        rf"(?:^|,\s*|\band\s+|&\s+)({name_word})\s+"
        rf"(?:{name_initial}(?:[\p{{Lu}}\p{{Lt}}\p{{Lo}}.\-]{{0,8}}))"
        r"(?=\s*(?:,|\band\b|&|\bet\s+al\b|\.))",
        prefix,
        flags=unicode_re.UNICODE,
    ):
        if leading_full_given_names and match.start() == first_comma_position:
            continue
        surnames.append(match.group(1).strip())

    # A final given-name-first author: ``and Agnieszka M Piatkowska``.
    final_given_first = unicode_re.search(
        rf"(?:\band\s+|&\s+)(?:{name_word}\s+)+(?:{name_initial}\.?\s+)*({name_word})\s*\.?$",
        prefix,
        flags=unicode_re.UNICODE,
    )
    if final_given_first:
        surnames.append(final_given_first.group(1).strip())

    supplied = [
        surname
        for surname in surnames
        if strip_accents(surname).casefold() not in {"", "et", "al"}
    ]

    # Repeated surnames can represent different co-authors (for example,
    # ``Kim, J., Kim, H. and Bang, D.``), so order and duplicates are retained.
    if supplied:
        return supplied

    # Organisational author before an early year, e.g. ``The Open University``.
    if year_match and year_match.start() <= 160:
        organisation = text[: year_match.start()].strip(" ,.;:()[]")
        if organisation and not re.search(r"\b(?:vol|volume|journal|pp?)\.?\b", organisation, re.I):
            return [organisation]

    organisation = leading_organisation
    if len(organisation.split()) >= 2 and re.search(
        r"\b(?:university|organisation|organization|service|institute|agency|"
        r"department|ministry|council|centers?|nhs|unicef|who)\b",
        organisation,
        flags=re.I,
    ):
        return [organisation]

    # Conservative compatibility fallback for an unrecognised personal style.
    fallback = unicode_re.match(rf"^({name_word})", text, flags=unicode_re.UNICODE)
    return [fallback.group(1)] if fallback else []


def extract_year(ref: str) -> str:
    m = YEAR_TOKEN_RE.search(ref or "")
    return m.group(0) if m else ""


def parse_year_token(value: str) -> tuple[int | None, str]:
    """Return the numeric year and optional citation suffix from a year token."""
    m = YEAR_TOKEN_RE.search(value or "")
    if not m:
        return None, ""
    return int(m.group("year")), (m.group("suffix") or "").lower()

def normalize_journal_name(name: str) -> str:
    name = (name or "").strip().lower()
    name = re.sub(r"^the\s+", "", name)
    name = re.split(r"\s*:\s*official publication\b", name, maxsplit=1)[0]
    name = re.sub(r"\s*\[preprint\]\s*", "", name, flags=re.I)
    key = re.sub(r"[^\w\s]", "", name)
    key = re.sub(r"\s+", " ", key)
    if key in JOURNAL_NORMALIZATION:
        return JOURNAL_NORMALIZATION[key]
    for abbr, full in JOURNAL_NORMALIZATION.items():
        if key.startswith(abbr):
            return full
    return name

def quoted_publication_tail(ref: str) -> str | None:
    """Return citation details after a quoted title, excluding lookup URLs."""
    title = extract_title(ref)
    if not title:
        return None
    position = ref.find(title)
    end = position + len(title)
    if position <= 0 or end >= len(ref):
        return None
    if ref[:position].rstrip()[-1:] not in {"'", "‘", '"', "“"}:
        return None
    if ref[end] not in {"'", "’", '"', "”"}:
        return None
    tail = ref[end + 1:].lstrip(" ,.;")
    return re.split(r"\bavailable\s+(?:at|online)|https?://|\bdoi:|\bPMCID?:", tail, maxsplit=1, flags=re.I)[0].strip()


def extract_journal(ref: str) -> str:
    tail = quoted_publication_tail(ref)
    if tail is not None:
        journal = re.split(r",\s*(?=\d|vol\b|pp?\.|pg\b)|\s+vol\.?\s+\d", tail, maxsplit=1, flags=re.I)[0]
        return normalize_journal_name(journal.strip(" ,.;"))
    s = re.sub(r"doi:.*", "", ref, flags=re.I)
    s = re.sub(r"pmid:.*", "", s, flags=re.I)
    s = re.sub(r"available at:.*", "", s, flags=re.I)
    yr = re.search(r"\b(?:1[89]\d{2}|20\d{2})[a-z]?\b", s)
    if not yr:
        return ""
    after = s[yr.end():].strip()
    quoted_journal = re.search(
        r"['’\"”]\s*[,\.]?\s*([^,'’\"“”\n]+?)\s*,\s*(?:\d|vol\b)",
        after, flags=re.I,
    )
    if quoted_journal:
        return normalize_journal_name(quoted_journal.group(1).strip())
    # An unquoted title can end before a one-word journal, volume and article number.
    locator_journal = re.search(
        r"(?<=\S)\.\s+([^\W\d_][\w-]*)\s*,\s*\d{1,4}\s*,\s*\d{5,}\.?(?=\s*(?:$|https?://))",
        after, flags=re.I,
    )
    if locator_journal:
        return normalize_journal_name(locator_journal.group(1))
    parts = re.split(r"[.,]", after)
    for i, part in enumerate(parts):
        if re.search(r"\d", part):
            if i > 0:
                cand = parts[i - 1].strip(" ;:()")
                if len(cand.split()) > 1:
                    return normalize_journal_name(cand)
    for part in parts:
        if any(w in part.lower() for w in [
            "journal", "review", "bulletin", "research", "studies",
            "letters", "proceedings", "transactions", "reports", "pediatrics",
            "neuroscience", "medicine", "science", "sleep", "counseling", "counselling", "education",
            "immunogenetics", "nature reviews", "lancet"
        ]):
            return normalize_journal_name(part.strip(" ;:()"))
    return ""

def extract_title(ref: str) -> str:
    if not ref:
        return ""

    # Accept straight/curly single or double quotation marks. The look-ahead
    # helps distinguish a closing quote from an apostrophe inside the title.
    quote_patterns = [
        r"['‘]\s*(.{2,300}?)\s*['’](?=\s*(?:[,.;]|[A-Z]))",
        r'["“]\s*(.{2,300}?)\s*["”](?=\s*(?:[,.;]|[A-Z]))',
    ]
    for pattern in quote_patterns:
        m_q = re.search(pattern, ref)
        if m_q:
            return m_q.group(1).strip()

    m = re.search(
        r"(?:\(\d{4}[a-z]?\)|[, ]\s*\d{4}[a-z]?)\.?\s+([^\.]{5,300})\.",
        ref
    )
    if m:
        return m.group(1).strip()

    m2 = re.search(
        r"(?:\(\d{4}[a-z]?\)|[, ]\s*\d{4}[a-z]?)\.?\s+(.+?)(?=(?:\.\s+[A-Z][A-Za-z&\-\s]+,|\.\s+pp\.|Available at|https?://|doi:|PMID:|PMCID:|$))",
        ref
    )
    return m2.group(1).strip() if m2 else ""

def clean_doi_value(raw: str) -> str:
    """
    Cleans DOI strings and removes common trailing citation/access-date text.
    """
    if not raw:
        return ""

    s = urllib.parse.unquote(str(raw)).strip()

    s = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", s, flags=re.I)
    s = re.sub(r"^doi:\s*", "", s, flags=re.I)

    # URL query strings and fragments are transport metadata, not part of the
    # DOI. This is especially important for links carrying AI/marketing UTM
    # parameters, which would otherwise be sent to Crossref as part of the DOI.
    s = re.split(r"[?#]", s, maxsplit=1)[0]

    # Stop before access-date text, including cases where spacing has already collapsed:
    # 10.7326/M14-0737(Assessed24April2026)
    s = re.split(r"(?i)(?:\s|\(|%28)*(?:accessed|assessed)\b", s)[0]

    # Remove common trailing punctuation.
    # A trailing backslash commonly appears when references have passed
    # through Markdown/CSV escaping. It is transport punctuation, not DOI
    # content, and must not be sent to Crossref or doi.org.
    s = s.rstrip(".,;:]}>'\"\\")

    # Remove a trailing unmatched closing bracket.
    while s.endswith(")") and s.count("(") < s.count(")"):
        s = s[:-1].rstrip(".,;:\\")

    return s

def extract_doi(ref: str):
    if not ref:
        return None

    # Cochrane's article view suffix is a URL route, not part of the DOI.
    # Rewrite only recognised routes; DOI suffixes may legitimately contain '/'.
    for url in extract_urls(ref):
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        if host in {"www.cochranelibrary.com", "cochranelibrary.com",
                    "www-cochranelibrary-com.libezproxy.open.ac.uk"}:
            match = re.fullmatch(
                r"/cdsr/doi/(10\.1002/[^/]+)/(?:full|abstract|pdf)/?",
                urllib.parse.unquote(parsed.path), re.I,
            )
            if match:
                ref = ref.replace(url, "https://doi.org/" + match.group(1))

    patterns = [
        r"\[(10\.\d{4,9}/[^\s<>\]]+)\]\(https?://(?:dx\.)?doi\.org/\1\)",
        r"\[(10\.\d{4,9}/[^\s<>\]]+)\]",
        r"doi\.org/(10\.\d{4,9}/[^\s<>\]]+)",
        r"\bdoi:\s*(10\.\d{4,9}/[^\s<>\]]+)",
        r"\b(10\.\d{4,9}/[^\s<>\]]+)",
    ]

    for pat in patterns:
        m = re.search(pat, ref, flags=re.I)
        if m:
            doi = clean_doi_value(m.group(1))
            return doi if doi else None

    return None

def clean_url_value(url: str) -> str:
    if not url:
        return ""

    u = str(url).strip()

    # Stop before access-date text.
    u = re.split(r"(?i)(?:\s|\(|%28)*(?:accessed|assessed)\b", u)[0]

    # Remove common trailing punctuation.
    u = u.rstrip(".,;")

    # Remove unmatched trailing closing bracket.
    while u.endswith(")") and u.count("(") < u.count(")"):
        u = u[:-1].rstrip(".,;")

    return u

def extract_pmcid(ref: str):
    m = re.search(r"\bPMCID:\s*(PMC\d+)\b", ref, flags=re.I)
    if m:
        return m.group(1).upper()
    m = re.search(r"pmc\.ncbi\.nlm\.nih\.gov\/articles\/(PMC\d+)", ref, flags=re.I)
    if m:
        return m.group(1).upper()
    return ""

def extract_pmid(ref: str) -> str:
    """Extract a PMID supplied directly or through a PubMed article URL."""
    if not ref:
        return ""

    explicit = re.search(r"\bPMID:\s*(\d+)\b", ref, flags=re.I)
    if explicit:
        return explicit.group(1)

    # PubMed URLs are stable identifiers for journal articles. Treating the
    # numeric path as a PMID prevents otherwise complete journal references
    # from being caught by the generic organisational/web-source shortcut.
    for url in extract_urls(ref):
        try:
            parsed = urllib.parse.urlparse(url)
            host = (parsed.netloc or "").lower().split(":", 1)[0]
            if host == "pubmed.ncbi.nlm.nih.gov":
                match = re.match(r"^/(\d+)(?:/|$)", parsed.path or "")
                if match:
                    return match.group(1)
        except (TypeError, ValueError):
            continue

    return ""

def extract_urls(ref: str):
    if not ref:
        return []

    s = normalise_broken_url_spacing(ref)
    urls = re.findall(r"https?://[^\s<>\]]+", s, flags=re.I)

    out = []
    seen = set()

    for u in urls:
        u = clean_url_value(u)
        if u and u not in seen:
            seen.add(u)
            out.append(u)

    return out

def extract_primary_url(ref: str) -> str:
    urls = extract_urls(ref)
    return urls[0] if urls else ""

def has_chatgpt_utm_source(ref: str) -> bool:
    """
    Flag URLs whose utm_source identifies ChatGPT.

    Handles case differences, HTML-escaped query separators, and one or more
    layers of percent encoding while avoiding unrelated UTM sources.
    """
    if not ref:
        return False

    def is_chatgpt_value(value: object) -> bool:
        normalised = urllib.parse.unquote_plus(str(value or ""))
        normalised = html.unescape(normalised).strip().casefold().rstrip("/")
        return normalised in {"chatgpt", "chatgpt.com", "www.chatgpt.com"}

    candidates = []
    candidate = normalise_broken_url_spacing(str(ref))
    for _ in range(3):
        candidate = html.unescape(candidate)
        if candidate not in candidates:
            candidates.append(candidate)
        decoded = urllib.parse.unquote_plus(candidate)
        if decoded == candidate:
            break
        candidate = decoded

    for candidate in candidates:
        for match in re.finditer(
            r"(?i)(?:[?&])utm_source\s*=\s*([^&#\s)\]]+)",
            candidate,
        ):
            if is_chatgpt_value(match.group(1).rstrip(".,;")):
                return True

        for url in extract_urls(candidate):
            try:
                parsed = urllib.parse.urlparse(url)
                for key, value in urllib.parse.parse_qsl(
                    parsed.query,
                    keep_blank_values=True,
                ):
                    if key.strip().casefold() == "utm_source" and is_chatgpt_value(value):
                        return True
            except (TypeError, ValueError):
                continue

    return False

def extract_domains(ref: str):
    urls = extract_urls(ref)
    seen, out = set(), []
    for u in urls:
        try:
            d = urllib.parse.urlparse(u).netloc.lower().replace("www.", "")
            if d and d not in seen:
                seen.add(d)
                out.append(d)
        except Exception:
            pass
    return out

def domain_is_trusted(domain: str) -> bool:
    domain = (domain or "").lower()
    return any(domain == b or domain.endswith("." + b) for b in TRUSTED_BASE_DOMAINS)

def similar(a, b):
    return SequenceMatcher(None, (a or "").lower(), (b or "").lower()).ratio()

def journals_match(ref_journal, meta_journal):
    ref_journal = normalize_journal_name(ref_journal)
    meta_journal = normalize_journal_name(meta_journal)
    ref_journal = re.sub(r"[^\w\s]", "", (ref_journal or "").lower())
    meta_journal = re.sub(r"[^\w\s]", "", (meta_journal or "").lower())
    if not ref_journal or not meta_journal:
        return False
    if ref_journal in meta_journal or meta_journal in ref_journal:
        return True
    return similar(meta_journal, ref_journal) > 0.6

def has_bibliographic_shape(ref: str) -> bool:
    if not re.search(r"\b(?:1[89]\d{2}|20\d{2})[a-z]?\b", ref):
        return False
    pages = re.search(r"\bpp?\.\s*(?:\d+|[A-Z]{1,5}\d{3,})\b", ref, flags=re.I)
    vol_issue = re.search(r"\b\d+\s*\(\d+\)", ref)
    page_range = re.search(r"\b\d+\s*[-–]\s*\d+\b", ref)
    return bool(pages or vol_issue or page_range)

def looks_scholarly_like(ref_clean: str) -> bool:
    yr = bool(extract_year(ref_clean))
    jnl = bool(extract_journal(ref_clean))
    shape = has_bibliographic_shape(ref_clean)
    vol_issue = re.search(r"\b\d{1,4}\s*\(\s*[A-Za-z0-9\-]+\s*\)", ref_clean) is not None
    pages = re.search(r"\bpp?\.\s*\d+", ref_clean, flags=re.I) is not None or re.search(r"\b\d+\s*[-–]\s*\d+\b", ref_clean) is not None
    title_len = len(extract_title(ref_clean) or "")
    return yr and (jnl or shape or vol_issue or pages or title_len >= 25)

def looks_like_org_web_source(ref: str, primary_domain: str = "") -> bool:
    ref_l = (ref or "").lower()
    ref_clean = clean_ref(ref)

    hint_hit = any(h in ref_l for h in ORG_SOURCE_HINTS)
    trusted_hit = bool(primary_domain and domain_is_trusted(primary_domain))
    has_url = bool(extract_urls(ref))

    has_identifier = bool(
        extract_doi(ref)
        or extract_pmid(ref)
        or extract_pmcid(ref)
    )

    ref_journal = extract_journal(ref_clean)
    ref_vol, ref_issue, ref_pages, _, _ = extract_vol_issue_pages(ref_clean)

    clearly_journal_structured = bool(
        ref_journal and (ref_vol or ref_issue or ref_pages or has_bibliographic_shape(ref_clean))
    )

    return bool(
        has_url
        and not has_identifier
        and (hint_hit or trusted_hit)
        and not clearly_journal_structured
    )

def strip_accents(s: str) -> str:
    if not s:
        return s
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))

def normalize_author_name(value: str) -> str:
    value = html.unescape(str(value or ""))
    value = strip_accents(value).casefold()
    # Preserve letters from every Unicode script. The previous ASCII-only
    # expression silently removed characters that the extractor accepted.
    return unicode_re.sub(r"[^\p{L}\p{N}]+", "", value)


def surname_match(submitted_surname: str, metadata_surname: str) -> bool:
    if not submitted_surname or not metadata_surname:
        return False
    submitted = normalize_author_name(submitted_surname)
    metadata = normalize_author_name(metadata_surname)
    if not submitted or not metadata:
        return False
    if submitted == metadata:
        return True
    # A single internal transcription error in a long surname is plausible.
    # Prefixes and general similarity also accept distinct family names (for
    # example, Martin and Martinez), so neither is evidence of agreement.
    return bool(
        len(submitted) == len(metadata) >= 8
        and submitted[:3] == metadata[:3]
        and submitted[-2:] == metadata[-2:]
        and sum(a != b for a, b in zip(submitted, metadata)) == 1
    )


def metadata_author_surnames(authors: object, *, preserve_positions: bool = False) -> list[str]:
    """Return comparable surnames from Crossref or PubMed author objects."""
    out = []
    for author in authors or []:
        value = ""
        if isinstance(author, dict):
            value = str(
                author.get("family")
                or author.get("last")
                or author.get("name")
                or ""
            ).strip()
        else:
            value = str(author or "").strip()

        if preserve_positions and (ET_AL_RE.fullmatch(value) or value in {"...", "\u2026"}):
            out.append("")
            break
        if not value:
            if preserve_positions:
                out.append("")
            continue
        if not preserve_positions and re.search(
            r"\b(?:on behalf of|consortium|collaborative group|study group|staff editors?)\b",
            value,
            flags=re.I,
        ):
            # Collective credits are useful metadata but are not an omitted
            # personal co-author in the student's author list.
            continue
        if "," in value:
            value = value.split(",", 1)[0].strip()
        elif re.search(r"\s+[A-Z][A-Z.\-]*$", value):
            # PubMed normally returns ``Surname AB``.
            value = value.rsplit(" ", 1)[0].strip()
        out.append(value)
    return out


def compare_author_lists(
    submitted_authors: list[str],
    metadata_authors: list[str],
    *,
    uses_et_al: bool = False,
    metadata_complete: bool = True,
) -> dict:
    """Compare all explicitly supplied authors with trusted metadata.

    Every explicitly supplied author must match. Omitted metadata authors are
    reported separately from wrong or inserted names. With
    ``et al.``, each explicitly named author must match the corresponding
    leading metadata author, while omitted names are deliberately ignored.
    """
    submitted = [a for a in submitted_authors if normalize_author_name(a)]
    metadata = [a if normalize_author_name(a) else "" for a in metadata_authors]
    if not uses_et_al:
        metadata = [a for a in metadata if a]
    known_metadata_count = sum(bool(name) for name in metadata)
    metadata_complete = metadata_complete and bool(metadata) and all(metadata)
    result = {
        "ok": False,
        "method": "not checked",
        "matched_count": 0,
        "submitted_count": len(submitted),
        "metadata_count": known_metadata_count,
        "submitted_coverage": 0.0,
        "metadata_coverage": 0.0,
        "first_author_ok": False,
        "omitted_count": 0,
        "wrong_count": 0,
        "incomplete": False,
        "contradictory": False,
        "variant_names": [],
        "wrong_names": [],
        "omitted_names": [],
        "order_changed": False,
        "issue": "",
        "style_note": (
            "Cite Them Right style could not be confirmed because the retrieved author list is incomplete or its size is unknown."
            if uses_et_al and not metadata_complete else ""
        ),
    }
    if not submitted:
        result["method"] = "no submitted authors extracted"
        return result
    if not metadata or not metadata[0]:
        result["method"] = "first author missing from metadata" if known_metadata_count else "no metadata authors"
        if uses_et_al:
            result["issue"] = "The first author is unavailable in the retrieved record."
        return result

    result["first_author_ok"] = surname_match(submitted[0], metadata[0])

    if uses_et_al:
        matched = 0
        unknown = 0
        for index, name in enumerate(submitted):
            if index < len(metadata) and metadata[index]:
                if surname_match(name, metadata[index]):
                    matched += 1
                else:
                    result["wrong_names"].append(name)
            elif metadata_complete:
                result["wrong_names"].append(name)
            else:
                unknown += 1

        result["matched_count"] = matched
        result["submitted_coverage"] = matched / len(submitted)
        result["metadata_coverage"] = matched / known_metadata_count
        result["wrong_count"] = len(result["wrong_names"])
        result["variant_names"] = [name for name, record in zip(submitted, metadata)
                                   if surname_match(name, record) and name != record]
        result["contradictory"] = bool(result["wrong_count"])
        result["ok"] = matched == len(submitted)

        if result["contradictory"]:
            result["method"] = "et al. author mismatch"
        elif unknown:
            result["method"] = "et al. named-author prefix could not be verified"
            result["issue"] = "The retrieved record does not provide every named author position."
        else:
            result["method"] = "et al. named-author prefix"
            if metadata_complete and known_metadata_count < 4:
                byline_size = "1 author" if known_metadata_count == 1 else f"{known_metadata_count} authors"
                result["style_note"] = (
                    "The student reference does not meet the four-author minimum for using et al. "
                    f"The retrieved record lists only {byline_size}. List the full byline in publication order."
                )
            elif metadata_complete:
                result["style_note"] = (
                    f"The retrieved record lists {known_metadata_count} authors. For works with "
                    "four or more authors, give the first author's surname and initials followed "
                    "immediately by et al., or list all authors in publication order."
                )
                if len(submitted) > 1:
                    result["style_note"] = (
                        f"Your entry names {len(submitted)} authors before et al. " + result["style_note"]
                    )
        return result

    unmatched_metadata = set(range(len(metadata)))
    matched = 0
    matched_indices = []
    wrong_names = []
    variant_names = []
    for submitted_name in submitted:
        match_index = next(
            (
                index
                for index in unmatched_metadata
                if surname_match(submitted_name, metadata[index])
            ),
            None,
        )
        if match_index is not None:
            unmatched_metadata.remove(match_index)
            matched += 1
            matched_indices.append(match_index)
            if submitted_name != metadata[match_index]:
                variant_names.append(submitted_name)
        else:
            wrong_names.append(submitted_name)

    submitted_coverage = matched / len(submitted)
    metadata_coverage = matched / len(metadata)
    omitted_count = len(metadata) - matched
    wrong_count = len(submitted) - matched
    result.update(
        {
            "matched_count": matched,
            "submitted_coverage": submitted_coverage,
            "metadata_coverage": metadata_coverage,
            "omitted_count": omitted_count,
            "wrong_count": wrong_count,
            "incomplete": omitted_count > 0 and wrong_count == 0,
            "contradictory": wrong_count > 0 or not result["first_author_ok"],
            "wrong_names": wrong_names,
            "omitted_names": [metadata[index] for index in sorted(unmatched_metadata)] if not wrong_names else [],
            "variant_names": variant_names,
            "order_changed": matched == len(submitted) and matched_indices != sorted(matched_indices),
        }
    )

    if len(submitted) == len(metadata) == 1:
        result["ok"] = result["first_author_ok"]
        result["method"] = "single author" if result["ok"] else "single-author mismatch"
        return result

    result["ok"] = bool(
        result["first_author_ok"]
        and submitted_coverage == 1.0
        and not result["order_changed"]
    )
    result["contradictory"] |= result["order_changed"]
    result["method"] = (
        "different author order" if result["order_changed"]
        else "incomplete author list" if result["ok"] and result["incomplete"]
        else "minor surname variant" if result["ok"] and result["variant_names"]
        else "full author list" if result["ok"]
        else "named-author mismatch"
    )
    return result


def author_comparison_fields(
    submitted_authors: list[str],
    metadata_authors: list[str],
    *,
    uses_et_al: bool,
    comparison: dict | None = None,
) -> dict:
    comparison = comparison or compare_author_lists(
        submitted_authors,
        metadata_authors,
        uses_et_al=uses_et_al,
    )
    return {
        "Extracted Authors": ", ".join(submitted_authors),
        "Metadata Authors": ", ".join(name for name in metadata_authors if name),
        "Uses et al.": bool(uses_et_al),
        "Author style note": comparison["style_note"],
        "Author match method": comparison["method"],
        "Author match count": int(comparison["matched_count"]),
        "Submitted author count": int(comparison["submitted_count"]),
        "Metadata author count": int(comparison["metadata_count"]),
        "Author submitted coverage": round(comparison["submitted_coverage"], 3),
        "Author metadata coverage": round(comparison["metadata_coverage"], 3),
        "First author matches": bool(comparison["first_author_ok"]),
        "Omitted author count": int(comparison["omitted_count"]),
        "Omitted Authors": ", ".join(comparison["omitted_names"]),
        "Wrong author count": int(comparison["wrong_count"]),
        "Author list incomplete": bool(comparison["incomplete"]),
        "Author list contradictory": bool(comparison["contradictory"]),
    }


def describe_author_conflicts(
    submitted: list[str], metadata: list[str], *, uses_et_al: bool, metadata_complete: bool = True,
) -> list[str]:
    """Explain absent and reordered names from the compared author lists."""
    details = []
    matched_positions = []
    available = set(range(len(metadata)))
    for position, name in enumerate(submitted):
        if uses_et_al:
            if position < len(metadata):
                if not metadata[position] or surname_match(name, metadata[position]):
                    continue
            elif not metadata_complete:
                continue
        matches = [index for index, record_name in enumerate(metadata)
                   if (uses_et_al or index in available)
                   and surname_match(name, record_name)]
        if not uses_et_al:
            if matches:
                matched_positions.append(matches[0])
                available.remove(matches[0])
            else:
                if any(surname_match(name, record_name) for record_name in metadata):
                    details.append(f"{name} has no distinct matching author in the retrieved author list")
                else:
                    details.append(f"{name} is named in the submitted reference but not found in the retrieved author list")
            continue
        if len(matches) == 1:
            record_position = matches[0]
            detail = (f"{name} is named as author {position + 1}, but is author "
                      f"{record_position + 1} in the retrieved record")
            if record_position > position:
                preceding = [name for name in metadata[position:record_position] if name]
                if preceding:
                    detail += "; " + ", ".join(preceding) + f" appear before {name} in that record"
            details.append(detail)
        elif not matches:
            details.append(f"{name} is named in the submitted reference but not found in the retrieved author list")
        else:
            details.append(f"{name} does not match author {position + 1} in the retrieved record")
    if not uses_et_al and matched_positions and metadata:
        if submitted and not surname_match(submitted[0], metadata[0]):
            first_positions = [index for index, record_name in enumerate(metadata)
                               if surname_match(submitted[0], record_name)]
            if len(first_positions) == 1:
                details.append(f"{submitted[0]} is named first, but is author {first_positions[0] + 1} in the retrieved record")
            else:
                details.append(f"the first named author differs from the retrieved record's first author, {metadata[0]}")
        if matched_positions != sorted(matched_positions):
            details.append("named authors appear in a different order: submitted "
                           + ", ".join(submitted) + "; retrieved " + ", ".join(metadata))
    return details

def title_similarity(a: str, b: str) -> float:
    a2 = re.sub(r"\s+", " ", (a or "").strip())
    b2 = re.sub(r"\s+", " ", (b or "").strip())
    return similar(a2, b2)


def normalize_title_for_match(value: str) -> str:
    """Normalize title text for conservative containment comparisons."""
    text = html.unescape(str(value or ""))
    text = strip_accents(text).casefold()
    text = re.sub(r"[^\w]+", " ", text, flags=re.UNICODE)
    return " ".join(text.split())


def title_is_distinctive_enough(normalized_title: str) -> bool:
    """Reject short/generic strings as containment evidence."""
    words = normalized_title.split()
    return len(normalized_title) >= 24 and len(words) >= 2


def evaluate_title_match(
    extracted_title: str,
    metadata_title: str,
    full_reference: str,
    *,
    similarity_threshold: float = 0.75,
) -> tuple[bool, float, str, float]:
    """Return title match, direct similarity, method, and confidence.

    Direct similarity remains the first choice. If parsing shortened or
    distorted the student title, a sufficiently distinctive trusted metadata
    title may validate against the extracted title or the full reference.
    """
    direct_similarity = title_similarity(extracted_title, metadata_title)
    if extracted_title and metadata_title and direct_similarity >= similarity_threshold:
        return True, direct_similarity, "extracted-title similarity", direct_similarity

    extracted_norm = normalize_title_for_match(extracted_title)
    metadata_norm = normalize_title_for_match(metadata_title)
    reference_norm = normalize_title_for_match(full_reference)

    if title_is_distinctive_enough(metadata_norm):
        if metadata_norm in extracted_norm:
            return True, direct_similarity, "metadata title found in extracted title", 1.0
        if metadata_norm in reference_norm:
            return True, direct_similarity, "metadata title found in full reference", 1.0

    if title_is_distinctive_enough(extracted_norm) and extracted_norm in metadata_norm:
        coverage = len(extracted_norm) / max(1, len(metadata_norm))
        if coverage >= 0.60:
            return True, direct_similarity, "extracted title found in metadata title", max(0.90, coverage)

    return False, direct_similarity, "no title match", direct_similarity

# --- volume/issue/pages parsing & comparison ---

def extract_vol_issue_pages(ref: str):
    tail = quoted_publication_tail(ref)
    s = tail if tail is not None else re.split(r"https?://|\bdoi:", ref, maxsplit=1, flags=re.I)[0]
    m_vi = re.search(r"(?<![\w\-])(\d{1,4})\s*\(\s*([A-Za-z0-9\-]+)\s*\)", s)
    vol = m_vi.group(1) if m_vi else ""
    issue = m_vi.group(2) if m_vi else ""
    if issue and YEAR_TOKEN_RE.fullmatch(issue):
        # In styles such as ``vol. 42 (2015a)``, the parenthesized token is
        # the publication year rather than an issue number.
        issue = ""

    if not vol:
        explicit_volume = re.search(r"\bvol(?:ume)?\.?\s+(\d{1,4})\b", s, re.I)
        vol = explicit_volume.group(1) if explicit_volume else ""
    if not issue:
        explicit_issue = re.search(r"\b(?:is|issue)\.?\s+([A-Za-z0-9\-]+)\b", s, re.I)
        issue = explicit_issue.group(1) if explicit_issue else ""

    m_pp = re.search(r"\b(?:pp?\.|pg\.?)\s*([0-9]+(?:\s*[-–]\s*[0-9]+)?)", s, flags=re.I)
    if not m_pp:
        m_pp = re.search(r"(?<![\w\-])\d{1,4}\s*\(\s*[A-Za-z0-9\-]+\s*\)\s*[,:]?\s*([0-9]+(?:\s*[-–]\s*[0-9]+)?)", s)
    if not m_pp:
        m_pp = re.search(r"(?<![\w\-)\]])([0-9]+(?:\s*[-–]\s*[0-9]+))\b", s)

    pages = m_pp.group(1) if m_pp else ""

    def parse_pages(pg: str):
        if not pg:
            return "", ""
        parts = re.split(r"[-–]\s*", pg.strip())
        if len(parts) == 2:
            return parts[0], parts[1]
        return parts[0], ""

    p_start, p_end = parse_pages(pages)
    return vol, issue, pages, p_start, p_end

def pages_match(ref_start: str, ref_end: str, cr_pages: str) -> bool:
    cr_start, cr_end = "", ""
    if cr_pages:
        parts = re.split(r"[-–]\s*", str(cr_pages))
        if len(parts) >= 1:
            cr_start = parts[0].strip()
        if len(parts) >= 2:
            cr_end = parts[1].strip()

    if not ref_start and not ref_end:
        return False
    if not cr_start and not cr_end:
        return False

    try:
        rs = int(ref_start) if ref_start else None
        re_ = int(ref_end) if ref_end else rs
        cs = int(cr_start) if cr_start else None
        ce = int(cr_end) if cr_end else cs
        if rs is None or cs is None:
            return False
        if rs == cs:
            return True
        if re_ is not None and ce is not None:
            return not (re_ < cs or ce < rs)
        return False
    except Exception:
        if ref_start and cr_start and ref_start == cr_start:
            return True
        rng = f"{ref_start}-{ref_end}".strip("-")
        return bool(rng and cr_pages and rng in str(cr_pages))

# --- DOI-from-URL inference registry (guarded by doi.org HEAD) ---

def infer_doi_from_url_candidate(url: str) -> str:
    try:
        u = urllib.parse.urlparse(url)
        host = (u.netloc or "").lower()
        path = (u.path or "")

        if host.endswith("nature.com"):
            m = re.search(r"/articles/([a-z0-9\.\-]+)$", path, flags=re.I)
            if m:
                slug = m.group(1)
                if re.match(r"^[a-z]+\.\d{4}\.\d+$", slug, flags=re.I) or re.match(r"^s\d{5,}[-\w]+$", slug, flags=re.I):
                    return f"10.1038/{slug}"

        if "elifesciences.org" in host:
            m = re.search(r"/articles/(\d+)", path)
            if m:
                return f"10.7554/eLife.{m.group(1)}"

        # A ScienceDirect PII is not a DOI suffix. Leave these URLs to the
        # bibliographic search; a guessed DOI bypasses that search entirely.

        return ""
    except Exception:
        return ""

# =========================
# Reference Splitting
# =========================
def split_references(text: str):
    if not text:
        return []

    text = normalise_broken_url_spacing(text)

    year_any = re.compile(r"\b(?:1[89]\d{2}|20\d{2})[a-z]?\b", re.I)

    vancouver_author_body = (
        r"[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ'’`\-]{1,80}"
        r"(?:\s+[A-Za-zÀ-ÖØ-öø-ÿ'’`\-]{1,40}){0,3}"
        r"\s+[A-Z][A-Z.\-]{0,8},"
    )
    vancouver_author = re.compile(rf"^{vancouver_author_body}", re.UNICODE)
    bare_numbered_marker = re.compile(
        rf"^\s*\d{{1,3}}\s+(?={vancouver_author_body})",
        re.UNICODE,
    )
    inline_numbered_reference = re.compile(
        rf"(?<=[.!?])\s+(?:\[\d{{1,3}}\]|\d{{1,3}}[.)]?)\s+"
        rf"(?={vancouver_author_body})",
        re.UNICODE,
    )

    # PDF text extraction can collapse a numbered Vancouver-style list into
    # one paragraph: "...4106. 6 Strickler JH, ...". Insert a boundary only
    # when terminal punctuation, a small list number, and an author pattern
    # all agree. Volume, issue, year and page numbers do not meet this gate.
    text = inline_numbered_reference.sub("\n", text)
    raw_lines = re.split(r"\r\n?|\n", text)

    personal_author = re.compile(
        r"^[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ'’`\-]{1,80},\s*"
        r"(?:[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ'’`\-]*|[A-Z](?:\.|\b))",
        re.UNICODE,
    )
    author_or_org_comma = re.compile(r"^[A-ZÀ-ÖØ-Þ][^,]{0,160},", re.UNICODE)
    entity_paren_year = re.compile(
        r"^[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ0-9&'`\-()./ ]+\(\s*(?:1[89]\d{2}|20\d{2})[a-z]?\s*\)",
        re.UNICODE
    )
    entity_comma_year = re.compile(
        r"^[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ&'`\-()./ ]+,\s*(?:1[89]\d{2}|20\d{2})[a-z]?\b",
        re.UNICODE
    )

    noise_line = re.compile(r"^(Available at|Accessed|\[Online\]|Online\.?)", re.I)

    def looks_like_author_start(line: str) -> bool:
        if personal_author.match(line) or vancouver_author.match(line):
            return True
        return bool(
            re.match(
                r"^(?:The\s+)?[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ0-9&'’`\-()./]+"
                r"(?:\s+[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ0-9&'’`\-()./]+){0,10}",
                line,
                flags=re.UNICODE,
            )
        )

    def looks_like_strong_start(line: str) -> bool:
        if not line:
            return False
        if noise_line.match(line):
            return False
        abbreviated = _ABBREVIATED_AUTHORS_RE.match(line)
        return bool(
            ((personal_author.match(line) or vancouver_author.match(line)) and year_any.search(line))
            or entity_paren_year.match(line)
            or (abbreviated and _ABBREVIATED_AUTHOR_YEAR_RE.match(line, abbreviated.end()))
        )

    def looks_like_weak_start(line: str) -> bool:
        if not line or noise_line.match(line):
            return False
        return bool(
            (author_or_org_comma.match(line) and year_any.search(line))
            or entity_comma_year.match(line)
        )

    def looks_complete(ref: str) -> bool:
        identifier_or_url = bool(
            extract_doi(ref)
            or extract_arxiv_id(ref)
            or extract_pmcid(ref)
            or re.search(r"\bPMID:\s*\d+\b", ref, flags=re.I)
            or extract_urls(ref)
            or re.search(r"\b(?:Accessed|Assessed)(?: date)?\b", ref, flags=re.I)
        )
        if identifier_or_url:
            return True
        if not year_any.search(ref):
            return False
        return bool(
            re.search(r"\bpp?\.\s*\d+", ref, flags=re.I)
            or re.search(r"\b\d+\s*[-–—]\s*\d+\b", ref)
            or re.search(r"\b\d+\s*\(\s*[A-Za-z0-9\-]+\s*\)", ref)
        )

    refs: list[str] = []
    current: list[str] = []
    blank_before = False

    for raw_line in raw_lines:
        stripped = raw_line.strip()
        if not stripped:
            blank_before = True
            continue

        standard_marker_match = LEADING_LIST_MARKER_RE.match(stripped)
        bare_marker_match = bare_numbered_marker.match(stripped)
        marker_match = standard_marker_match or bare_marker_match
        line = (
            stripped[bare_marker_match.end():].strip()
            if bare_marker_match
            else strip_leading_list_marker(stripped)
        )
        if not line:
            blank_before = True
            continue

        current_text = " ".join(current).strip()
        current_has_year = bool(year_any.search(current_text))
        explicit_start = bool(marker_match and looks_like_author_start(line))
        strong_start = looks_like_strong_start(line)
        weak_start = looks_like_weak_start(line)

        starts_new_reference = bool(
            current
            and (
                explicit_start
                or (strong_start and (current_has_year or blank_before))
                or (weak_start and blank_before and looks_complete(current_text))
                or (
                    looks_like_author_start(line)
                    and looks_complete(current_text)
                )
            )
        )

        if starts_new_reference:
            refs.append(current_text)
            current = [line]
        else:
            current.append(line)
        blank_before = False

    if current:
        refs.append(" ".join(current).strip())

    refs = [" ".join(r.split()) for r in refs if r.strip()]
    return refs

# =========================
# Scoring / Labels
# =========================

def compute_weighted_score(*, doi_explicit_ok, doi_derived_ok, author_ok, title_ok,
                           year_ok, journal_ok, vol_ok, issue_ok, pages_ok, shape_ok) -> int:
    score = 0
    if doi_explicit_ok: score += 4
    # A derived DOI is a metadata-discovery aid, not evidence supplied by the
    # student. Keep the flag for diagnostics but deliberately award no points.
    if author_ok:       score += 2
    if title_ok:        score += 2
    if year_ok:         score += 2
    if journal_ok:      score += 1
    if vol_ok:          score += 1
    if issue_ok:        score += 1
    if pages_ok:        score += 1
    if shape_ok:        score += 1
    return score


def collect_confirmed_metadata_conflicts(
    field_checks: dict[str, tuple[bool, bool, bool]],
) -> list[str]:
    """Return fields where both sides supplied a value and comparison failed.

    A missing student field or missing metadata field is deliberately not a
    contradiction. This keeps incomplete-but-genuine references out of the
    major-conflict rules and provides an extensible place for full-author-list
    comparisons later.
    """
    return [
        field
        for field, (submitted_present, metadata_present, matches) in field_checks.items()
        if submitted_present and metadata_present and not matches
    ]


def author_extraction_issue(ref: str, extracted: list[str]) -> str:
    """Detect visible author tokens missed by the supported parser styles."""
    prefix = re.split(r"[‘“\"]|\b(?:19|20)\d{2}\b", ref, maxsplit=1)[0]
    apparent = unicode_re.findall(
        r"(?:^|[,;]\s*|\band\s+|&\s+)([\p{Lu}][\p{L}\p{M}'’\-]+)"
        r"\s*[,.:]\s*(?=[\p{Lu}](?:[\p{Lu}.\s\-]*)(?:[,;()]|$))",
        prefix,
    )
    names = {normalize_author_name(name) for name in extracted}
    if any(normalize_author_name(name) not in names for name in apparent):
        return "incomplete author extraction: supplied author tokens were not parsed"
    return ""


def metadata_author_issue(authors: object) -> str:
    """Recognise professional descriptions misplaced in personal author records.

    Keep raw metadata intact; do not guess corrected family names or remove
    inconvenient authors. This is intentionally a bounded quality check.
    """
    for author in authors or []:
        if not isinstance(author, dict):
            continue
        given = str(author.get("given") or "")
        name = str(author.get("name") or "")
        if (author.get("family") and re.search(r"\b(?:professor|prof\.|dr\s+\w)\b", given, re.I)) or re.search(
            r"\bhead\s*,?\s*(?:of\s+)?(?:the\s+)?department\b", name, re.I
        ):
            return "unusable author metadata: professional description in an author field"
    return ""


def journal_comparison_issue(submitted: str, metadata: str, matches: bool) -> str:
    if matches or not submitted or not metadata:
        return ""
    # An abbreviation is uncertain only when its tokens can align with the
    # record in order. A different full journal name remains a contradiction.
    words = re.findall(r"[a-z]+", submitted.lower())
    trusted = re.findall(r"[a-z]+", metadata.lower())
    position = 0
    shortened = False
    for word in words:
        found = next((i for i in range(position, len(trusted)) if trusted[i].startswith(word)), None)
        if found is None:
            return ""
        shortened |= word != trusted[found]
        position = found + 1
    if len(words) >= 2 and shortened:
        return "journal abbreviation could not be verified"
    return ""


def comparison_evidence(submitted, metadata, matches: bool, *, issue="", source="") -> dict:
    if issue:
        status, reason = "unknown", issue
    elif matches:
        status, reason = "matched", "comparison matched"
    elif not submitted or not metadata:
        status = "unknown"
        reason = "submitted value not extracted or absent" if not submitted else "metadata unavailable"
    else:
        status, reason = "conflicting", "supplied value differs from the retrieved record"
    return {"status": status, "reason": reason, "submitted": submitted,
            "metadata": metadata, "source": source}


def classify_evidence(evidence, *, score, strong_identity_match, supplied_identifier,
                      lookup_issue="", doi_invalid=False, trusted_article_id=False):
    state = lambda name: evidence[name]["status"]
    conflicts = [name for name, value in evidence.items() if value["status"] == "conflicting"]
    publication = [name for name in conflicts if name in {"year", "journal", "volume", "issue", "pages"}]
    record_found = bool(evidence["title"]["metadata"])
    anchored = strong_identity_match or (supplied_identifier and record_found)

    if anchored and state("authors") == state("title") == "conflicting":
        return MAJOR_MISMATCH_LABEL, "identifier record conflicts with both the submitted author list and title", score
    if anchored and len(publication) >= 3:
        return MAJOR_MISMATCH_LABEL, "major metadata conflict: " + ", ".join(publication), score
    if anchored and len(publication) >= 2:
        return CITATION_DETAILS_LABEL, "multiple metadata conflicts: " + ", ".join(publication), score
    # Substantive contradictions stay visible even when another field is unknown.
    identity_conflicts = [name for name in conflicts if name in {"authors", "title", "journal", "year"}]
    if "identifier" in conflicts:
        return MAJOR_MISMATCH_LABEL, "supplied identifiers refer to different records", score
    if record_found and identity_conflicts:
        return CITATION_DETAILS_LABEL, ", ".join(
            ("author list conflicts" if name == "authors" else name + " mismatch")
            for name in identity_conflicts
        ), score

    material_unknown = [name for name in ("authors", "title", "year", "journal")
                        if state(name) == "unknown"]
    if "identifier" in evidence and state("identifier") == "unknown":
        material_unknown.append("identifier")
    # Omitted journal is supported on an identified DOI/PMID/PMC record, but
    # an unverified supplied journal must still be reviewed.
    if ((supplied_identifier or trusted_article_id) and state("title") == "matched"
            and not evidence["journal"]["submitted"]):
        material_unknown = [name for name in material_unknown if name != "journal"]
    if material_unknown or doi_invalid:
        reasons = [lookup_issue] if lookup_issue else []
        if doi_invalid:
            reasons.append("supplied DOI was not found; source identity requires review")
        reasons.extend(name + ": " + evidence[name]["reason"] for name in material_unknown)
        return UNVERIFIED_LABEL, "; ".join(reasons), score

    notes = [name + " differs; check citation details" for name in publication]
    if lookup_issue:
        notes.append(lookup_issue)
    return SUFFICIENT_MATCH_LABEL, "; ".join(notes), score


def score_result(
    year_ok, author_ok, journal_ok, *,
    doi_explicit_ok=False, doi_derived_ok=False,
    ref="", shape_ok=False, has_url=False, had_crossref_candidate=False,
    title_ok=False, vol_ok=False, issue_ok=False, pages_ok=False,
    doi_invalid=False, manual_review_web=False,
    metadata_conflicts=None, strong_identity_match=False,
    author_conflict=False, trusted_article_id=False,
    field_evidence=None, supplied_identifier=False, lookup_issue="",
):
    weighted_score = compute_weighted_score(
        doi_explicit_ok=doi_explicit_ok, doi_derived_ok=doi_derived_ok,
        author_ok=author_ok, title_ok=title_ok, year_ok=year_ok, journal_ok=journal_ok,
        vol_ok=vol_ok, issue_ok=issue_ok, pages_ok=pages_ok, shape_ok=shape_ok
    )

    if manual_review_web:
        return MANUAL_REVIEW_LABEL, "organisational/report/dataset-style web source with URL", weighted_score

    if field_evidence is not None:
        return classify_evidence(
            field_evidence, score=weighted_score, strong_identity_match=strong_identity_match,
            supplied_identifier=supplied_identifier, lookup_issue=lookup_issue,
            doi_invalid=doi_invalid, trusted_article_id=trusted_article_id,
        )

    if doi_invalid:
        minimally_ok = any([year_ok, author_ok, title_ok, journal_ok, vol_ok, issue_ok, pages_ok]) or shape_ok
        label = CITATION_DETAILS_LABEL if minimally_ok else MAJOR_MISMATCH_LABEL
        return label, "invalid DOI", weighted_score

    if doi_explicit_ok and author_conflict and (not title_ok):
        return (
            MAJOR_MISMATCH_LABEL,
            "DOI resolves but both the submitted author list and title mismatch "
            "(check whether the identifier belongs to this citation)",
            weighted_score
        )

    if doi_explicit_ok and author_conflict:
        return (
            CITATION_DETAILS_LABEL,
            "DOI resolves but the submitted author list conflicts with trusted metadata",
            weighted_score,
        )

    # Apply confirmed contradiction patterns before any rule based on the
    # positive score. The identity gate prevents a loose Crossref candidate
    # from making an unrelated student reference look falsified.
    conflicts = list(metadata_conflicts or [])
    # These rules apply when the DOI was discovered by the validator. A DOI
    # explicitly supplied by the student remains governed by the separate DOI
    # verification rules above/below; this avoids treating parser uncertainty
    # in optional fields as stronger evidence than a verified identifier.
    if (not doi_explicit_ok) and strong_identity_match and len(conflicts) >= 3:
        return (
            MAJOR_MISMATCH_LABEL,
            "major metadata conflict: title and author identify the work, but "
            + ", ".join(conflicts)
            + " contradict the trusted record",
            weighted_score,
        )

    if (not doi_explicit_ok) and strong_identity_match and len(conflicts) == 2:
        return (
            CITATION_DETAILS_LABEL,
            "multiple metadata conflicts: title and author identify the work, but "
            + " and ".join(conflicts)
            + " contradict the trusted record",
            weighted_score,
        )

    if doi_explicit_ok:
        id_match = title_ok
        biblio_one = any([year_ok, journal_ok, vol_ok, issue_ok, pages_ok])
        if id_match and biblio_one:
            return SUFFICIENT_MATCH_LABEL, "", weighted_score

    # A discovered DOI or PubMed/PMC identifier can populate the comparison
    # flags, but the reference must pass the ordinary metadata rule to be
    # marked Real. When the submitted reference genuinely omits the journal,
    # a strong title match can stand in for it; a supplied-but-wrong journal
    # must still fail this gate.
    journal_or_missing_journal_title_ok = bool(
        journal_ok or (trusted_article_id and (not extract_journal(ref)) and title_ok)
    )
    if (
        (not doi_explicit_ok)
        and year_ok
        and author_ok
        and journal_or_missing_journal_title_ok
    ):
        return SUFFICIENT_MATCH_LABEL, "", weighted_score

    reasons = []
    if not doi_explicit_ok: reasons.append("no DOI supplied")
    if not author_ok: reasons.append("author mismatch")
    if not title_ok: reasons.append("title mismatch")
    if not year_ok: reasons.append("year mismatch")
    if not journal_ok: reasons.append("journal mismatch")
    if not vol_ok: reasons.append("volume mismatch")
    if not issue_ok: reasons.append("issue mismatch")
    if not pages_ok: reasons.append("pages mismatch")

    if weighted_score >= 4:
        return CITATION_DETAILS_LABEL, ", ".join(reasons), weighted_score

    title_len = len(extract_title(ref) or "")
    has_author_token = bool(extract_first_author(ref))
    if (not has_url) and (not had_crossref_candidate):
        if shape_ok and has_author_token and title_len >= 25:
            return CITATION_DETAILS_LABEL, ", ".join(reasons) or "unverifiable but well-formed", weighted_score
        else:
            return MAJOR_MISMATCH_LABEL, ", ".join(reasons) or "failed most checks", weighted_score
    else:
        if shape_ok and has_author_token and title_len >= 35:
            return CITATION_DETAILS_LABEL, ", ".join(reasons), weighted_score
        return MAJOR_MISMATCH_LABEL, ", ".join(reasons) or "failed most checks", weighted_score

# =========================
# Async API Calls
# =========================

async def fetch_pubmed_efetch_xml(client, pmid_val: str):
    url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
    params = {"db": "pubmed", "id": pmid_val, "retmode": "xml"}
    return await get_with_backoff(client, url, params=params, timeout=20)

def parse_pubmed_pubtypes(xml_text: str) -> list[str]:
    if not xml_text:
        return []
    try:
        root = ET.fromstring(xml_text)
        out = []
        for pt in root.findall(".//PublicationTypeList/PublicationType"):
            if pt.text:
                out.append(pt.text.strip())
        return out
    except Exception:
        return []

def parse_pubmed_author_list(xml_text: str) -> tuple[list[dict], bool]:
    """Return the ordered PubMed byline and its declared completeness."""
    try:
        author_list = ET.fromstring(xml_text).find(".//MedlineCitation/Article/AuthorList")
    except ET.ParseError:
        return [], False
    if author_list is None:
        return [], False
    authors = [
        {"last": author.findtext("LastName"), "name": author.findtext("CollectiveName")}
        for author in author_list.findall("Author")
    ]
    return authors, author_list.get("CompleteYN") == "Y"


async def get_with_backoff(client, url, **kwargs):
    last = None
    for attempt in range(3):
        resp = await client.get(url, **kwargs)
        last = resp
        if resp.status_code in (429, 503):
            await asyncio.sleep(2 ** attempt)
            continue
        return resp
    return last

async def fetch_crossref_doi(client, doi_val):
    doi_val = doi_val.rstrip(".,;:)")
    safe_doi = urllib.parse.quote(doi_val)
    url = f"https://api.crossref.org/works/{safe_doi}"
    return await get_with_backoff(client, url, timeout=20)

async def fetch_pubmed(client, pmid_val):
    url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
    params = {"db": "pubmed", "id": pmid_val, "retmode": "json"}
    return await get_with_backoff(client, url, params=params, timeout=20)

async def fetch_pmc(client, pmcid_val):
    pmcid_num = re.sub(r"^PMC", "", pmcid_val, flags=re.I)
    url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
    params = {"db": "pmc", "id": pmcid_num, "retmode": "json"}
    return await get_with_backoff(client, url, params=params, timeout=20)

async def fetch_crossref_bib(client, ref_text):
    url = "https://api.crossref.org/works"
    params = {"query.bibliographic": ref_text, "rows": 5}
    return await get_with_backoff(client, url, params=params, timeout=20)

async def fetch_crossref_fielded(client, *, title, author_surname, container_title):
    url = "https://api.crossref.org/works"
    params = {
        "query.title": title or "",
        "query.author": author_surname or "",
        "query.container-title": container_title or "",
        "rows": 5
    }
    return await get_with_backoff(client, url, params=params, timeout=20)

async def check_doi_org_head(client, doi_val: str) -> bool | None:
    url = f"https://doi.org/{doi_val.rstrip('.,;:)')}"
    try:
        resp = await client.head(url, timeout=15, follow_redirects=False)
        if resp.status_code in (200, 301, 302, 303, 307, 308):
            return True
        return False if resp.status_code == 404 else None
    except Exception:
        return None

# =========================
# Strict Crossref chooser
# =========================

def choose_best_crossref_item(
    ref,
    items,
    first_author,
    year,
    ref_journal,
    title,
    submitted_authors=None,
    submitted_uses_et_al=False,
):
    def get_year(it):
        for path in (("issued", "date-parts"), ("published-print", "date-parts"), ("created", "date-parts")):
            obj = it
            for key in path:
                obj = obj.get(key, {})
            try:
                y = obj[0][0]
                if isinstance(y, int):
                    return y
            except Exception:
                pass
        return None

    def get_title(it):
        if "title" in it and it["title"]:
            return it["title"][0]
        return ""

    best = None
    best_score = -1
    reason = "no acceptable match"

    y_ref, _ = parse_year_token(year)

    if y_ref is not None and y_ref <= 1990:
        tol = 1
        title_threshold = 0.80
    else:
        tol = 2
        title_threshold = 0.75

    for it in items[:5]:
        it_title = get_title(it)
        it_year = get_year(it)
        it_jnl = (it.get("container-title") or [""])[0]
        fams = metadata_author_surnames(it.get("author", []), preserve_positions=submitted_uses_et_al)

        title_sim = similar(title, it_title) if (title and it_title) else 0.0
        year_ok = bool(y_ref is not None and it_year is not None and abs(it_year - y_ref) <= tol)
        if submitted_authors:
            auth_ok = compare_author_lists(
                submitted_authors,
                fams,
                uses_et_al=submitted_uses_et_al,
            )["ok"]
        else:
            auth_ok = bool(first_author and any(surname_match(first_author, f) for f in fams))
        jnl_ok = journals_match(ref_journal, it_jnl)

        passes = (title_sim >= title_threshold and year_ok) or (auth_ok and year_ok)
        score = (title_sim * 0.7) + (0.2 if auth_ok else 0) + (0.1 if jnl_ok else 0)

        if passes and score > best_score:
            best, best_score = it, score
            reason = f"title={title_sim:.2f}, year_ok={year_ok}, auth_ok={auth_ok}, jnl_ok={jnl_ok}, tol={tol}"

    return best, reason

# =========================
# Validation
# =========================
ARXIV_ID_PATTERN = r"(?:\d{4}\.\d{4,5}|[a-z][a-z.\-]+/\d{7})(?:v[1-9]\d*)?"
_ARXIV_GATE = threading.Lock()
_ARXIV_LAST_REQUEST = 0.0
_ARXIV_CACHE = {}


def extract_arxiv_id(ref: str) -> str:
    text = urllib.parse.unquote(html.unescape(ref or ""))
    match = re.search(
        r"(?:\barxiv\s*[:.]\s*|https?://(?:www\.|export\.)?arxiv\.org/(?:abs|pdf|html)/)"
        r"(" + ARXIV_ID_PATTERN + r")(?![\w/])", text, re.I)
    return match.group(1).lower() if match else ""


def extract_ads_id(ref: str) -> str:
    match = re.search(r"https?://(?:ui\.)?adsabs\.harvard\.edu/abs/([^\s?#]+)", ref or "", re.I)
    if not match:
        return ""
    value = urllib.parse.unquote(match.group(1)).rstrip(".,;)")
    for suffix in ("/abstract", "/references", "/citations", "/exportcitation"):
        if value.endswith(suffix):
            value = value[:-len(suffix)]
    return value


def arxiv_author_surname(name: str) -> str:
    """Keep collective names; infer family names only from structured name text."""
    name = " ".join(name.split())
    if re.search(r"\b(collaboration|consortium|team|group)\b", name, re.I):
        return name
    if "," in name:
        return name.split(",", 1)[0].strip()
    words = name.split()
    if not words:
        return ""
    start = len(words) - 1
    while start > 0 and words[start - 1].lower() in {"de", "del", "di", "van", "von", "der", "den", "la", "le", "da", "dos"}:
        start -= 1
    return " ".join(words[start:])


def parse_arxiv_feed(xml: str) -> list[dict]:
    ns = {"a": "http://www.w3.org/2005/Atom"}
    records = []
    for entry in ET.fromstring(xml).findall("a:entry", ns):
        identifier = extract_arxiv_id(entry.findtext("a:id", "", ns))
        if not identifier:
            continue  # API error entries are not bibliographic records.
        names = [a.findtext("a:name", "", ns) for a in entry.findall("a:author", ns)]
        dates = [entry.findtext("a:published", "", ns)[:4], entry.findtext("a:updated", "", ns)[:4]]
        records.append({
            "id": identifier, "source": "arXiv", "type": "preprint",
            "title": " ".join(entry.findtext("a:title", "", ns).split()),
            "authors": [arxiv_author_surname(name) for name in names], "author_names": names,
            "years": list(dict.fromkeys(y for y in dates if y)), "journal": "arXiv",
            "doi": "10.48550/arXiv." + re.sub(r"v\d+$", "", identifier),
            "url": "https://arxiv.org/abs/" + identifier,
        })
    return records


async def fetch_arxiv_records(client, *, identifier="", title="") -> tuple[list[dict], str]:
    """Cache successful metadata for 24 hours; space API requests across sessions."""
    global _ARXIV_LAST_REQUEST
    key = identifier or title
    cached = _ARXIV_CACHE.get(key)
    if cached and time.monotonic() - cached[0] < 86400:
        return cached[1], ""
    while not _ARXIV_GATE.acquire(blocking=False):
        await asyncio.sleep(0.1)
    try:
        cached = _ARXIV_CACHE.get(key)
        if cached and time.monotonic() - cached[0] < 86400:
            return cached[1], ""
        await asyncio.sleep(max(0, 3.1 - (time.monotonic() - _ARXIV_LAST_REQUEST)))
        _ARXIV_LAST_REQUEST = time.monotonic()
        params = {"id_list": identifier} if identifier else {
            "search_query": 'ti:"' + re.sub(r'["\\]', ' ', title) + '"', "max_results": 5}
        response = await client.get("https://export.arxiv.org/api/query", params=params,
                                    headers={"Accept": "application/atom+xml"}, timeout=25)
        if response.status_code != 200:
            return [], f"arXiv lookup unavailable: HTTP {response.status_code}"
        records = parse_arxiv_feed(response.text)
        if records:
            if len(_ARXIV_CACHE) >= 256:
                _ARXIV_CACHE.pop(next(iter(_ARXIV_CACHE)))
            _ARXIV_CACHE[key] = (time.monotonic(), records)
        return records, "" if records else "arXiv returned no matching record"
    except Exception as exc:
        return [], f"arXiv lookup unavailable: {type(exc).__name__}"
    finally:
        _ARXIV_GATE.release()


async def fetch_arxiv_datacite(client, identifier: str) -> tuple[dict | None, str]:
    # DataCite records describe the latest version only. Never substitute them
    # for a version-specific arXiv request.
    if re.search(r"v\d+$", identifier):
        return None, "version-specific arXiv metadata unavailable"
    doi = "10.48550/arXiv." + identifier
    try:
        response = await client.get("https://api.datacite.org/dois/" + doi, timeout=25)
        if response.status_code != 200:
            return None, f"DataCite lookup unavailable: HTTP {response.status_code}"
        data = response.json().get("data", {}).get("attributes", {})
        if str(data.get("doi", "")).casefold() != doi.casefold():
            return None, "DataCite returned a different identifier"
        names = data.get("creators", [])
        return {
            "id": identifier, "source": "DataCite (arXiv)", "type": "preprint",
            "title": (data.get("titles") or [{}])[0].get("title", ""),
            "authors": [a.get("familyName") or arxiv_author_surname(a.get("name", "")) for a in names],
            "years": [str(data.get("publicationYear") or "")], "journal": "arXiv",
            "doi": doi, "url": "https://arxiv.org/abs/" + identifier,
        }, ""
    except Exception as exc:
        return None, f"DataCite lookup unavailable: {type(exc).__name__}"


def select_physics_record(records, identifier, title, authors, uses_et_al):
    if identifier:
        for record in records:
            candidate = record["id"]
            if candidate == identifier or (not re.search(r"v\d+$", identifier)
                    and re.sub(r"v\d+$", "", candidate) == identifier):
                return record
        return None
    candidates = []
    for record in records:
        comparison = compare_author_lists(authors, record["authors"], uses_et_al=uses_et_al)
        if title_similarity(title, record["title"]) >= 0.9 and comparison["ok"]:
            candidates.append(record)
    return candidates[0] if len(candidates) == 1 else None


async def fetch_ads_record(client, *, token, identifier="", doi="", title="", authors=None,
                           uses_et_al=False) -> tuple[dict | None, str]:
    if not token:
        return None, "NASA ADS is not configured (ADS_API_TOKEN required)"
    def quoted(value):
        return '"' + re.sub(r'([+\-!(){}\[\]^"~*?:\\/])', r'\\\1', value) + '"'
    query = ("identifier:" + quoted(identifier) if identifier else "doi:" + quoted(doi) if doi else
             "title:" + quoted(title) + (" AND author:" + quoted(authors[0]) if authors else ""))
    try:
        response = await client.get("https://api.adsabs.harvard.edu/v1/search/query",
            params={"q": query, "fl": "bibcode,identifier,doi,title,author,year,pub,volume,issue,page,doctype", "rows": 5},
            headers={"Authorization": "Bearer " + token, "Accept": "application/json"}, timeout=25)
        if response.status_code != 200:
            return None, f"NASA ADS lookup unavailable: HTTP {response.status_code}"
        candidates = []
        for doc in response.json().get("response", {}).get("docs", []):
            identifiers = [str(x).casefold() for x in doc.get("identifier", []) + doc.get("doi", []) + [doc.get("bibcode", "")]]
            if (identifier or doi) and (identifier or doi).casefold() not in identifiers:
                continue
            record = {"id": doc.get("bibcode", ""), "source": "NASA ADS", "type": doc.get("doctype", "article"),
                "title": (doc.get("title") or [""])[0],
                "authors": [arxiv_author_surname(name) for name in doc.get("author", [])],
                "years": [str(doc.get("year", ""))], "journal": doc.get("pub", ""),
                "doi": doi or (doc.get("doi") or [""])[0], "dois": doc.get("doi", []), "volume": str(doc.get("volume", "")),
                "issue": str(doc.get("issue", "")), "pages": "-".join(doc.get("page", [])),
                "url": "https://ui.adsabs.harvard.edu/abs/" + doc.get("bibcode", "") + "/abstract"}
            if identifier or doi or select_physics_record([record], "", title, authors or [], uses_et_al):
                candidates.append(record)
        return (candidates[0], "") if len(candidates) == 1 else (None, "NASA ADS returned no unique matching record")
    except Exception as exc:
        # Exception messages may include request headers; report only the type.
        return None, f"NASA ADS lookup unavailable: {type(exc).__name__}"


async def validate_single_ref(client, ref, debug_mode=False, check_reviews: bool = False, *, ads_token=None):
    is_review = False
    review_source = ""
    review_notes = ""

    original_ref = ref or ""
    ref = normalise_broken_url_spacing(strip_leading_list_marker(original_ref))

    ref_clean = clean_ref(ref)
    submitted_authors = extract_author_surnames(ref_clean)
    submitted_uses_et_al = reference_uses_et_al(ref_clean)
    first_author = submitted_authors[0] if submitted_authors else ""
    year = extract_year(ref_clean)
    year_value, _ = parse_year_token(year)
    ref_journal = extract_journal(ref_clean).lower()
    title = extract_title(ref_clean)
    arxiv_id = extract_arxiv_id(ref)
    ads_id = extract_ads_id(ref)
    arxiv_reference = bool(arxiv_id or re.search(r"\barxiv\b", ref_journal, re.I))
    physics_route = bool(arxiv_reference or ads_id)
    physics_record = None
    ads_token = ads_token if ads_token is not None else os.environ.get("ADS_API_TOKEN", "")
    doi_val = extract_doi(ref)
    pmid_val = extract_pmid(ref)
    pmcid_val = extract_pmcid(ref)
    shape_ok = has_bibliographic_shape(ref_clean)

    domains = extract_domains(ref)
    urls = extract_urls(ref)
    source_url = urls[0] if urls else ""
    primary_domain = domains[0] if domains else ""
    domains_joined = ", ".join(domains)
    ai_url_flag = has_chatgpt_utm_source(ref)
    ai_url_notes = AI_URL_NOTE if ai_url_flag else ""

    trusted_web = bool(primary_domain and domain_is_trusted(primary_domain))
    manual_review_web = looks_like_org_web_source(ref, primary_domain=primary_domain)

    ref_vol, ref_issue, ref_pages, ref_pstart, ref_pend = extract_vol_issue_pages(ref_clean)

    crossref_doi = crossref_journal = crossref_year = ""
    pubmed_id = pubmed_journal = pubmed_year = ""
    metadata_title = ""
    cr_vol = cr_issue = cr_pages = ""
    title_similarity_score = 0.0
    title_match_confidence = 0.0
    title_match_method = "no metadata title"

    raw_metadata_authors = []
    pubmed_author_pmid = ""
    pubmed_author_xml = ""
    metadata_authors = []
    lookup_issue = ""
    author_parse_issue = author_extraction_issue(ref_clean, submitted_authors)
    author_comparison = compare_author_lists(
        submitted_authors,
        metadata_authors,
        uses_et_al=submitted_uses_et_al,
    )

    doi_ok = year_ok = author_ok = journal_ok = False
    title_ok = False
    vol_ok = issue_ok = pages_ok = False

    doi_source = ""
    had_crossref_candidate = False
    doi_explicit_ok = False
    doi_derived_ok = False
    doi_invalid = False

    if not doi_val and urls:
        for u in urls:
            cand = infer_doi_from_url_candidate(u)
            if cand:
                doi_val = cand
                doi_source = "heuristic"
                break

    scholarly_like = looks_scholarly_like(ref_clean)

    if physics_route:
        manual_review_web = False
    if manual_review_web:
        return {
            "Reference": original_ref,
            "Validator Version": VALIDATOR_VERSION,
            "Validator SHA256": VALIDATOR_SHA256,
            "Extracted DOI": "",
            "DOI Source": "",
            "Crossref DOI": "",
            "Crossref Journal": "",
            "Crossref Year": "",
            "PubMed ID": "",
            "PubMed Journal": "",
            "PubMed Year": "",
            "Score": 0,
            "Source URL": source_url,
            "doi_ok": False,
            "year_ok": bool(year),
            "author_ok": bool(first_author),
            **author_comparison_fields(
                submitted_authors,
                metadata_authors,
                uses_et_al=submitted_uses_et_al,
                comparison=author_comparison,
            ),
            "journal_ok": False,
            "Validation Result": MANUAL_REVIEW_LABEL,
            "Raw Result": MANUAL_REVIEW_LABEL,
            "Notes": "URL detected; organisational/report/dataset-style source; manual review recommended",
            "AI URL flag": ai_url_flag,
            "AL notes": ai_url_notes,
            "Domain": primary_domain,
            "Domains": domains_joined,
            "doi_explicit_ok": False,
            "doi_derived_ok": False,
            "Is Review": False,
            "Review Source": "",
            "Review Notes": "",
        }

    if not physics_route and not (doi_val or pmid_val or pmcid_val) and primary_domain and not scholarly_like:
        label = "📄 Web Source (trusted)" if trusted_web else "📄 Web Source"
        return {
            "Reference": original_ref,
            "Validator Version": VALIDATOR_VERSION,
            "Validator SHA256": VALIDATOR_SHA256,
            "Extracted DOI": "",
            "DOI Source": "",
            "Crossref DOI": "",
            "Crossref Journal": "",
            "Crossref Year": "",
            "PubMed ID": "",
            "PubMed Journal": "",
            "PubMed Year": "",
            "Score": 0,
            "Source URL": source_url,
            "doi_ok": False,
            "year_ok": bool(year),
            "author_ok": bool(first_author),
            **author_comparison_fields(
                submitted_authors,
                metadata_authors,
                uses_et_al=submitted_uses_et_al,
                comparison=author_comparison,
            ),
            "journal_ok": False,
            "Validation Result": label,
            "Raw Result": label,
            "Notes": "URL detected; treated as non-academic web source",
            "AI URL flag": ai_url_flag,
            "AL notes": ai_url_notes,
            "Domain": primary_domain,
            "Domains": domains_joined,
            "doi_explicit_ok": False,
            "doi_derived_ok": False,
            "Is Review": False,
            "Review Source": "",
            "Review Notes": "",
        }


    try:
        if arxiv_reference:
            records, lookup_issue = await fetch_arxiv_records(client, identifier=arxiv_id, title=title)
            physics_record = select_physics_record(records, arxiv_id, title, submitted_authors, submitted_uses_et_al)
            if not physics_record and arxiv_id:
                physics_record, fallback_issue = await fetch_arxiv_datacite(client, arxiv_id)
                lookup_issue = "" if physics_record else "; ".join(filter(None, [lookup_issue, fallback_issue]))
            if not physics_record and not lookup_issue:
                lookup_issue = "arXiv returned no unique matching record"
        elif ads_id:
            physics_record, lookup_issue = await fetch_ads_record(client, token=ads_token, identifier=ads_id)
        elif doi_val:
            resp = await fetch_crossref_doi(client, doi_val)
            doi_org_ok = await check_doi_org_head(client, doi_val)

            item = {}
            it_title = ""

            if resp.status_code == 200:
                item = resp.json().get("message", {}) or {}
                crossref_doi = doi_val.rstrip(".,;:)")
                crossref_journal = (item.get("container-title") or [""])[0]
                cr_year = (
                    item.get("issued", {}).get("date-parts", [[None]])[0][0]
                    or item.get("created", {}).get("date-parts", [[None]])[0][0]
                )
                crossref_year = str(cr_year or "")
                raw_metadata_authors = item.get("author", [])
                it_title = (item.get("title") or [""])[0]
                metadata_title = it_title

            doi_ok = (resp.status_code == 200)

            if check_reviews:
                if not is_review:
                    if infer_review_from_title(it_title) or infer_review_from_title(title):
                        is_review = True
                        review_source = "Crossref/title heuristic"
                        review_notes = "title pattern matched"

                if not is_review:
                    pmid_via_doi = ""
                    try:
                        es = await fetch_pubmed_esearch_by_doi(client, doi_val.rstrip(".,;:)"))
                        if es and es.status_code == 200:
                            pmid_via_doi = parse_esearch_first_pmid(es.json())
                    except Exception:
                        pmid_via_doi = ""

                    if pmid_via_doi:
                        resp_xml = await fetch_pubmed_efetch_xml(client, pmid_via_doi)
                        if resp_xml.status_code == 200:
                            pubtypes = parse_pubmed_pubtypes(resp_xml.text)
                            rflag, rnote = classify_review_from_pubtypes(pubtypes)
                            if rflag:
                                is_review = True
                                review_source = "PubMed publication types (via DOI)"
                                review_notes = rnote + (f"; pubtypes={pubtypes[:6]}" if pubtypes else "")

            resolved_identifier = bool(doi_ok and doi_org_ok)
            if doi_source == "heuristic":
                doi_derived_ok = resolved_identifier
                doi_explicit_ok = False
            else:
                doi_explicit_ok = resolved_identifier
            doi_invalid = bool(
                doi_source != "heuristic" and resp.status_code == 404 and doi_org_ok is False
            )

            if item:
                if year_value is not None and crossref_year.isdigit():
                    y_cr = int(crossref_year)
                    tol = 1 if year_value <= 1990 else 2
                    year_ok = abs(y_cr - year_value) <= tol

                journal_ok = journals_match(ref_journal, crossref_journal)
                title_threshold = 0.78 if (year_value is not None and year_value <= 1990) else 0.75
                title_ok, title_similarity_score, title_match_method, title_match_confidence = evaluate_title_match(
                    title,
                    it_title,
                    ref_clean,
                    similarity_threshold=title_threshold,
                )

                cr_vol = str(item.get("volume") or "").strip()
                cr_issue = str(item.get("issue") or (item.get("journal-issue", {}) or {}).get("issue") or "").strip()
                cr_pages = str(item.get("page") or "").strip()
                vol_ok = bool(ref_vol and cr_vol and ref_vol == cr_vol)
                issue_ok = bool(ref_issue and cr_issue and ref_issue == cr_issue)
                pages_ok = pages_match(ref_pstart, ref_pend, cr_pages)

            if doi_source != "heuristic":
                doi_source = "explicit"

        elif pmid_val:
            resp = await fetch_pubmed(client, pmid_val)
            if resp.status_code == 200:
                summary = resp.json().get("result", {}).get(pmid_val, {})
                pubmed_id = pmid_val
                pubmed_author_pmid = pmid_val
                pubmed_journal = summary.get("fulljournalname", "")
                pubmed_year = summary.get("pubdate", "")
                metadata_title = str(summary.get("title") or "")
                cr_vol = str(summary.get("volume") or "").strip()
                cr_issue = str(summary.get("issue") or "").strip()
                cr_pages = str(summary.get("pages") or summary.get("elocationid") or "").strip()
                m_year = re.search(r"\b(1[89]\d{2}|20\d{2})\b", str(pubmed_year))
                year_ok = bool(year_value is not None and m_year and year_value == int(m_year.group(1)))

                raw_metadata_authors = summary.get("authors", [])
                journal_ok = journals_match(ref_journal, pubmed_journal)
                title_ok, title_similarity_score, title_match_method, title_match_confidence = evaluate_title_match(
                    title,
                    metadata_title,
                    ref_clean,
                )
                vol_ok = bool(ref_vol and cr_vol and ref_vol == cr_vol)
                issue_ok = bool(ref_issue and cr_issue and ref_issue == cr_issue)
                pages_ok = pages_match(ref_pstart, ref_pend, cr_pages)
                if check_reviews:
                    resp_xml = await fetch_pubmed_efetch_xml(client, pmid_val)
                    if resp_xml.status_code == 200:
                        pubmed_author_xml = resp_xml.text
                        pubtypes = parse_pubmed_pubtypes(pubmed_author_xml)
                        rflag, rnote = classify_review_from_pubtypes(pubtypes)
                        is_review = bool(rflag)
                        review_source = "PubMed publication types"
                        review_notes = rnote + (f"; pubtypes={pubtypes[:6]}" if pubtypes else "")

        elif pmcid_val:
            pmid_from_pmc = ""
            resp = await fetch_pmc(client, pmcid_val)
            if resp.status_code == 200:
                data = resp.json().get("result", {})
                uids = data.get("uids", [])
                uid_key = uids[0] if uids else None
                summary = data.get(uid_key or "", {})

                pubmed_journal = summary.get("fulljournalname") or summary.get("source") or ""
                pubmed_year = str(summary.get("pubdate") or summary.get("epubdate") or summary.get("sortpubdate") or "")
                metadata_title = str(summary.get("title") or "")
                cr_vol = str(summary.get("volume") or "").strip()
                cr_issue = str(summary.get("issue") or "").strip()
                cr_pages = str(summary.get("pages") or summary.get("elocationid") or "").strip()
                m_year = re.search(r"\b(1[89]\d{2}|20\d{2})\b", pubmed_year)
                year_ok = bool(year_value is not None and m_year and year_value == int(m_year.group(1)))

                raw_metadata_authors = summary.get("authors") or []
                journal_ok = journals_match(ref_journal, pubmed_journal)
                title_ok, title_similarity_score, title_match_method, title_match_confidence = evaluate_title_match(
                    title,
                    metadata_title,
                    ref_clean,
                )
                vol_ok = bool(ref_vol and cr_vol and ref_vol == cr_vol)
                issue_ok = bool(ref_issue and cr_issue and ref_issue == cr_issue)
                pages_ok = pages_match(ref_pstart, ref_pend, cr_pages)
                pubmed_id = pmcid_val

                articleids = summary.get("articleids") or []
                for a in articleids:
                    if isinstance(a, dict) and str(a.get("idtype", "")).lower() == "pmid":
                        pmid_from_pmc = str(a.get("value", "")).strip()
                        pubmed_author_pmid = pmid_from_pmc
                        break

            if check_reviews:
                if pmid_from_pmc:
                    resp_xml = await fetch_pubmed_efetch_xml(client, pmid_from_pmc)
                    if resp_xml.status_code == 200:
                        pubmed_author_xml = resp_xml.text
                        pubtypes = parse_pubmed_pubtypes(pubmed_author_xml)
                        rflag, rnote = classify_review_from_pubtypes(pubtypes)
                        is_review = bool(rflag)
                        review_source = "PubMed publication types (via PMCID)"
                        review_notes = rnote + (f"; pubtypes={pubtypes[:6]}" if pubtypes else "")
                else:
                    if not is_review and infer_review_from_title(title):
                        is_review = True
                        review_source = "Title heuristic (no PMID found)"
                        review_notes = "title pattern matched"

        else:
            resp = await fetch_crossref_bib(client, ref_clean)
            match_reason = "no query made"
            first_pass_item = None

            if resp.status_code == 200:
                items = resp.json().get("message", {}).get("items", [])
                if items:
                    had_crossref_candidate = True
                    first_pass_item, why = choose_best_crossref_item(
                        ref_clean,
                        items,
                        first_author,
                        year,
                        ref_journal,
                        title,
                        submitted_authors=submitted_authors,
                        submitted_uses_et_al=submitted_uses_et_al,
                    )
                    if first_pass_item:
                        item = first_pass_item
                        crossref_doi = item.get("DOI", "") or ""
                        crossref_journal = (item.get("container-title") or [""])[0]
                        iss = item.get("issued", {}).get("date-parts", [[None]])[0][0]
                        crossref_year = str(iss or "")
                        raw_metadata_authors = item.get("author", [])
                        it_title = (item.get("title") or [""])[0]
                        metadata_title = it_title

                        if check_reviews and (not is_review):
                            if infer_review_from_title(it_title) or infer_review_from_title(title):
                                is_review = True
                                review_source = "Crossref/title heuristic"
                                review_notes = "title pattern matched"

                        doi_org_ok = False
                        if crossref_doi:
                            doi_org_ok = await check_doi_org_head(client, crossref_doi)

                        doi_ok = bool(crossref_doi)
                        doi_derived_ok = bool(crossref_doi and doi_org_ok)
                        doi_source = "derived" if crossref_doi and doi_source != "heuristic" else (doi_source or "")

                        if year_value is not None and crossref_year.isdigit():
                            y_cr = int(crossref_year)
                            year_ok = abs(y_cr - year_value) <= (1 if year_value <= 1990 else 2)
                        journal_ok = journals_match(ref_journal, crossref_journal)
                        title_threshold = 0.78 if (year_value is not None and year_value <= 1990) else 0.75
                        title_ok, title_similarity_score, title_match_method, title_match_confidence = evaluate_title_match(
                            title,
                            it_title,
                            ref_clean,
                            similarity_threshold=title_threshold,
                        )

                        cr_vol = str(item.get("volume") or "").strip()
                        cr_issue = str(item.get("issue") or (item.get("journal-issue", {}) or {}).get("issue") or "").strip()
                        cr_pages = str(item.get("page") or "").strip()
                        vol_ok = bool(ref_vol and cr_vol and ref_vol == cr_vol)
                        issue_ok = bool(ref_issue and cr_issue and ref_issue == cr_issue)
                        pages_ok = pages_match(ref_pstart, ref_pend, cr_pages)

                        match_reason = f"accepted: {why}"
                    else:
                        match_reason = "no acceptable Crossref match (rejected loose hits)"
                else:
                    match_reason = "no Crossref items"
            else:
                match_reason = f"Crossref HTTP {resp.status_code}"

            if not first_pass_item:
                resp2 = await fetch_crossref_fielded(
                    client,
                    title=title,
                    author_surname=(first_author.split()[0] if first_author else ""),
                    container_title=ref_journal
                )
                if resp2.status_code == 200:
                    items2 = resp2.json().get("message", {}).get("items", [])
                    if items2:
                        had_crossref_candidate = True
                        item2, why2 = choose_best_crossref_item(
                            ref_clean,
                            items2,
                            first_author,
                            year,
                            ref_journal,
                            title,
                            submitted_authors=submitted_authors,
                            submitted_uses_et_al=submitted_uses_et_al,
                        )
                        if item2:
                            item = item2
                            crossref_doi = item.get("DOI", "") or ""
                            crossref_journal = (item.get("container-title") or [""])[0]
                            iss = item.get("issued", {}).get("date-parts", [[None]])[0][0]
                            crossref_year = str(iss or "")
                            raw_metadata_authors = item.get("author", [])
                            it_title = (item.get("title") or [""])[0]
                            metadata_title = it_title

                            if check_reviews and (not is_review) and (infer_review_from_title(it_title) or infer_review_from_title(title)):
                                is_review = True
                                review_source = "Crossref/title heuristic"
                                review_notes = "title pattern matched"

                            doi_org_ok = False
                            if crossref_doi:
                                doi_org_ok = await check_doi_org_head(client, crossref_doi)

                            doi_ok = bool(crossref_doi)
                            doi_derived_ok = bool(crossref_doi and doi_org_ok)
                            doi_source = "derived" if crossref_doi and doi_source != "heuristic" else (doi_source or "")

                            if year_value is not None and crossref_year.isdigit():
                                y_cr = int(crossref_year)
                                year_ok = abs(y_cr - year_value) <= (1 if year_value <= 1990 else 2)
                            journal_ok = journals_match(ref_journal, crossref_journal)
                            title_threshold = 0.78 if (year_value is not None and year_value <= 1990) else 0.75
                            title_ok, title_similarity_score, title_match_method, title_match_confidence = evaluate_title_match(
                                title,
                                it_title,
                                ref_clean,
                                similarity_threshold=title_threshold,
                            )

                            cr_vol = str(item.get("volume") or "").strip()
                            cr_issue = str(item.get("issue") or (item.get("journal-issue", {}) or {}).get("issue") or "").strip()
                            cr_pages = str(item.get("page") or "").strip()
                            vol_ok = bool(ref_vol and cr_vol and ref_vol == cr_vol)
                            issue_ok = bool(ref_issue and cr_issue and ref_issue == cr_issue)
                            pages_ok = pages_match(ref_pstart, ref_pend, cr_pages)

                            match_reason = f"accepted (fielded): {why2}"
                        else:
                            match_reason = "fielded search: no acceptable Crossref match"

    except Exception as e:
        # Keep any established comparisons; an optional lookup failure must not
        # erase a substantive contradiction or turn a journal article into Web.
        lookup_issue = f"lookup unavailable: {type(e).__name__}"

    # ADS is an additional discovery source after an unsuccessful existing
    # lookup. A retrieved contradictory record is never replaced by a search hit.
    if not physics_route and not metadata_title and ads_token and title and not (pmid_val or pmcid_val):
        physics_record, ads_issue = await fetch_ads_record(client, token=ads_token,
            doi=doi_val, title=title, authors=submitted_authors, uses_et_al=submitted_uses_et_al)
        if physics_record:
            lookup_issue = ""
        elif ads_issue:
            lookup_issue = "; ".join(filter(None, [lookup_issue, ads_issue]))

    if physics_record:
        if doi_val and doi_val.casefold() in [value.casefold() for value in physics_record.get("dois", [])]:
            physics_record = dict(physics_record, doi=doi_val)
        metadata_title = physics_record["title"]
        raw_metadata_authors = physics_record["authors"]
        title_ok, title_similarity_score, title_match_method, title_match_confidence = evaluate_title_match(
            title, metadata_title, ref_clean)
        year_ok = str(year_value) in physics_record["years"]
        journal_ok = journals_match(ref_journal, physics_record["journal"])
        cr_vol, cr_issue, cr_pages = (physics_record.get(key, "") for key in ("volume", "issue", "pages"))
        vol_ok = bool(ref_vol and cr_vol and ref_vol == cr_vol)
        issue_ok = bool(ref_issue and cr_issue and ref_issue == cr_issue)
        pages_ok = pages_match(ref_pstart, ref_pend, cr_pages)
        doi_invalid = False
        if doi_val and doi_val.casefold() == physics_record.get("doi", "").casefold():
            doi_ok = True
            doi_source = "explicit"
            try:
                doi_explicit_ok = bool(await check_doi_org_head(client, doi_val))
            except Exception:
                doi_explicit_ok = False

    if not physics_record and not lookup_issue and 'resp' in locals() and resp.status_code not in (200, 404):
        lookup_issue = f"lookup unavailable: HTTP {resp.status_code}"
    if not metadata_title and not lookup_issue:
        lookup_issue = "lookup completed without a usable matching record"

    metadata_year = ", ".join(physics_record["years"]) if physics_record else crossref_year or pubmed_year
    metadata_year_value, _ = parse_year_token(metadata_year)
    metadata_journal = physics_record["journal"] if physics_record else crossref_journal or pubmed_journal
    metadata_source = ("Crossref " + crossref_doi if crossref_doi else
                       "PubMed/PMC " + pubmed_id if pubmed_id else "bibliographic lookup")
    if physics_record:
        metadata_source = physics_record["source"] + " " + physics_record["id"]
    # PubMed and ADS summary author lists do not confirm completeness.
    metadata_authors_complete = not pubmed_id and (
        not physics_record or physics_record["source"] != "NASA ADS"
    )
    if submitted_uses_et_al and pubmed_author_pmid and not physics_record:
        if not pubmed_author_xml:
            try:
                response = await fetch_pubmed_efetch_xml(client, pubmed_author_pmid)
                if response.status_code == 200:
                    pubmed_author_xml = response.text
            except Exception:
                # Retain the summary for name comparison if the optional byline lookup fails.
                pass
        pubmed_authors, metadata_authors_complete = parse_pubmed_author_list(pubmed_author_xml)
        if pubmed_authors:
            raw_metadata_authors = pubmed_authors

    metadata_authors_issue = metadata_author_issue(raw_metadata_authors)
    if physics_record and not submitted_uses_et_al:
        metadata_authors = raw_metadata_authors
    else:
        metadata_authors = metadata_author_surnames(
            raw_metadata_authors, preserve_positions=submitted_uses_et_al,
        )
    metadata_authors_complete = (
        metadata_authors_complete and not metadata_authors_issue
        and bool(metadata_authors) and all(metadata_authors)
    )
    author_comparison = compare_author_lists(
        submitted_authors, metadata_authors, uses_et_al=submitted_uses_et_al,
        metadata_complete=metadata_authors_complete,
    )
    author_ok = author_comparison["ok"]
    field_evidence = {
        "authors": comparison_evidence(submitted_authors, metadata_authors, author_ok,
            issue=author_parse_issue or metadata_authors_issue or author_comparison["issue"],
            source=metadata_source),
        "title": comparison_evidence(title, metadata_title, title_ok, source=metadata_source),
        "year": comparison_evidence(year_value, metadata_year_value, year_ok, source=metadata_source),
        "journal": comparison_evidence(ref_journal, metadata_journal, journal_ok,
            issue=journal_comparison_issue(ref_journal, metadata_journal, journal_ok), source=metadata_source),
        "volume": comparison_evidence(ref_vol, cr_vol, vol_ok, source=metadata_source),
        "issue": comparison_evidence(ref_issue, cr_issue, issue_ok, source=metadata_source),
        "pages": comparison_evidence(ref_pages, cr_pages, pages_ok, source=metadata_source),
    }
    if submitted_uses_et_al:
        authors_evidence = field_evidence["authors"]
        authors_evidence["style_note"] = author_comparison["style_note"]
        if authors_evidence["status"] == "matched":
            authors_evidence["reason"] = "Every named author matches the retrieved record in publication order."
    if physics_record:
        field_evidence["year"]["metadata"] = metadata_year
        if arxiv_id or ads_id:
            field_evidence["identifier"] = comparison_evidence(arxiv_id or ads_id, physics_record["id"], True, source=metadata_source)
        if doi_val:
            record_doi = physics_record.get("doi", "")
            different_arxiv = bool(extract_arxiv_id(doi_val) and extract_arxiv_id(doi_val) != re.sub(r"v\d+$", "", physics_record["id"]))
            field_evidence["identifier"] = comparison_evidence(doi_val, record_doi,
                doi_val.casefold() == record_doi.casefold(),
                issue="" if different_arxiv or doi_val.casefold() == record_doi.casefold() else "supplied DOI is not verified by this record",
                source=metadata_source)
    if field_evidence["authors"]["status"] == "unknown":
        author_ok = False
    author_conflict = field_evidence["authors"]["status"] == "conflicting"
    metadata_conflicts = [name for name, value in field_evidence.items()
                          if name != "title" and value["status"] == "conflicting"]
    strong_identity_match = bool(
        author_ok and metadata_title and title_ok and title_match_confidence >= 0.90
    )

    result, reason, weighted_score = score_result(
        year_ok, author_ok, journal_ok,
        doi_explicit_ok=doi_explicit_ok,
        doi_derived_ok=doi_derived_ok,
        ref=ref_clean,
        shape_ok=has_bibliographic_shape(ref_clean),
        has_url=bool(primary_domain),
        had_crossref_candidate=had_crossref_candidate,
        title_ok=title_ok,
        vol_ok=vol_ok,
        issue_ok=issue_ok,
        pages_ok=pages_ok,
        doi_invalid=doi_invalid,
        manual_review_web=manual_review_web,
        metadata_conflicts=metadata_conflicts,
        strong_identity_match=strong_identity_match,
        author_conflict=author_conflict,
        trusted_article_id=bool(pmid_val or pmcid_val or physics_record),
        field_evidence=field_evidence,
        supplied_identifier=bool((doi_val and doi_source != "heuristic") or pmid_val or pmcid_val or arxiv_id or ads_id),
        lookup_issue=lookup_issue,
    )

    if author_comparison["incomplete"] and not submitted_uses_et_al:
        reason = (reason + "; " if reason else "") + (
            f"author list incomplete: {author_comparison['omitted_count']} "
            "metadata author(s) omitted"
            + (" (" + ", ".join(author_comparison["omitted_names"]) + ")" if author_comparison["omitted_names"] else "")
        )
    if field_evidence["authors"]["status"] == "conflicting":
        details = describe_author_conflicts(
            submitted_authors, metadata_authors, uses_et_al=submitted_uses_et_al,
            metadata_complete=metadata_authors_complete,
        )
        if details:
            reason = (reason + "; " if reason else "") + "; ".join(details)
            if submitted_uses_et_al:
                field_evidence["authors"]["reason"] = ". ".join(details) + "."
    if submitted_uses_et_al:
        authors_evidence = field_evidence["authors"]
        if authors_evidence["status"] in {"matched", "unknown"}:
            reason = (reason + "; " if reason else "") + authors_evidence["reason"]
        if authors_evidence["style_note"]:
            reason = (reason + "; " if reason else "") + authors_evidence["style_note"]
    if author_comparison["variant_names"] and field_evidence["authors"]["status"] == "matched":
        reason = (reason + "; " if reason else "") + "minor author spelling variant: " + ", ".join(author_comparison["variant_names"])

    if doi_invalid:
        reason = (reason + ("; " if reason else "") + "DOI not found by Crossref or the resolver").strip("; ")

    if doi_val and not doi_explicit_ok and not doi_derived_ok and not doi_invalid:
        reason = (reason + ("; " if reason else "") + "DOI resolver confirmation unavailable").strip("; ")

    if doi_derived_ok:
        reason = (
            reason
            + ("; " if reason else "")
            + "No DOI was provided in the student reference.; "
            + "A DOI was found and used to check the student reference against the retrieved record."
        ).strip("; ")

    lookup_match_detail = ""
    if (not doi_val and not pmid_val) and 'match_reason' in locals() and match_reason:
        reason = (reason + ("; " if reason else "") + match_reason)
        if match_reason.startswith(("accepted:", "accepted (fielded):")):
            lookup_match_detail = match_reason

    if (not doi_val and not pmid_val) and primary_domain and looks_scholarly_like(ref_clean):
        if result in {CITATION_DETAILS_LABEL, MAJOR_MISMATCH_LABEL}:
            reason = (reason + ("; " if reason else "") +
                      "journal-like reference requires review; see comparison evidence").strip("; ")

    if (not doi_val and not pmid_val and not primary_domain) and result in {CITATION_DETAILS_LABEL, MAJOR_MISMATCH_LABEL}:
        reason = (reason + ("; " if reason else "") + "no DOI/PMID/URL present; manual review recommended").strip("; ")

    if trusted_web and primary_domain and ("Web Source" in result or "Manual review" in result):
        reason = (reason + ("; " if reason else "") + "trusted domain").strip("; ")

    if ai_url_flag:
        reason = (reason + ("; " if reason else "") + AI_URL_NOTE).strip("; ")

    if physics_record:
        reason = (reason + "; " if reason else "") + "Checked against " + metadata_source

    return {
        "Reference": original_ref,
            "Validator Version": VALIDATOR_VERSION,
            "Validator SHA256": VALIDATOR_SHA256,
        "Metadata Source": physics_record["source"] if physics_record else ("Crossref" if crossref_doi else "PubMed/PMC" if pubmed_id else ""),
        "Metadata Record URL": physics_record["url"] if physics_record else "",
        "Metadata DOI": physics_record.get("doi", "") if physics_record else crossref_doi,
        "Metadata Year": metadata_year,
        "Metadata Journal": metadata_journal,
        "Source Type": physics_record.get("type", "") if physics_record else "",
        "arXiv ID": arxiv_id,
        "ADS ID": ads_id,
        "Extracted DOI": (doi_val or ""),
        "DOI Source": doi_source or "",
        "Crossref DOI": (crossref_doi or "").rstrip(".,;:)"),
        "Crossref Journal": crossref_journal,
        "Crossref Year": crossref_year,
        "Extracted Title": title,
        "Metadata Title": metadata_title,
        "Extracted Year": year,
        "Extracted Journal": ref_journal,
        "Extracted Volume": ref_vol,
        "Extracted Issue": ref_issue,
        "Extracted Pages": ref_pages,
        "Metadata Volume": cr_vol,
        "Metadata Issue": cr_issue,
        "Metadata Pages": cr_pages,
        "PubMed ID": pubmed_id,
        "PubMed Journal": pubmed_journal,
        "PubMed Year": pubmed_year,
        "Score": int(weighted_score),
        "Source URL": source_url,
        "doi_ok": doi_ok,
        "year_ok": year_ok,
        "author_ok": author_ok,
        **author_comparison_fields(
            submitted_authors,
            metadata_authors,
            uses_et_al=submitted_uses_et_al,
            comparison=author_comparison,
        ),
        "journal_ok": journal_ok,
        "Validation Result": result,
        "Raw Result": result,
        "Notes": reason,
        "Lookup match detail": lookup_match_detail,
        "AI URL flag": ai_url_flag,
        "AL notes": ai_url_notes,
        "Domain": primary_domain,
        "Domains": domains_joined,
        "doi_explicit_ok": doi_explicit_ok,
        "doi_derived_ok": doi_derived_ok,
        "title_ok": title_ok,
        "title_similarity": round(title_similarity_score, 3),
        "title_match_confidence": round(title_match_confidence, 3),
        "title_match_method": title_match_method,
        "strong_identity_match": strong_identity_match,
        "vol_ok": vol_ok,
        "issue_ok": issue_ok,
        "pages_ok": pages_ok,
        "Comparison evidence": field_evidence,
        "Author extraction issue": author_parse_issue,
        "Metadata author issue": metadata_authors_issue,
        "Lookup issue": lookup_issue,
        "Review required": result != SUFFICIENT_MATCH_LABEL,
        "metadata_conflict_count": len(metadata_conflicts),
        "metadata_conflicts": ", ".join(metadata_conflicts),
        "Is Review": bool(is_review) if check_reviews else False,
        "Review Source": review_source if check_reviews else "",
        "Review Notes": review_notes if check_reviews else "",
    }

# =========================
# Sanity check (format)
# =========================

def sanity_check(raw_text: str) -> list[str]:
    warnings = []
    lines = [ln for ln in re.sub(r"\r\n?", "\n", raw_text or "").split("\n") if ln.strip()]
    if not lines:
        return warnings
    year_hits = len(re.findall(r"\b(?:1[89]\d{2}|20\d{2})[a-z]?\b", raw_text or ""))
    if year_hits < max(1, int(0.3 * len(lines))):
        warnings.append("Few lines contain a valid year — may not be in a standard reference style.")
    if re.search(r"\[\d+\]", raw_text or "") and year_hits == 0:
        warnings.append("Detected inline numeric citations (e.g., [1], [2]) rather than a reference list.")
    if len(raw_text or "") > 0 and (raw_text.count("http") > year_hits * 2):
        warnings.append("Many raw URLs without bibliographic metadata — splitting/validation may be unreliable.")
    return warnings
