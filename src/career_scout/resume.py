"""Resume parsing: markitdown CLI bridge -> ``ResumeProfile``, cached by file SHA-256.

The single hardest-won fact encoded here: **never ``import markitdown``**. pipx installs it
into an isolated venv, so ``import markitdown`` raises ``ModuleNotFoundError`` under the
ambient interpreter, and the MCP server is spawned as a child process that must not depend on
the caller's ``$PATH``. We therefore invoke the CLI by absolute path, preferring the pipx
console script and falling back to the venv interpreter (``python -m markitdown``).

The second fact: **exit code 0 proves nothing**. An image-only or scanned PDF converts to
near-empty Markdown and still "succeeds" (measured: a 230 KB image PDF -> 43 bytes, exit 0).
Output is therefore size-checked with an absolute floor plus a text-per-page sanity floor and a
file-size/output mismatch heuristic; a near-empty conversion is reported as an explicit,
named failure (``NEAR_EMPTY_OUTPUT``) instead of an empty profile that would silently rank
nothing.

Everything else is pure extraction from the converted Markdown, so ``extract_profile`` is
side-effect-free and unit-testable offline against a saved fixture. Skills are normalised via
``models.normalize_skill``/``normalize_skills`` so the resume and ``rank.py`` share one
vocabulary. The parsed profile is cached under ``$XDG_CACHE_HOME/career-scout/`` (or
``~/.cache/career-scout/``) keyed by the file's SHA-256; the cache path is injectable and this
module deliberately does not import ``store.py``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from .models import (
    SKILL_ALIASES,
    RemotePreference,
    ResumeParseResult,
    ResumeProfile,
    SeniorityBand,
    normalize_skill,
    normalize_skills,
)

__all__ = ["convert_document", "extract_profile", "parse_resume"]

# --------------------------------------------------------------------------------------
# Constants (named, not magic)
# --------------------------------------------------------------------------------------

SUPPORTED_SUFFIXES: frozenset[str] = frozenset({".pdf", ".docx", ".md", ".txt"})
TEXT_SUFFIXES: frozenset[str] = frozenset({".md", ".txt"})

MARKITDOWN_TIMEOUT_S = 120.0
"""Hard cap on a single conversion; a runaway converter must not hang the MCP server."""

MIN_MARKDOWN_CHARS = 50
"""Absolute floor: a real resume yields far more than this; 43 bytes was the measured image PDF."""

CHARS_PER_PAGE_FLOOR = 200
"""Text-per-page sanity floor: a scanned page contributes ~0 chars of a text layer."""

SCANNED_SIZE_HINT_BYTES = 100_000
SCANNED_OUTPUT_HINT_CHARS = 1_000
"""A large PDF that yields < this many chars is almost certainly image-only (no page count needed)."""

_CLI = Path(".local/bin/markitdown")
_VENV_PY = Path(".local/share/pipx/venvs/markitdown/bin/python")

_CACHE_SUBDIR = "career-scout"
_CACHE_FILE = "resume-{sha}.json"

# Section headers we recognise (upper-cased, exact match on a stripped line).
_SECTION_TITLES: frozenset[str] = frozenset(
    {
        "PROFESSIONAL SUMMARY",
        "SUMMARY",
        "PROFESSIONAL PROFILE",
        "TECHNICAL SKILLS",
        "SKILLS",
        "TECHNOLOGIES",
        "WORK EXPERIENCE",
        "PROFESSIONAL EXPERIENCE",
        "EXPERIENCE",
        "TECHNICAL PROJECTS",
        "PROJECTS",
        "EDUCATION",
        "CERTIFICATIONS",
        "CERTIFICATES",
    }
)

_NON_BODY_SECTIONS = frozenset(
    {
        "TECHNICAL SKILLS",
        "SKILLS",
        "TECHNOLOGIES",
        "EDUCATION",
        "CERTIFICATIONS",
        "CERTIFICATES",
    }
)

_DASHES = "–—-"
_RANGE_SEP = rf"[{_DASHES}]"
_MONTH = r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*"
# Non-capturing variant: _RANGE_RE's own group(1)/group(2) must stay the two dates, so the
# month alternation inside _DATE_TOKEN must NOT create a group (that shifted group(2) to the
# month name and silently zeroed out years_experience). _month_index still uses capturing _MONTH.
_MONTH_NC = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*"
_DATE_TOKEN = rf"(?:{_MONTH_NC}\s+\d{{4}}|\d{{4}})"
_RANGE_RE = re.compile(
    rf"({_DATE_TOKEN})\s*{_RANGE_SEP}\s*({_DATE_TOKEN}|Present|Current|Now)",
    re.IGNORECASE,
)
_DATE_ONLY_RE = re.compile(
    rf"^\s*\d{{4}}\s*{_RANGE_SEP}\s*(\d{{4}}|Present|Current|Now)\s*$", re.IGNORECASE
)
_MONTH_NUM = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}

# Seniority signals, strongest first. Word-bounded so "Spring Security" never reads as "senior".
_STRONG_BAND_RES: tuple[tuple[SeniorityBand, re.Pattern[str]], ...] = (
    (
        "principal",
        re.compile(r"\b(principal|chief|vp|staff engineer|architect)\b", re.IGNORECASE),
    ),
    (
        "lead",
        re.compile(
            r"\b((?:tech|team|engineering|project|delivery)\s+lead|lead\s+(?:engineer|developer|architect)|head of)\b",
            re.IGNORECASE,
        ),
    ),
    ("senior", re.compile(r"\b(senior|sr\.?)\b", re.IGNORECASE)),
    ("mid", re.compile(r"\b(mid[\s-]?level|intermediate)\b", re.IGNORECASE)),
)
_ENTRY_RE = re.compile(
    r"\b(intern|internship|trainee|trainees|junior|jr\.?|fresher|entry[\s-]?level|apprentice|graduate)\b",
    re.IGNORECASE,
)
_ROLE_RE = re.compile(
    r"\b(engineer|developer|intern|trainee|manager|analyst|architect|consultant|specialist|designer|devops|administrator|programmer)\b",
    re.IGNORECASE,
)
_REMOTE_RE = re.compile(r"\bremote\b", re.IGNORECASE)
_HYBRID_RE = re.compile(r"\bhybrid\b", re.IGNORECASE)
_ONSITE_RE = re.compile(r"\bon[\s-]?site\b", re.IGNORECASE)

_BAND_RANK: dict[str, int] = {
    "unknown": -1,
    "intern": 0,
    "early_career": 1,
    "mid": 2,
    "senior": 3,
    "lead": 4,
    "principal": 5,
}


class _BridgeError(Exception):
    """Internal conversion failure; always surfaced as a ``success=False`` envelope, never raised out."""


# --------------------------------------------------------------------------------------
# Cache location and (de)serialisation — injectable, no store.py dependency
# --------------------------------------------------------------------------------------


def _default_cache_dir() -> Path:
    """``$XDG_CACHE_HOME/career-scout`` when set, else ``~/.cache/career-scout``."""
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / _CACHE_SUBDIR


def _read_cache(cache_file: Path) -> tuple[ResumeProfile, int] | None:
    """Return ``(profile, markdown_chars)`` on a hit; ``None`` on any miss or corrupt entry."""
    try:
        raw = json.loads(cache_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("profile"), dict):
            return None
        profile = ResumeProfile.model_validate(raw["profile"])
        chars = raw.get("markdown_chars", 0)
        if isinstance(chars, bool) or not isinstance(chars, int):
            chars = int(chars)  # accepts numeric strings; raises for null/list
        return profile, chars
    except (OSError, ValueError, KeyError, TypeError, ValidationError):
        return None


def _write_cache(cache_file: Path, profile: ResumeProfile, markdown_chars: int) -> None:
    """Best-effort atomic write; caching must never fail a parse."""
    tmp_name: str | None = None
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = json.dumps(
            {
                "markdown_chars": markdown_chars,
                "profile": profile.model_dump(mode="json"),
            }
        )
        fd, tmp_name = tempfile.mkstemp(
            prefix=f"{cache_file.name}.", dir=cache_file.parent
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp_name, cache_file)  # atomic on the same filesystem
        tmp_name = None
    except (OSError, UnicodeEncodeError, ValueError):
        pass
    finally:
        if tmp_name is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)


# --------------------------------------------------------------------------------------
# markitdown CLI bridge
# --------------------------------------------------------------------------------------


def _markitdown_command(
    input_path: Path, home: Path, override: Sequence[str] | None
) -> list[str] | None:
    """Build the conversion command, or ``None`` when no invocation is available.

    Prefer the pipx console script; fall back to the venv interpreter running ``-m markitdown``.
    Both are resolved by absolute path under ``home`` so a ``$PATH``-less child process works.
    """
    if override:
        return [*override, str(input_path)]
    env_bin = os.environ.get("CAREER_SCOUT_MARKITDOWN_PATH")
    if env_bin:
        env_path = Path(env_bin).expanduser()
        if env_path.is_file() and os.access(env_path, os.X_OK):
            return [str(env_path), str(input_path)]
    cli = home / _CLI
    if cli.is_file() and os.access(cli, os.X_OK):
        return [str(cli), str(input_path)]
    venv_py = home / _VENV_PY
    if venv_py.is_file():
        return [str(venv_py), "-m", "markitdown", str(input_path)]
    which_bin = shutil.which("markitdown")
    if which_bin:
        return [which_bin, str(input_path)]
    return None


def _run_markitdown(cmd: list[str], timeout: float) -> str:
    """Run the converter and return stdout; raise ``_BridgeError`` on timeout/missing/failure."""
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired:
        raise _BridgeError(
            f"MARKITDOWN_TIMEOUT: no output after {timeout:.0f}s"
        ) from None
    except (FileNotFoundError, OSError) as exc:
        raise _BridgeError(
            f"MARKITDOWN_NOT_FOUND: {cmd[0]!r} could not be executed ({exc})"
        ) from None
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip()[:400] or "no stderr"
        raise _BridgeError(f"MARKITDOWN_FAILED (exit {proc.returncode}): {detail}")
    return proc.stdout


def convert_document(
    path: str | Path,
    *,
    timeout: float = MARKITDOWN_TIMEOUT_S,
    home: Path | None = None,
    markitdown_cmd: Sequence[str] | None = None,
) -> str:
    """Convert a resume document to Markdown text.

    ``.md``/``.txt`` are read directly; ``.pdf``/``.docx`` go through the markitdown CLI. The
    command is injectable (``markitdown_cmd``) so tests never shell out.
    """
    src = Path(path)
    if src.suffix.lower() in TEXT_SUFFIXES:
        return src.read_text(encoding="utf-8", errors="replace")
    cmd = _markitdown_command(src, home or Path.home(), markitdown_cmd)
    if cmd is None:
        raise _BridgeError(
            "MARKITDOWN_NOT_FOUND: neither ~/.local/bin/markitdown nor the pipx venv "
            "interpreter is executable; install with `pipx install 'markitdown[all]'`"
        )
    return _run_markitdown(cmd, timeout)


# --------------------------------------------------------------------------------------
# Near-empty (image-only / scanned) detection
# --------------------------------------------------------------------------------------


def _estimate_pdf_pages(data: bytes) -> int | None:
    """Best-effort page count from a PDF's object table; ``None`` when it cannot be determined.

    Modern PDFs pack page objects into compressed object streams, so a naive byte count can
    under-report; callers must treat ``None`` (or an implausibly low count) as "unknown" and
    fall back to the size/output heuristic rather than trusting it.
    """
    counts = [int(m) for m in re.findall(rb"/Count\s+(\d{1,5})", data)]
    objects = len(re.findall(rb"/Type\s*/Page[^s]", data))
    plausible = max([*counts, objects])
    return plausible if 1 <= plausible <= 5_000 else None


def _near_empty_reason(
    markdown: str, suffix: str, file_size: int, pages: int | None
) -> str | None:
    """Return a named reason when the converted text is too thin to be a real resume, else ``None``."""
    chars = len(markdown.strip())
    if chars < MIN_MARKDOWN_CHARS:
        return f"absolute floor: {chars} < {MIN_MARKDOWN_CHARS} chars"
    if suffix == ".pdf":
        if pages and chars // pages < CHARS_PER_PAGE_FLOOR:
            return f"per-page floor: ~{chars // pages} chars/page over {pages} page(s)"
        if file_size > SCANNED_SIZE_HINT_BYTES and chars < SCANNED_OUTPUT_HINT_CHARS:
            return f"size/output mismatch: {file_size}B PDF yielded only {chars} chars"
    return None


# --------------------------------------------------------------------------------------
# Pure Markdown -> profile extraction
# --------------------------------------------------------------------------------------


def _section_ranges(lines: list[str]) -> dict[str, tuple[int, int]]:
    """Map each recognised section title to its ``(header_index, end_index)`` span.

    Markdown heading markers are stripped (``## Work Experience`` -> ``WORK EXPERIENCE``) so a
    hand-authored ``.md`` resume sections correctly; markitdown's plain CAPS headers match too.
    """

    def title_of(line: str) -> str:
        return line.strip().lstrip("#").strip().upper()

    headers = [
        (i, title_of(line))
        for i, line in enumerate(lines)
        if title_of(line) in _SECTION_TITLES
    ]
    ranges: dict[str, tuple[int, int]] = {}
    for idx, (start, title) in enumerate(headers):
        end = headers[idx + 1][0] if idx + 1 < len(headers) else len(lines)
        ranges.setdefault(title, (start, end))
    return ranges


def _slice(
    lines: list[str], ranges: dict[str, tuple[int, int]], *titles: str
) -> list[str]:
    """Content lines (excluding the header) of the first matching section."""
    for title in titles:
        if title in ranges:
            start, end = ranges[title]
            return lines[start + 1 : end]
    return []


def _body_lines(lines: list[str], ranges: dict[str, tuple[int, int]]) -> list[str]:
    """Everything except the skills/education/certification sections (headline + summary + roles + projects)."""
    excluded: set[int] = set()
    for title in _NON_BODY_SECTIONS:
        if title in ranges:
            start, end = ranges[title]
            excluded.update(range(start, end))
    return [line for i, line in enumerate(lines) if i not in excluded]


def _alnum_lower(text: str) -> str:
    """Lower-cased, space-separated alphanumerics — the space keeps ``\\b`` matching honest."""
    return re.sub(r"[^a-z0-9+#]+", " ", text.lower()).strip()


def _skill_key(text: str) -> str:
    """Compact key mirroring ``models._SKILL_KEY_PATTERN`` (drops spaces/punctuation, keeps +/#)."""
    return re.sub(r"[^a-z0-9+#]+", "", text.lower())


def _normalize_skill_token(token: str) -> str:
    """Canonicalise one skills-section token, backing off trailing qualifiers.

    ``"Spring Data JPA"`` matches its alias directly; ``"Hibernate ORM"`` has no exact alias so
    it strips ``" ORM"`` and maps ``"Hibernate" -> JPA``; ``"REST APIs" -> "REST" -> REST API``.
    Unaliased phrases of 3+ words (``"local LLM inference"``) are dropped as descriptive noise,
    while short unaliased tokens (``"Ollama"``, ``"Postman"``, ``"C++"``) keep their spelling.
    """
    cleaned = re.sub(r"\([^)]*\)", " ", token)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return ""
    if _skill_key(cleaned) in SKILL_ALIASES:
        return normalize_skill(cleaned)
    words = cleaned.split()
    for i in range(len(words) - 1, 0, -1):
        candidate = " ".join(words[:i])
        if _skill_key(candidate) in SKILL_ALIASES:
            return normalize_skill(candidate)
    return cleaned if len(words) <= 2 else ""


def _join_wrapped(section: list[str]) -> list[str]:
    """Re-join lines that markitdown hard-wrapped inside one skill category.

    ``"Backend: ... JWT"`` wrapped across lines left ``"Authentication"`` on its own line, which
    otherwise became a bogus standalone skill. A line that does not start a ``Word(s):`` category
    is treated as a continuation of the previous one.
    """
    logical: list[str] = []
    for line in section:
        stripped = line.strip()
        if not stripped or stripped.startswith("●"):
            continue
        starts_category = re.match(r"^[A-Za-z][^:]*:", stripped) is not None
        if logical and not starts_category:
            logical[-1] = f"{logical[-1]} {stripped}"
        else:
            logical.append(stripped)
    return logical


def _extract_skills(section: list[str]) -> list[str]:
    """Normalised, de-duplicated, sorted skills from a ``TECHNICAL SKILLS`` section body."""
    tokens: list[str] = []
    for stripped in _join_wrapped(section):
        payload = re.sub(
            r"^[^:]+:\s*", "", stripped
        )  # drop a leading "Category:" prefix
        tokens.extend(
            t
            for t in (_normalize_skill_token(x) for x in re.split(r"[,/]", payload))
            if t
        )
    return normalize_skills(tokens)


def _skills_from_body(body: str) -> list[str]:
    """Best-effort skill harvest for resumes with no skills section: alias scan over the body.

    Word-bound matching catches single-word skills (``"Java"`` but not inside ``"JavaScript"``);
    compact substring matching (``len>=5`` keys) additionally catches multi-word canonicals like
    ``"springboot" -> "Spring Boot"`` whose spaced form would otherwise never word-match.
    """
    text = _alnum_lower(body)
    compact = text.replace(" ", "")
    hits = {
        alias
        for key, alias in SKILL_ALIASES.items()
        if len(key) >= 4
        and (
            re.search(rf"\b{re.escape(key)}\b", text)
            or (len(key) >= 5 and key in compact)
        )
    }
    return normalize_skills(hits)


def _variant_keys(canonical: str) -> set[str]:
    """All compact keys that map to ``canonical`` (inverts ``SKILL_ALIASES``) plus its own key."""
    keys = {k for k, v in SKILL_ALIASES.items() if v == canonical}
    keys.add(_skill_key(canonical))
    return {k for k in keys if k}


def _skill_in_body(variant: str, spaced: str, compact: str) -> bool:
    """True when a skill variant is genuinely mentioned in the body (word-bound, prefix-safe)."""
    if re.search(rf"\b{re.escape(variant)}\b", spaced):
        return True
    return len(variant) >= 5 and variant in compact


def _core_skills(skills: list[str], body: str) -> list[str]:
    """Subset of ``skills`` demonstrated outside the skills list — rank.py's must-haves."""
    spaced = _alnum_lower(body)
    compact = spaced.replace(" ", "")
    core = [
        sk
        for sk in skills
        if any(_skill_in_body(v, spaced, compact) for v in _variant_keys(sk))
    ]
    return normalize_skills(core)


def _split_title(line: str) -> str:
    """``"Title — Company (Loc)"`` -> ``"Title"``; prefers an em/en dash so hyphenated titles survive."""
    for dash in ("—", "–"):
        if dash in line:
            return line.split(dash, 1)[0].strip()
    if "-" in line:
        return line.split("-", 1)[0].strip()
    return line.strip()


def _extract_titles(pre_header: list[str], experience: list[str]) -> list[str]:
    """Headline role plus each ``Title — Company`` line from the experience section."""
    titles: list[str] = []
    for line in pre_header:
        if ("—" in line or "–" in line) and _ROLE_RE.search(line):
            titles.append(_split_title(line))
            break
    for line in experience:
        if (
            ("—" in line or "–" in line)
            and _ROLE_RE.search(line)
            and not _RANGE_RE.search(line)
        ):
            titles.append(_split_title(line))
    return [t for t in dict.fromkeys(titles) if t]


def _extract_locations(pre_header: list[str]) -> list[str]:
    """Contact-line location (``"Dhule, Maharashtra, India | +91 ..."`` -> first pipe segment)."""
    for line in pre_header:
        if "|" in line:
            loc = line.split("|", 1)[0].strip()
            if loc and any(c.isalpha() for c in loc):
                return [loc]
    for line in pre_header:
        match = re.search(
            r"\b[A-Z][\w .]+,\s*[A-Z][\w .]+(?:,\s*[A-Z][\w .]+)?\b", line
        )
        if match:
            return [match.group(0).strip()]
    return []


def _detect_remote(body: str) -> RemotePreference:
    """Infer work arrangement from the body's own wording; ``unknown`` when it states none."""
    remote, hybrid, onsite = (
        bool(_REMOTE_RE.search(body)),
        bool(_HYBRID_RE.search(body)),
        bool(_ONSITE_RE.search(body)),
    )
    flags = (remote, hybrid, onsite)
    if flags == (True, False, False):
        return "remote"
    if flags == (False, True, False):
        return "hybrid"
    if flags == (False, False, True):
        return "onsite"
    if any(flags):
        return "flexible"
    return "unknown"


def _month_index(token: str) -> int | None:
    """``"Aug 2024"``/``"2024"``/``"Present"`` -> absolute month index; ``None`` when unparseable."""
    token = token.strip()
    if re.fullmatch(r"present|current|now", token, re.IGNORECASE):
        now = datetime.now(UTC)
        return now.year * 12 + now.month
    year_only = re.fullmatch(r"(\d{4})", token)
    if year_only:
        return int(year_only.group(1)) * 12 + 1
    match = re.fullmatch(rf"{_MONTH}\s+(\d{{4}})", token, re.IGNORECASE)
    if match:
        return int(match.group(2)) * 12 + _MONTH_NUM[match.group(1)[:3].lower()]
    return None


def _merge_months(intervals: list[tuple[int, int]]) -> int:
    """Total inclusive months across merged intervals, so overlapping stints are not double-counted."""
    total = 0
    current_start = current_end = None
    for start, end in sorted(intervals):
        if current_end is not None and start <= current_end + 1:
            current_end = max(current_end, end)
        else:
            if current_start is not None:
                total += current_end - current_start + 1
            current_start, current_end = start, end
    if current_start is not None:
        total += current_end - current_start + 1
    return total


def _experience_months(section: list[str]) -> int:
    """Sum of dated work-experience ranges in the WORK EXPERIENCE section (inclusive months)."""
    intervals: list[tuple[int, int]] = []
    for line in section:
        for match in _RANGE_RE.finditer(line):
            start, end = _month_index(match.group(1)), _month_index(match.group(2))
            if start is not None and end is not None and end >= start:
                intervals.append((start, end))
    return _merge_months(intervals)


def _band_from_years(years: float | None) -> SeniorityBand | None:
    """Experience-length prior for seniority; ``None`` when unknown."""
    if years is None:
        return None
    if years < 2:
        return "early_career"
    if years < 5:
        return "mid"
    if years < 8:
        return "senior"
    if years < 12:
        return "lead"
    return "principal"


def _derive_seniority(
    body: str, years: float | None
) -> tuple[SeniorityBand, str | None]:
    """Combine explicit wording (strongest) with the years prior; returns ``(band, raw wording)``.

    ``intern``/``trainee``/``junior`` map to ``early_career`` (not the ``intern`` band): a
    completed internship plus any professional experience is early career, which is what the
    ranker needs. Strong senior+ wording wins over a conflicting low year count.
    """
    strong = next(
        (band for band, pattern in _STRONG_BAND_RES if pattern.search(body)), None
    )
    entry_terms = [m.group(0).lower() for m in _ENTRY_RE.finditer(body)]
    years_band = _band_from_years(years)
    if strong is not None and _BAND_RANK[strong] >= _BAND_RANK["senior"]:
        raw: str | None = strong
        band = (
            strong
            if _BAND_RANK[strong] >= _BAND_RANK.get(years_band or "unknown", -1)
            else (years_band or strong)
        )
        return band, raw
    if entry_terms:
        band = (
            years_band
            if (years_band and _BAND_RANK[years_band] >= _BAND_RANK["mid"])
            else "early_career"
        )
        return band, "; ".join(dict.fromkeys(entry_terms))
    return years_band or "unknown", strong


def _clean_entries(section: list[str]) -> list[str]:
    """Non-blank section entries, re-joining lines markitdown hard-wrapped mid-parenthesis.

    The Diploma line wraps after an unbalanced ``"(89% ... w/"``, so a line-by-line read would
    split it into two entries; buffering until parentheses balance keeps it whole. Stray floated
    year ranges (``"2021 – 2024"``) are dropped rather than mistaken for content.
    """
    entries: list[str] = []
    buffer = ""
    for line in section:
        stripped = re.sub(r"^[●▪•\-–—\s]+", "", line).strip()
        if not stripped:
            continue
        buffer = f"{buffer} {stripped}".strip() if buffer else stripped
        if buffer.count("(") <= buffer.count(")"):
            if not _DATE_ONLY_RE.match(buffer):
                entries.append(buffer)
            buffer = ""
    if buffer and not _DATE_ONLY_RE.match(buffer):
        entries.append(buffer)
    return entries


def extract_profile(
    markdown: str, *, content_sha256: str | None = None
) -> ResumeProfile:
    """Pure conversion of resume Markdown into a ``ResumeProfile`` (no I/O, offline-testable)."""
    lines = markdown.splitlines()
    ranges = _section_ranges(lines)
    pre_header = (
        lines[: min(ranges.values(), key=lambda r: r[0])[0]] if ranges else lines
    )
    body = "\n".join(_body_lines(lines, ranges))
    skills_section = _slice(lines, ranges, "TECHNICAL SKILLS", "SKILLS", "TECHNOLOGIES")
    skills = _extract_skills(skills_section) or _skills_from_body(body)
    experience = _slice(
        lines, ranges, "WORK EXPERIENCE", "PROFESSIONAL EXPERIENCE", "EXPERIENCE"
    )
    months = _experience_months(experience)
    years = max(0.0, min(round(months / 12, 1), 60.0)) if months else None
    band, raw = _derive_seniority(body, years)
    return ResumeProfile(
        titles=_extract_titles(pre_header, experience),
        skills=skills,
        core_skills=_core_skills(skills, body),
        years_experience=years,
        seniority_band=band,
        seniority_raw=raw,
        locations=_extract_locations(pre_header),
        remote_preference=_detect_remote(body),
        education=_clean_entries(_slice(lines, ranges, "EDUCATION")),
        certifications=_clean_entries(
            _slice(lines, ranges, "CERTIFICATIONS", "CERTIFICATES")
        ),
        content_sha256=content_sha256,
    )


# --------------------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------------------


def _failure(
    resume_path: str,
    error: str,
    *,
    markdown_chars: int | None = None,
) -> ResumeParseResult:
    """Build an explicit ``success=False`` envelope; a failure always names its reason."""
    return ResumeParseResult(
        success=False,
        resume_path=resume_path,
        error=error,
        markdown_chars=markdown_chars,
        profile=None,
    )


def _success(
    resume_path: str,
    profile: ResumeProfile,
    markdown_chars: int,
    *,
    cached: bool,
    warnings: list[str] | None = None,
) -> ResumeParseResult:
    """Build a ``success=True`` envelope around a validated, non-empty profile."""
    return ResumeParseResult(
        success=True,
        resume_path=resume_path,
        profile=profile,
        cached=cached,
        markdown_chars=markdown_chars,
        warnings=warnings or [],
    )


def _validate_source(src: Path) -> str | None:
    """Named failure reason for a missing/unsupported file, or ``None`` when the source is usable."""
    if not src.is_file():
        return f"FILE_NOT_FOUND: no such file: {src}"
    if src.suffix.lower() not in SUPPORTED_SUFFIXES:
        supported = ", ".join(sorted(SUPPORTED_SUFFIXES))
        return f"UNSUPPORTED_TYPE: '{src.suffix or '(none)'}' not one of {supported}"
    return None


def _cache_file(data: bytes, cache_dir: str | Path | None) -> tuple[str, Path]:
    """SHA-256 of the bytes plus the cache path they key."""
    sha = hashlib.sha256(data).hexdigest()
    directory = Path(cache_dir) if cache_dir else _default_cache_dir()
    return sha, directory / _CACHE_FILE.format(sha=sha)


def _finalize(
    resume_path: str, markdown: str, sha: str, cache_file: Path, chars: int
) -> ResumeParseResult:
    """Extract the profile, guard against an empty result, persist to cache, return the envelope."""
    try:
        profile = extract_profile(markdown, content_sha256=sha)
    except ValidationError as exc:
        return _failure(resume_path, f"PROFILE_INVALID: {exc}", markdown_chars=chars)
    if not profile.skills:
        return _failure(
            resume_path,
            "NO_SKILLS_EXTRACTED: the document yielded no recognisable skills; it may lack a "
            "parseable skills section or text layer",
            markdown_chars=chars,
        )
    _write_cache(cache_file, profile, chars)
    warnings = (
        []
        if profile.years_experience is not None
        else ["no dated work experience found; years_experience left null"]
    )
    return _success(resume_path, profile, chars, cached=False, warnings=warnings)


def parse_resume(
    path: str | Path,
    *,
    cache_dir: str | Path | None = None,
    timeout: float = MARKITDOWN_TIMEOUT_S,
    home: Path | None = None,
    markitdown_cmd: Sequence[str] | None = None,
) -> ResumeParseResult:
    """Parse a resume document into a cached ``ResumeProfile``, always returning an envelope.

    A missing file, unsupported type, failed conversion, near-empty (image-only) output, or an
    unparseable document each produce a ``success=False`` result with a named reason — never a
    silent empty profile. A second call with the same bytes is served from the SHA-256 cache.
    """
    src = Path(path).expanduser()
    resume_path = str(src)
    reason = _validate_source(src)
    if reason:
        return _failure(resume_path, reason)

    try:
        data = src.read_bytes()
    except OSError as exc:
        return _failure(
            resume_path, f"READ_ERROR: could not read file ({type(exc).__name__})"
        )
    sha, cache_file = _cache_file(data, cache_dir)
    hit = _read_cache(cache_file)
    if hit is not None:
        cached_profile, cached_chars = hit
        return _success(resume_path, cached_profile, cached_chars, cached=True)

    try:
        markdown = convert_document(
            src, timeout=timeout, home=home, markitdown_cmd=markitdown_cmd
        )
    except (_BridgeError, OSError) as exc:
        return _failure(resume_path, str(exc))

    chars = len(markdown.strip())
    pages = _estimate_pdf_pages(data) if src.suffix.lower() == ".pdf" else None
    empty = _near_empty_reason(markdown, src.suffix.lower(), len(data), pages)
    if empty:
        return _failure(
            resume_path,
            f"NEAR_EMPTY_OUTPUT: converted text is unusable ({empty}); the document likely has "
            "no text layer (image-only/scanned) and needs OCR — not treated as an empty resume",
            markdown_chars=chars,
        )
    return _finalize(resume_path, markdown, sha, cache_file, chars)
