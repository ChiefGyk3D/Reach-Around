# SPDX-License-Identifier: Apache-2.0
"""Owner-side AI policy and crash-safe spend reservations. No provider transport."""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from uuid import uuid4


class Refused(ValueError):
    """A request is not permitted by policy."""


@dataclass(frozen=True)
class AIConfig:
    enabled: bool = False
    allow_gated_to_hosted: bool = False
    monthly_cap: Decimal = Decimal("5")


@dataclass(frozen=True)
class Provider:
    name: str
    input_price: Decimal
    output_price: Decimal
    monthly_cap: Decimal = Decimal("5")
    per_call_cap: Decimal = Decimal("0.10")


@dataclass(frozen=True)
class InputData:
    """Only explicitly classified owner data can enter this boundary."""

    public: tuple[str, ...] = ()
    gated: tuple[str, ...] = ()

    def for_hosted(self, config: AIConfig) -> tuple[str, ...]:
        return self.public + (self.gated if config.allow_gated_to_hosted else ())


def _money(value: Decimal, *, positive: bool = False) -> None:
    if (
        not isinstance(value, Decimal)
        or not value.is_finite()
        or value < 0
        or (positive and value == 0)
    ):
        raise Refused("invalid cost configuration")


class Ledger:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _lock(self) -> Iterator[None]:
        try:
            self.path.parent.mkdir(mode=0o700, exist_ok=True)
            directory = os.open(
                self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            )
            try:
                info = os.fstat(directory)
                # Same-identity tampering is outside the solo-owner threat model.
                if info.st_uid != os.getuid() or info.st_mode & 0o022:
                    raise Refused("unsafe ledger directory")
                fd = os.open(
                    self.path.name + ".lock",
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                    0o600,
                    dir_fd=directory,
                )
            finally:
                os.close(directory)
        except OSError as exc:
            raise Refused("ledger unavailable or invalid") from exc
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("invalid lock")
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _read(self) -> list[dict[str, Any]]:
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return []
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise ValueError("invalid ledger")
            rows = []
            for line in f:
                row = json.loads(line)
                if set(row) not in (
                    {"id", "month", "provider", "cost"},
                    {"id", "month", "provider", "cost", "settled"},
                ):
                    raise ValueError("invalid ledger")
                if (
                    not re.fullmatch(r"[a-f0-9]{32}", row["id"])
                    or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", row["month"])
                    or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", row["provider"])
                ):
                    raise ValueError("invalid ledger")
                if "settled" in row and type(row["settled"]) is not bool:
                    raise ValueError("invalid ledger")
                _money(Decimal(row["cost"]))
                rows.append(row)
            if len({r["id"] for r in rows}) != len(rows):
                raise ValueError("invalid ledger")
            return rows

    def _write(self, rows: list[dict[str, Any]]) -> None:
        fd, name = tempfile.mkstemp(prefix=".ai-ledger-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                for row in rows:
                    f.write(json.dumps(row, separators=(",", ":")) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(name, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def usage(self) -> dict[str, tuple[int, Decimal]]:
        month = datetime.now(UTC).strftime("%Y-%m")
        try:
            with self._lock():
                rows = self._read()
        except (OSError, ValueError, KeyError, TypeError, InvalidOperation) as exc:
            if isinstance(exc, Refused):
                raise
            raise Refused("ledger unavailable or invalid") from exc
        totals: dict[str, tuple[int, Decimal]] = {}
        for row in rows:
            if row["month"] == month:
                count, total = totals.get(row["provider"], (0, Decimal(0)))
                totals[row["provider"]] = (count + 1, total + Decimal(row["cost"]))
        return totals

    def reserve(
        self,
        config: AIConfig,
        provider: Provider,
        input_tokens: int,
        max_output_tokens: int,
    ) -> str:
        if config.enabled is not True or os.environ.get("REACH_AROUND_AI_DISABLED"):
            raise Refused("AI disabled")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", provider.name):
            raise Refused("invalid provider")
        for value in (provider.input_price, provider.output_price):
            _money(value, positive=True)
        for value in (provider.monthly_cap, provider.per_call_cap):
            _money(value)
        if (
            type(input_tokens) is not int
            or type(max_output_tokens) is not int
            or input_tokens < 0
            or max_output_tokens <= 0
        ):
            raise Refused("invalid token limit")
        estimate = (
            input_tokens * provider.input_price
            + max_output_tokens * provider.output_price
        ) / Decimal(1000000)
        if estimate > provider.per_call_cap:
            raise Refused("per-call cap exceeded")
        month = datetime.now(UTC).strftime("%Y-%m")
        try:
            with self._lock():
                rows = self._read()
                spent = sum(
                    (
                        Decimal(r["cost"])
                        for r in rows
                        if r["month"] == month and r["provider"] == provider.name
                    ),
                    Decimal(0),
                )
                if spent + estimate > provider.monthly_cap:
                    raise Refused("monthly cap exceeded")
                ident = uuid4().hex
                rows.append(
                    {
                        "id": ident,
                        "month": month,
                        "provider": provider.name,
                        "cost": str(estimate),
                        "settled": False,
                    }
                )
                self._write(rows)
                return ident
        except (OSError, ValueError, KeyError, TypeError, InvalidOperation) as exc:
            if isinstance(exc, Refused):
                raise
            raise Refused("ledger unavailable or invalid") from exc

    def settle(self, ident: str, actual: Decimal) -> None:
        _money(actual)
        try:
            with self._lock():
                rows = self._read()
                row = next((r for r in rows if r["id"] == ident), None)
                if (
                    row is None
                    or row.get("settled", False)
                    or actual > Decimal(row["cost"])
                ):
                    raise Refused("invalid settlement")
                row["cost"] = str(actual)
                row["settled"] = True
                self._write(rows)
        except (OSError, ValueError, KeyError, TypeError, InvalidOperation) as exc:
            if isinstance(exc, Refused):
                raise
            raise Refused("ledger unavailable or invalid") from exc
