# SPDX-License-Identifier: Apache-2.0
"""Deterministic, owner-reviewed outreach drafts. No messages are sent."""

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from reach_around.kit.measures_file import load_measures_for_build
from reach_around.kit.output import write_private
from reach_around.sponsor.ratecard import RateCard

_NUMBER = re.compile(
    r"(?<!\w)[+-]?(?:\d[\d,]*(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?|(?<=\w)\d[\d,]*(?:\.\d+)?(?:[eE][+-]?\d+)?"
)
_TEXT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.txt")
_NUMBER_WORDS = re.compile(
    r"\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|"
    r"thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|"
    r"billion|dozen|first|second|third|fourth|fifth|sixth|seventh|eighth|"
    r"ninth|tenth|once|twice|thrice|double|triple|quadruple|half|quarter|"
    r"(?:one|two|three|four|five|six|seven|eight|nine|ten|hundred|thousand|"
    r"million|multi)[- ]?fold)\b",
    re.IGNORECASE,
)
_NOTE_START = "--- Owner notes ---"
_NOTE_END = "--- End owner notes ---"
_HEADERS = {_NOTE_START, _NOTE_END, "What this draft used:", "Claims and sources:"}
_MODEL_START = "--- Model prose ---"
_MODEL_END = "--- End model prose ---"
_MODEL_HEADERS = _HEADERS | {
    _MODEL_START,
    _MODEL_END,
    "Subject:",
    "Caution:",
    "Cautions:",
    "Bcc:",
    "To:",
    "From:",
}
_MODEL_SCHEME = re.compile(
    r"\b(?:https?|data|javascript|mailto|ftp|file|ws|wss|ssh|tel)\s*:",
    re.IGNORECASE,
)
_MODEL_DOMAIN = re.compile(r"\w+\.[a-z]{2,}\b", re.IGNORECASE)
_MODEL_PUNCTUATION = frozenset(" .,;:!?'\"()-\n")
CAUTION = (
    "Caution: Check the current rules before sending cold outreach. "
    "Requirements vary by jurisdiction; this note is not legal advice."
)


@dataclass(frozen=True)
class NumberSource:
    label: str
    value: str


@dataclass(frozen=True)
class Draft:
    subject: str
    body: str
    used: tuple[str, ...]
    claims: tuple[NumberSource, ...]
    measures_path: Path
    gated_dir: Path
    rate_card: RateCard
    brand: str
    category: str
    notes: str
    sender: str
    opt_out: str
    model_text: str | None = None


def _sources(
    measures_path: Path, gated_dir: Path, rate_card: RateCard
) -> dict[str, NumberSource]:
    rows = load_measures_for_build(measures_path, gated_dir)["measures"]
    sources = {}
    for row in rows:
        if row["value"] is None:
            continue
        key = f"measure:{row['platform']}:{row['key']}"
        value = Decimal(row["value"])
        if row["unit"] == "percent":
            value /= 10
        if key in sources:
            raise ValueError("duplicate measure entry")
        sources[key] = NumberSource(key, str(value))

    def collect(value: Any, path: str) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                collect(child, f"{path}:{key}")
        elif isinstance(value, list):
            for child in value:
                if isinstance(child, dict) and isinstance(child.get("id"), str):
                    collect(child, f"{path}:{child['id']}")
        elif isinstance(value, (Decimal, int)) and not isinstance(value, bool):
            sources[path] = NumberSource(path, str(value))

    collect(rate_card.model_dump(), "rate_card")
    return sources


def check_numbers(text: str, sources: tuple[NumberSource, ...]) -> tuple[str, ...]:
    """Return numeric tokens without an exact source value."""
    allowed = {source.value for source in sources}
    return tuple(token for token in _NUMBER.findall(text) if token not in allowed)


def _validate_text(name: str, value: str, *, multiline: bool = False) -> None:
    normalized = unicodedata.normalize("NFKC", value)
    if any(
        unicodedata.category(char).startswith("N") for char in normalized + value
    ) or _NUMBER_WORDS.search(normalized):
        raise ValueError(f"{name} contains numbers; use a structured source entry")
    if any(
        (
            unicodedata.category(char).startswith("C")
            and not (multiline and char == "\n")
        )
        or unicodedata.category(char) in {"Zl", "Zp"}
        for char in normalized
    ):
        raise ValueError(f"{name} contains a control character")
    if normalized != value:
        raise ValueError(f"{name} changes under Unicode normalization")
    if multiline and any(line.strip() in _HEADERS for line in value.splitlines()):
        raise ValueError("notes contain a reserved section header")


def draft(
    *,
    brand: str,
    category: str,
    notes: str,
    sender: str,
    opt_out: str,
    measures_path: Path,
    gated_dir: Path,
    rate_card: RateCard,
    entries: list[str],
) -> Draft:
    """Build a pitch from owner text and entries read from the kit and card."""
    if not all(value.strip() for value in (brand, category, sender, opt_out)):
        raise ValueError("brand, category, sender and opt-out wording are required")
    for name, value in (
        ("brand", brand),
        ("category", category),
        ("notes", notes),
        ("sender", sender),
        ("opt_out", opt_out),
    ):
        _validate_text(name, value, multiline=name == "notes")
    available = _sources(measures_path, gated_dir, rate_card)
    try:
        claims = tuple(available[key] for key in entries)
    except KeyError as exc:
        raise ValueError("unknown measure or rate card entry") from exc
    rendered_notes = "\n".join(f"| {line}" for line in notes.split("\n"))
    details = "\n".join(f"{entry.label}: {entry.value}" for entry in claims)
    subject = f"Partnership idea for {brand}"
    body = (
        f"Hello {brand},\n\nI would like to discuss a partnership in {category}."
        f"\n{_NOTE_START}\n{rendered_notes}\n{_NOTE_END}\n\n{details}\n\n{sender}\n{opt_out}"
    )
    used = (
        "brand",
        "category",
        "owner notes",
        "sender",
        "opt-out wording",
        *(entry.label for entry in claims),
    )
    if check_numbers(
        "\n".join(
            (
                subject,
                brand,
                category,
                notes,
                sender,
                opt_out,
                *(entry.value for entry in claims),
                CAUTION,
            )
        ),
        claims,
    ):
        raise ValueError("draft contains numbers without a measure or rate card entry")
    return Draft(
        subject,
        body,
        used,
        claims,
        measures_path,
        gated_dir,
        rate_card,
        brand,
        category,
        notes,
        sender,
        opt_out,
    )


def model_result(template: Draft, text: str) -> Draft:
    """Attach untrusted model prose to an already validated template."""
    from dataclasses import replace

    if not text.strip() or len(text) > 20000:
        raise ValueError("invalid model draft structure")
    if (
        unicodedata.normalize("NFKC", text) != text
        or any(
            (unicodedata.category(c).startswith("C") and c != "\n")
            or unicodedata.category(c) in {"Zl", "Zp"}
            or (unicodedata.category(c).startswith("N") and c not in "0123456789")
            for c in text
        )
        or _NUMBER_WORDS.search(text)
    ):
        raise ValueError("invalid model draft structure")
    headers = tuple(
        " ".join(unicodedata.normalize("NFKC", h).casefold().split())
        for h in _MODEL_HEADERS
    )
    if any(
        " ".join(unicodedata.normalize("NFKC", line).casefold().split()).startswith(
            headers
        )
        for line in text.splitlines()
    ):
        raise ValueError("invalid model draft structure")
    if (
        any(
            not (
                unicodedata.category(c).startswith("L")
                or c in "0123456789"
                or c in _MODEL_PUNCTUATION
                or c in "%$"
            )
            for c in text
        )
        or _MODEL_SCHEME.search(text)
        or _MODEL_DOMAIN.search(text)
        or re.search(r":(?! )", text)
        or re.search(r"\$(?![0-9])|(?<![0-9])%", text)
    ):
        raise ValueError("invalid model draft structure")
    if check_numbers(text, template.claims):
        raise ValueError("draft contains numbers without a measure or rate card entry")
    rendered = "\n".join(f"| {line}" for line in text.split("\n"))
    return replace(
        template,
        body=f"{_MODEL_START}\n{rendered}\n{_MODEL_END}\n\n{template.sender}\n{template.opt_out}",
        model_text=text,
    )


def write_draft(name: str, result: Draft, *, out_dir: Path) -> None:
    """Write the draft and its verified provenance to a local file for review."""
    rebuilt = draft(
        brand=result.brand,
        category=result.category,
        notes=result.notes,
        sender=result.sender,
        opt_out=result.opt_out,
        measures_path=result.measures_path,
        gated_dir=result.gated_dir,
        rate_card=result.rate_card,
        entries=[entry.label for entry in result.claims],
    )
    if result.model_text is not None:
        rebuilt = model_result(rebuilt, result.model_text)
    if (result.subject, result.body, result.used, result.claims) != (
        rebuilt.subject,
        rebuilt.body,
        rebuilt.used,
        rebuilt.claims,
    ):
        raise ValueError("draft rendered fields do not match validated inputs")
    available = _sources(result.measures_path, result.gated_dir, result.rate_card)
    if any(available.get(entry.label) != entry for entry in result.claims):
        raise ValueError("draft claims do not match current source entries")
    claims = "\n".join(f"{entry.label}: {entry.value}" for entry in result.claims)
    content = (
        f"Subject: {result.subject}\n\n{result.body}\n\n"
        f"What this draft used:\n"
        + "\n".join(result.used)
        + f"\n\nClaims and sources:\n{claims}\n\n{CAUTION}\n"
    )
    if check_numbers(
        "\n".join(
            (
                result.subject,
                result.brand,
                result.category,
                result.notes,
                result.sender,
                result.opt_out,
                *(entry.value for entry in result.claims),
                CAUTION,
            )
        ),
        result.claims,
    ):
        raise ValueError("draft contains numbers without a measure or rate card entry")
    write_private(
        out_dir, name, content.encode("utf-8"), overwrite=True, pattern=_TEXT_NAME
    )
