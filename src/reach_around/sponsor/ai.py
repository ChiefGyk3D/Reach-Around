# SPDX-License-Identifier: Apache-2.0
"""Owner-side AI policy and crash-safe spend reservations. No provider transport."""

from __future__ import annotations

import fcntl
import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4


class Refused(ValueError):
    """A request is not permitted by policy."""


@dataclass(frozen=True)
class AIConfig:
    enabled: bool = False
    allow_gated_to_hosted: bool = False
    monthly_cap: Decimal = Decimal('5')


@dataclass(frozen=True)
class Provider:
    name: str
    input_price: Decimal
    output_price: Decimal
    monthly_cap: Decimal = Decimal('5')
    per_call_cap: Decimal = Decimal('0.10')


@dataclass(frozen=True)
class InputData:
    """Only explicitly classified owner data can enter this boundary."""
    public: tuple[str, ...] = ()
    gated: tuple[str, ...] = ()

    def for_hosted(self, config: AIConfig) -> tuple[str, ...]:
        return self.public + (self.gated if config.allow_gated_to_hosted else ())


def _money(value: Decimal, *, positive: bool = False) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0 or (positive and value == 0):
        raise Refused('invalid cost configuration')


class Ledger:
    def __init__(self, path: Path):
        self.path = path

    def _read(self, f):
        f.seek(0)
        rows = []
        for line in f:
            row = json.loads(line)
            if set(row) != {'id', 'month', 'provider', 'cost'}:
                raise ValueError('invalid ledger')
            if not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', row['provider']):
                raise ValueError('invalid ledger')
            cost = Decimal(row['cost'])
            _money(cost)
            rows.append(row)
        return rows

    def usage(self):
        month = datetime.now(UTC).strftime('%Y-%m')
        try:
            with self.path.open('r', encoding='utf-8') as f:
                fcntl.flock(f, fcntl.LOCK_SH)
                rows = self._read(f)
        except FileNotFoundError:
            return {}
        totals = {}
        for row in rows:
            if row['month'] == month:
                count, total = totals.get(row['provider'], (0, Decimal(0)))
                totals[row['provider']] = (count + 1, total + Decimal(row['cost']))
        return totals

    def reserve(self, config: AIConfig, provider: Provider, input_tokens: int, max_output_tokens: int) -> str:
        if not config.enabled or os.environ.get('REACH_AROUND_AI_DISABLED'):
            raise Refused('AI disabled')
        if not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', provider.name):
            raise Refused('invalid provider')
        for value in (provider.input_price, provider.output_price):
            _money(value, positive=True)
        for value in (provider.monthly_cap, provider.per_call_cap):
            _money(value)
        if type(input_tokens) is not int or type(max_output_tokens) is not int or input_tokens < 0 or max_output_tokens <= 0:
            raise Refused('invalid token limit')
        estimate = (input_tokens * provider.input_price + max_output_tokens * provider.output_price) / Decimal(1000000)
        if estimate > provider.per_call_cap:
            raise Refused('per-call cap exceeded')
        month = datetime.now(UTC).strftime('%Y-%m')
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'r+', encoding='utf-8') as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                rows = self._read(f)
                spent = sum((Decimal(r['cost']) for r in rows if r['month'] == month and r['provider'] == provider.name), Decimal(0))
                if spent + estimate > provider.monthly_cap:
                    raise Refused('monthly cap exceeded')
                ident = uuid4().hex
                f.seek(0, os.SEEK_END)
                f.write(json.dumps({'id': ident, 'month': month, 'provider': provider.name, 'cost': str(estimate)}) + '\n')
                f.flush()
                os.fsync(f.fileno())
                return ident
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise Refused('ledger unavailable or invalid') from exc
