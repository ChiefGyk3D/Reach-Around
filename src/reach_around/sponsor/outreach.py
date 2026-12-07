# SPDX-License-Identifier: Apache-2.0
"""Deterministic, owner-reviewed outreach drafts. No messages are sent."""

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
import re

from reach_around.kit.measures_file import load_measures_for_build
from reach_around.sponsor.ratecard import RateCard

_NUMBER = re.compile(r'(?<!\w)[+-]?\d[\d,]*(?:\.\d+)?|(?<=\w)\d[\d,]*(?:\.\d+)?')
CAUTION = ("Caution: Check the current rules before sending cold outreach. "
           "Requirements vary by jurisdiction; this note is not legal advice.")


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


def _sources(measures_path: Path, gated_dir: Path, rate_card: RateCard) -> dict[str, NumberSource]:
    rows = load_measures_for_build(measures_path, gated_dir)['measures']
    sources = {}
    for row in rows:
        if row['value'] is None:
            continue
        key = f"measure:{row['platform']}:{row['key']}"
        value = Decimal(row['value'])
        if row['unit'] == 'percent':
            value /= 10
        if key in sources:
            raise ValueError('duplicate measure entry')
        sources[key] = NumberSource(key, str(value))

    def collect(value, path):
        if isinstance(value, dict):
            for key, child in value.items():
                collect(child, f'{path}:{key}')
        elif isinstance(value, list):
            for child in value:
                if isinstance(child, dict) and isinstance(child.get('id'), str):
                    collect(child, f"{path}:{child['id']}")
        elif isinstance(value, (Decimal, int)) and not isinstance(value, bool):
            sources[path] = NumberSource(path, str(value))

    collect(rate_card.model_dump(), 'rate_card')
    return sources


def check_numbers(text: str, sources: tuple[NumberSource, ...]) -> tuple[str, ...]:
    """Return numeric tokens without an exact source value."""
    allowed = {source.value for source in sources}
    return tuple(token for token in _NUMBER.findall(text) if token not in allowed)


def draft(*, brand: str, category: str, notes: str, sender: str, opt_out: str,
          measures_path: Path, gated_dir: Path, rate_card: RateCard,
          entries: list[str]) -> Draft:
    """Build a pitch from owner text and entries read from the kit and card."""
    if not all(value.strip() for value in (brand, category, sender, opt_out)):
        raise ValueError('brand, category, sender and opt-out wording are required')
    available = _sources(measures_path, gated_dir, rate_card)
    try:
        claims = tuple(available[key] for key in entries)
    except KeyError as exc:
        raise ValueError('unknown measure or rate card entry') from exc
    details = '\n'.join(f'{entry.label}: {entry.value}' for entry in claims)
    subject = f'Partnership idea for {brand}'
    body = (f'Hello {brand},\n\nI would like to discuss a partnership in {category}.'
            f'\n{notes}\n\n{details}\n\n{sender}\n{opt_out}')
    used = ('brand', 'category', 'owner notes', 'sender', 'opt-out wording',
            *(entry.label for entry in claims))
    if check_numbers('\n'.join((subject, body, *used, CAUTION)), claims):
        raise ValueError('draft contains numbers without a measure or rate card entry')
    return Draft(subject, body, used, claims, measures_path, gated_dir, rate_card)


def write_draft(path: Path, result: Draft) -> None:
    """Write the draft and its verified provenance to a local file for review."""
    available = _sources(result.measures_path, result.gated_dir, result.rate_card)
    if any(available.get(entry.label) != entry for entry in result.claims):
        raise ValueError('draft claims do not match current source entries')
    claims = '\n'.join(f'{entry.label}: {entry.value}' for entry in result.claims)
    content = (f'Subject: {result.subject}\n\n{result.body}\n\n'
               f'What this draft used:\n' + '\n'.join(result.used) +
               f'\n\nClaims and sources:\n{claims}\n\n{CAUTION}\n')
    if check_numbers(content, result.claims):
        raise ValueError('draft contains numbers without a measure or rate card entry')
    path.write_text(content, encoding='utf-8')
