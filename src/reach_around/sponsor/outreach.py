# SPDX-License-Identifier: Apache-2.0
"""Deterministic, owner-reviewed outreach drafts. No messages are sent."""

from dataclasses import dataclass
from pathlib import Path
import re

# Keep numeric tokens intact, including formatted, decimal, and signed values.
_NUMBER = re.compile(r'(?<!\w)[+-]?\d[\d,]*(?:\.\d+)?|(?<=\w)\d[\d,]*(?:\.\d+)?')
CAUTION = ("Caution: Check the current rules before sending cold outreach. "
           "Requirements vary by jurisdiction; this note is not legal advice.")


@dataclass(frozen=True)
class NumberSource:
    """An exact number and its measure or rate card entry label."""
    label: str
    value: str

    def __post_init__(self) -> None:
        if not self.label.strip() or not _NUMBER.fullmatch(self.value):
            raise ValueError("a source needs a label and a numeric value")


@dataclass(frozen=True)
class Draft:
    subject: str
    body: str
    used: tuple[str, ...]
    claims: tuple[NumberSource, ...]


def check_numbers(text: str, sources: list[NumberSource] | tuple[NumberSource, ...]) -> tuple[str, ...]:
    """Return numeric tokens without an exact supplied source value."""
    allowed = {source.value for source in sources}
    return tuple(token for token in _NUMBER.findall(text) if token not in allowed)


def draft(*, brand: str, category: str, notes: str, sender: str, opt_out: str,
          sources: list[NumberSource]) -> Draft:
    """Build a pitch from owner-entered text and explicitly identified entries."""
    if not all(value.strip() for value in (brand, category, sender, opt_out)):
        raise ValueError("brand, category, sender and opt-out wording are required")
    claims = tuple(sources)
    details = '\n'.join(f'{entry.label}: {entry.value}' for entry in claims)
    subject = f'Partnership idea for {brand}'
    body = (f'Hello {brand},\n\nI would like to discuss a partnership in {category}.'
            f'\n{notes}\n\n{details}\n\n{sender}\n{opt_out}')
    used = ('brand', 'category', 'owner notes', 'sender', 'opt-out wording',
            *(entry.label for entry in claims))
    if check_numbers('\n'.join((subject, body, *used, CAUTION)), claims):
        raise ValueError('draft contains numbers without a measure or rate card entry')
    return Draft(subject, body, used, claims)


def write_draft(path: Path, result: Draft) -> None:
    """Write the draft and its provenance to a local file for owner review."""
    claims = '\n'.join(f'{entry.label}: {entry.value}' for entry in result.claims)
    content = (f'Subject: {result.subject}\n\n{result.body}\n\n'
               f'What this draft used:\n' + '\n'.join(result.used) +
               f'\n\nClaims and sources:\n{claims}\n\n{CAUTION}\n')
    if check_numbers(content, result.claims):
        raise ValueError('draft contains numbers without a measure or rate card entry')
    path.write_text(content, encoding='utf-8')
