# SPDX-License-Identifier: Apache-2.0
"""Check the site builder's Compose settings without a container engine."""

from pathlib import Path

import yaml


def test_site_builder_compose_settings() -> None:
    path = Path(__file__).resolve().parents[1] / "compose.yaml"
    compose = yaml.safe_load(path.read_text(encoding="utf-8"))
    service = compose["services"]["reach-around"]

    assert service["build"] == {"context": ".", "dockerfile": "Containerfile"}
    assert service["network_mode"] == "none"
    # This is a container mount specification, not a host temporary file.
    assert service["tmpfs"] == ["/tmp:rw,noexec,nosuid,nodev,size=64m"]  # noqa: S108
