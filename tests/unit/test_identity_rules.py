"""Unit tests for src/apps/user/identity.py — provider enum, subject
normalisation and the vote-eligibility provider set."""

from __future__ import annotations

import pytest

from src.apps.user.identity import (
    IdentityProvider,
    normalize_subject,
    vote_eligible_providers,
)
from src.apps.user.schemas import (
    LoginEmailRequest,
    LoginPhoneRequest,
    SendEmailCodeRequest,
    SendSmsCodeRequest,
    UpdateEmailRequest,
    UpdatePhoneRequest,
)


def test_provider_values_are_stable_strings() -> None:
    # These strings are persisted in user_identity.provider and guarded by a
    # CHECK constraint — renaming one is a schema change.
    assert {p.value for p in IdentityProvider} == {"email", "phone", "qq", "thbwiki"}
    assert str(IdentityProvider.EMAIL) == "email"


@pytest.mark.parametrize(
    "provider, raw, expected",
    [
        (IdentityProvider.EMAIL, "  Alice@Example.COM ", "alice@example.com"),
        (IdentityProvider.PHONE, " 13800000001 ", "13800000001"),
        (IdentityProvider.PHONE, "+8613800000001", "13800000001"),
        (IdentityProvider.PHONE, "+86 13800000001", "13800000001"),
        (IdentityProvider.QQ, "OpenID-MixedCase", "OpenID-MixedCase"),
        (IdentityProvider.THBWIKI, " 42 ", " 42 "),
    ],
)
def test_normalize_subject(provider, raw, expected) -> None:
    assert normalize_subject(provider, raw) == expected


def test_normalize_subject_rejects_empty() -> None:
    with pytest.raises(ValueError):
        normalize_subject(IdentityProvider.EMAIL, "   ")


@pytest.mark.parametrize("schema, extras", [
    (SendEmailCodeRequest, {}),
    (LoginEmailRequest, {"verify_code": "123456"}),
    (UpdateEmailRequest, {"user_token": "fixture", "verify_code": "123456"}),
])
def test_email_requests_share_identity_representation(schema, extras) -> None:
    request = schema(email="Alice@Example.COM", **extras)
    assert request.email == "alice@example.com"


@pytest.mark.parametrize("schema, extras", [
    (SendSmsCodeRequest, {}),
    (LoginPhoneRequest, {"verify_code": "123456"}),
    (UpdatePhoneRequest, {"user_token": "fixture", "verify_code": "123456"}),
])
def test_phone_requests_share_identity_representation(schema, extras) -> None:
    for phone in (" 13800000001 ", "+8613800000001", "+86 13800000001"):
        request = schema(phone=phone, **extras)
        assert request.phone == "13800000001"


def test_phone_requests_require_mainland_mobile_number() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        SendSmsCodeRequest(phone="+441234567890")


def test_vote_eligible_providers_default(monkeypatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(
        "src.apps.user.identity.get_settings",
        lambda: SimpleNamespace(vote_eligible_providers=["email", "phone"]),
    )
    assert vote_eligible_providers() == {IdentityProvider.EMAIL, IdentityProvider.PHONE}


def test_vote_eligible_providers_ignores_unknown_values(monkeypatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(
        "src.apps.user.identity.get_settings",
        lambda: SimpleNamespace(vote_eligible_providers=["phone", "bogus"]),
    )
    assert vote_eligible_providers() == {IdentityProvider.PHONE}
