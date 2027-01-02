# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""OMN-24676 AC8: the pinned omnimarket loads a quota rule with a reset time zone.

A quota code rule may name the time zone of a reset that states no offset. The
rule model forbids unknown keys, so the omnimarket the plugin locks has to know
the key before any delivered rule may carry it.
"""

from __future__ import annotations

import pytest
from omnimarket.models.delegation.wire.model_bifrost_delegation_config import (
    ModelQuotaCodeRule,
)
from pydantic import ValidationError

pytestmark = pytest.mark.unit

_KEY = "naive_reset_timezone"
_RULE = {
    "code": "1310",
    "disposition": "disable_until_reset",
    "reset_from": "message_reset_timestamp",
}


def _refusal(extra: dict[str, str]) -> list[tuple[str, tuple[int | str, ...]]]:
    with pytest.raises(ValidationError) as caught:
        ModelQuotaCodeRule.model_validate({**_RULE, **extra})
    return [(error["type"], error["loc"]) for error in caught.value.errors()]


def test_a_rule_naming_the_reset_time_zone_loads() -> None:
    rule = ModelQuotaCodeRule.model_validate({**_RULE, _KEY: "Asia/Shanghai"})

    assert rule.code == "1310"


def test_an_unknown_zone_is_refused_for_its_value() -> None:
    refusal = _refusal({_KEY: "Not/AZone"})

    assert refusal
    assert "extra_forbidden" not in [kind for kind, _ in refusal]


def test_a_misspelt_key_is_refused() -> None:
    assert _refusal({"naive_reset_zone": "Asia/Shanghai"}) == [
        ("extra_forbidden", ("naive_reset_zone",))
    ]
