"""Deterministic PII detection and redaction, and the SafeText type.

`SafeText` is the only thing a cloud client will accept. It can only be produced by
`Redactor.redact()`, so raw source content cannot reach the network by accident.

Detectors favour over-redaction: a false positive costs a little context, a false negative
leaks data. Every detector is checksum- or context-validated where a check exists (Luhn, IBAN
mod-97, Aadhaar Verhoeff, ipaddress parsing) to keep dates, order numbers and versions intact.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from typing import Callable, Iterable

# --- validators -----------------------------------------------------------------------------


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


def luhn_ok(number: str) -> bool:
    digits = [int(d) for d in _digits(number)]
    if not 13 <= len(digits) <= 19 or len(set(digits)) == 1:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def iban_ok(value: str) -> bool:
    s = value.replace(" ", "").upper()
    if not 15 <= len(s) <= 34:
        return False
    rearranged = s[4:] + s[:4]
    numeric = "".join(str(int(c, 36)) for c in rearranged)
    return int(numeric) % 97 == 1


_VERHOEFF_D = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5],
    [2, 3, 4, 0, 1, 7, 8, 9, 5, 6], [3, 4, 0, 1, 2, 8, 9, 5, 6, 7],
    [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
    [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3],
    [8, 7, 6, 5, 9, 3, 2, 1, 0, 4], [9, 8, 7, 6, 5, 4, 3, 2, 1, 0],
]
_VERHOEFF_P = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4],
    [5, 8, 0, 3, 7, 9, 6, 1, 4, 2], [8, 9, 1, 6, 0, 4, 3, 5, 2, 7],
    [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
    [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8],
]


def verhoeff_ok(number: str) -> bool:
    c = 0
    for i, d in enumerate(reversed(_digits(number))):
        c = _VERHOEFF_D[c][_VERHOEFF_P[i % 8][int(d)]]
    return c == 0


def _ip_ok(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


_DATE_LIKE = re.compile(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}$|^\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}$")


def _phone_ok(value: str) -> bool:
    n = len(_digits(value))
    if _DATE_LIKE.match(value.strip()):
        return False
    if value.startswith("+"):
        return 8 <= n <= 15
    # Phone numbers end in a 3+ digit group; ISBNs and part numbers often don't.
    if len(re.split(r"[\s().-]+", value)[-1]) < 3:
        return False
    has_separator = bool(re.search(r"[\s().-]", value))
    # Bare digit runs are too often IDs or timestamps; require formatting.
    return has_separator and 10 <= n <= 13


def _has_digit(value: str) -> bool:
    return any(c.isdigit() for c in value)


def _mixed_base58(value: str) -> bool:
    body = value[1:]
    return _has_digit(body) and any(c.isupper() for c in body) and any(c.islower() for c in body)


# --- detectors ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Detector:
    kind: str
    pattern: re.Pattern
    validate: Callable[[str], bool] | None = None
    group: int = 0
    # Hard identifiers: their presence alone can mark an item sensitive.
    hard: bool = False


def _d(kind, pattern, validate=None, group=0, flags=0, hard=False) -> Detector:
    return Detector(kind, re.compile(pattern, flags), validate, group, hard)


# Order is priority: earlier detectors win when spans overlap.
DETECTORS: tuple[Detector, ...] = (
    _d("PRIVATE_KEY",
       r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
       hard=True),
    _d("SECRET",
       r"\b(?:sk-ant-[A-Za-z0-9_-]{20,}|sk-(?:proj-)?[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}"
       r"|gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,}|xox[abprs]-[A-Za-z0-9-]{10,}"
       r"|AIza[0-9A-Za-z_-]{35}"
       r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})",
       hard=True),
    _d("SECRET", r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)", hard=True),
    _d("SECRET",
       r"(?i)\b(?:password|passwd|pwd|passcode|pin|otp|api[_ ]?key|secret)\b\s*(?:is\s*)?[:=]\s*(\S+)",
       group=1, hard=True),
    _d("EMAIL", r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"),
    _d("IBAN", r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]){11,30}\b", iban_ok, hard=True),
    _d("CRYPTO", r"\b0x[a-fA-F0-9]{40}\b"),
    _d("CRYPTO", r"\bbc1[ac-hj-np-z02-9]{11,71}\b"),
    _d("CRYPTO", r"\b[13][a-km-zA-HJ-NP-Z1-9]{25,34}\b", _mixed_base58),
    _d("CARD", r"(?<![\w-])(?:\d[ -]?){12,18}\d(?![\w-])", luhn_ok, hard=True),
    _d("AADHAAR", r"(?<!\d)[2-9]\d{3}[ -]?\d{4}[ -]?\d{4}(?!\d)", verhoeff_ok, hard=True),
    _d("SSN", r"\b(?!000|666|9\d\d)\d{3}[- ](?!00)\d{2}[- ](?!0000)\d{4}\b", hard=True),
    _d("SSN", r"(?i)\b(?:ssn|social security(?: number| no\.?)?)\s*[:#]?\s*(\d{9})\b",
       group=1, hard=True),
    _d("PAN", r"\b[A-Z]{3}[ABCFGHLJPTK][A-Z]\d{4}[A-Z]\b", hard=True),
    _d("GOV_ID",
       r"(?i)\b(?:passport|driver'?s?\s+licen[cs]e|licen[cs]e\s+(?:no|number)|national\s+id"
       r"|voter\s+id|tax\s+id|tin|ein)\b(?:\s*(?:no|number|#)\.?)?\s*[:#]?\s*"
       r"([A-Z0-9][A-Z0-9-]{5,14})\b",
       _has_digit, group=1, hard=True),
    _d("IP", r"\b(?:\d{1,3}\.){3}\d{1,3}\b", _ip_ok),
    _d("IP", r"(?i)(?<![\w:])(?:[0-9a-f]{1,4}:){2,7}(?::|[0-9a-f]{1,4})(?:[0-9a-f:]*)(?![\w:])",
       lambda v: ":" in v and v.count(":") >= 2 and _ip_ok(v) and not re.fullmatch(r"[\d:]+", v)),
    # Indian mobile numbers are often typed with no "+91" and no spaces: 10 digits starting
    # 6-9, optionally prefixed by 91 or 0. Unix timestamps (starting 1) are unaffected.
    _d("PHONE", r"(?<![\w+@])(?:91|0)?[6-9]\d{9}(?!\w)"),
    _d("PHONE", r"(?<![\w+])\+?\(?\d[\d\s().-]{6,18}\d(?!\w)", _phone_ok),
)

HARD_KINDS = frozenset(d.kind for d in DETECTORS if d.hard)
PLACEHOLDER = re.compile(r"\[[A-Z_]+_\d+\][.,;:!?)]*")


@dataclass(frozen=True)
class Finding:
    kind: str
    start: int
    end: int
    value: str


def scan(text: str, detectors: Iterable[Detector] = DETECTORS) -> list[Finding]:
    """All non-overlapping findings, highest-priority detector first on conflicts."""
    taken: list[Finding] = []
    for det in detectors:
        for m in det.pattern.finditer(text):
            start, end = m.span(det.group)
            value = m.group(det.group)
            if start == end:
                continue
            # Trim trailing separators swallowed by permissive patterns.
            stripped = value.rstrip(" .-(")
            end -= len(value) - len(stripped)
            value = stripped
            if PLACEHOLDER.fullmatch(value):
                continue  # already redacted; keeps redact() idempotent
            if det.validate and not det.validate(value):
                continue
            if any(start < f.end and f.start < end for f in taken):
                continue
            taken.append(Finding(det.kind, start, end, value))
    return sorted(taken, key=lambda f: f.start)


# --- SafeText -------------------------------------------------------------------------------

_MINT = object()


class SafeText:
    """Text that has passed through the redactor. Construct only via Redactor.redact()."""

    __slots__ = ("text", "kinds")

    def __init__(self, text: str, kinds: frozenset[str] = frozenset(), *, _mint: object = None):
        if _mint is not _MINT:
            raise TypeError("SafeText can only be created by Redactor.redact()")
        self.text = text
        self.kinds = kinds

    def __add__(self, other: "SafeText") -> "SafeText":
        if not isinstance(other, SafeText):
            raise TypeError("can only concatenate SafeText with SafeText")
        return SafeText(self.text + other.text, self.kinds | other.kinds, _mint=_MINT)

    def __str__(self) -> str:
        return self.text

    def __repr__(self) -> str:
        return f"SafeText({self.text[:40]!r}{'…' if len(self.text) > 40 else ''})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, SafeText) and other.text == self.text

    def __hash__(self) -> int:
        return hash(self.text)

    def __len__(self) -> int:
        return len(self.text)


class DeniedContent(ValueError):
    """Raised when text mentions a user deny-term and must not be processed further."""


class Redactor:
    def __init__(self, deny_terms: Iterable[str] = ()):
        terms = sorted({t.strip() for t in deny_terms if t.strip()}, key=len, reverse=True)
        self._deny = (
            re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, terms)) + r")(?!\w)", re.I)
            if terms else None
        )

    def denied_term(self, text: str) -> str | None:
        """The first user deny-term found in text, if any."""
        if self._deny is None:
            return None
        m = self._deny.search(text)
        return m.group(0) if m else None

    def has_hard_identifier(self, text: str) -> bool:
        return any(f.kind in HARD_KINDS for f in scan(text))

    def redact(self, text: str) -> SafeText:
        """Replace every finding with a numbered placeholder ([EMAIL_1], [PHONE_2], …).

        The same value always gets the same placeholder within one call, so a model can still
        tell that two mentions refer to the same thing. Raises DeniedContent if the text
        mentions a deny-term: such content must be dropped, not merely redacted.
        """
        term = self.denied_term(text)
        if term is not None:
            raise DeniedContent("mentions a deny-term")
        findings = scan(text)
        numbering: dict[tuple[str, str], str] = {}
        counters: dict[str, int] = {}
        out: list[str] = []
        pos = 0
        for f in findings:
            key = (f.kind, _normalise(f.kind, f.value))
            if key not in numbering:
                counters[f.kind] = counters.get(f.kind, 0) + 1
                numbering[key] = f"[{f.kind}_{counters[f.kind]}]"
            out.append(text[pos:f.start])
            out.append(numbering[key])
            pos = f.end
        out.append(text[pos:])
        return SafeText("".join(out), frozenset(f.kind for f in findings), _mint=_MINT)


def _normalise(kind: str, value: str) -> str:
    if kind in ("PHONE", "CARD", "AADHAAR", "SSN"):
        return _digits(value)
    return value.lower() if kind == "EMAIL" else value
