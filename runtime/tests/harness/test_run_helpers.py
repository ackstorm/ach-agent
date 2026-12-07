# SPDX-License-Identifier: Apache-2.0
import base64
import json
from datetime import UTC, datetime

from ach_runtime.harness.run import token_expiry


def _jwt(claims: dict) -> str:
    part = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJub25lIn0.{part}.sig"


def test_token_expiry_reads_a_jwt_exp() -> None:
    assert token_expiry(_jwt({"exp": 1_800_000_000})) == datetime.fromtimestamp(1_800_000_000, tz=UTC)


def test_token_expiry_is_none_for_keys_and_garbage() -> None:
    assert token_expiry("ek-abc123") is None
    assert token_expiry("a.b.c") is None
    assert token_expiry(_jwt({"sub": "no-exp"})) is None
