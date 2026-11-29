"""Identity resolution tests — Codex via JWT."""
import pytest

from acctsw.identity import claude_profile_email, live_email
from acctsw.credlocations import codex_jwt_email
from tests.conftest import make_claude_blob, make_codex_blob


def test_codex_live_email_from_jwt(ctx):
    ctx.cred["codex"].set_live(make_codex_blob("a@x.com"))
    assert live_email(ctx, "codex") == "a@x.com"


def test_codex_live_email_none_without_creds(ctx):
    assert live_email(ctx, "codex") is None


@pytest.mark.parametrize("blob", [
    "[]",
    '"not an auth object"',
    '{"tokens": []}',
    '{"tokens": "not an object"}',
    '{"tokens": {"id_token": []}}',
    '{"tokens": {"id_token": "header.W10.sig"}}',
    '{"tokens": {"id_token": "header.W1siaHR0cHM6Ly9hcGkub3BlbmFpLmNvbS9hdXRoIl0.sig"}}',
])
def test_codex_jwt_email_rejects_valid_json_with_a_wrong_shape(blob):
    assert codex_jwt_email(blob) is None


def test_claude_profile_email_stub_always_returns_none():
    """claude_profile_email is stubbed in step 4; it must always return None."""
    assert claude_profile_email(make_claude_blob()) is None
    assert claude_profile_email(make_claude_blob(), get=lambda *_: (200, '{"account":{"email":"c@x.com"}}')) is None
