"""Update + remove flows: token-gated mutations + soft delete."""

from __future__ import annotations

import pytest

from src.apps.user.schemas import (
    Meta,
    RemoveVoterRequest,
    TokenStatusRequest,
    UpdateEmailRequest,
    UpdateNicknameRequest,
    UpdatePasswordRequest,
    UpdatePhoneRequest,
    LoginEmailRequest,
)
from src.apps.user.identity import IdentityProvider
from src.apps.user.utils.security import AuthProvider
from src.common.exceptions import (
    NotFoundError,
    RateLimitError,
    UnauthorizedError,
    ValidationError,
)
from tests.helpers.users import email_code_key


@pytest.mark.asyncio
async def test_token_status_passes_for_valid_token(user_service, patch_redis):
    login = await _make_user_via_email(
        user_service, patch_redis, "tok@example.com", "tok"
    )
    await user_service.token_status(TokenStatusRequest(user_token=login.session_token))


@pytest.mark.asyncio
async def test_token_status_rejects_removed_or_missing_user(user_service, patch_redis):
    missing_token = AuthProvider.create_session_token("non-existent-user")
    with pytest.raises(UnauthorizedError):
        await user_service.token_status(TokenStatusRequest(user_token=missing_token))

    login = await _make_user_via_email(
        user_service, patch_redis, "banned-tok@example.com", "bt"
    )
    await user_service.remove_voter(
        RemoveVoterRequest(user_token=login.session_token, meta=Meta())
    )
    with pytest.raises(UnauthorizedError):
        await user_service.token_status(
            TokenStatusRequest(user_token=login.session_token)
        )


@pytest.mark.asyncio
async def test_token_status_rejects_garbage(user_service):
    with pytest.raises(UnauthorizedError):
        await user_service.token_status(TokenStatusRequest(user_token="not.a.token"))


async def _make_user_via_email(user_service, patch_redis, email="u@example.com", nickname="u"):
    await patch_redis.set(email_code_key(email), "123456", ex=3600)
    return await user_service.login_with_email_code(
        LoginEmailRequest(
            email=email, nickname=nickname, verify_code="123456", meta=Meta()
        )
    )


@pytest.mark.asyncio
async def test_update_nickname_writes_change(user_service, patch_redis):
    login = await _make_user_via_email(user_service, patch_redis)

    await user_service.update_nickname(
        UpdateNicknameRequest(
            user_token=login.session_token, nickname="newname", meta=Meta()
        )
    )
    refreshed = await user_service.identities.resolve(IdentityProvider.EMAIL, "u@example.com")
    assert refreshed.nickname == "newname"


@pytest.mark.asyncio
async def test_update_password_first_time_no_old_password(user_service, patch_redis):
    login = await _make_user_via_email(user_service, patch_redis, "p@example.com", "p")
    await user_service.update_password(
        UpdatePasswordRequest(
            user_token=login.session_token,
            old_password=None,
            new_password="newpass1",
            meta=Meta(),
        )
    )
    user = await user_service.identities.resolve(IdentityProvider.EMAIL, "p@example.com")
    assert user.password_hash is not None


@pytest.mark.asyncio
async def test_update_password_requires_old_when_set(user_service, patch_redis):
    login = await _make_user_via_email(user_service, patch_redis, "q@example.com", "q")
    # First set a password
    await user_service.update_password(
        UpdatePasswordRequest(
            user_token=login.session_token,
            new_password="firstpass",
            meta=Meta(),
        )
    )

    # Without old_password, second change must fail
    with pytest.raises(ValidationError):
        await user_service.update_password(
            UpdatePasswordRequest(
                user_token=login.session_token,
                new_password="anotherpass",
                meta=Meta(),
            )
        )

    # With wrong old_password
    with pytest.raises(ValidationError):
        await user_service.update_password(
            UpdatePasswordRequest(
                user_token=login.session_token,
                old_password="wrong",
                new_password="anotherpass",
                meta=Meta(),
            )
        )

    # Correct old_password succeeds
    await user_service.update_password(
        UpdatePasswordRequest(
            user_token=login.session_token,
            old_password="firstpass",
            new_password="anotherpass",
            meta=Meta(),
        )
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("after_voting")
async def test_update_email_uniqueness_check(user_service, patch_redis):
    a = await _make_user_via_email(user_service, patch_redis, "a@example.com", "a")
    b = await _make_user_via_email(user_service, patch_redis, "b@example.com", "b")

    # b tries to take a's email
    await patch_redis.set(email_code_key("a@example.com"), "123456", ex=3600)
    with pytest.raises(ValidationError):
        await user_service.update_email(
            UpdateEmailRequest(
                user_token=b.session_token,
                email="a@example.com",
                verify_code="123456",
                meta=Meta(),
            )
        )


@pytest.mark.asyncio
async def test_remove_voter_clears_identifiers_and_enforces_cooldown(
    user_service, patch_redis
):
    login = await _make_user_via_email(user_service, patch_redis, "r@example.com", "r")
    await user_service.remove_voter(
        RemoveVoterRequest(user_token=login.session_token, meta=Meta())
    )
    # Subsequent token use should fail because user is now soft-deleted
    with pytest.raises(NotFoundError):
        await user_service.update_nickname(
            UpdateNicknameRequest(
                user_token=login.session_token,
                nickname="x",
                meta=Meta(),
            )
        )
    # Immediate re-registration with the same email is blocked during cooldown
    with pytest.raises(RateLimitError) as exc_info:
        await _make_user_via_email(user_service, patch_redis, "r@example.com", "r2")
    assert exc_info.value.message == "REREGISTER_COOLDOWN"

    # Once the cooldown expires, the freed email can register again
    for key in await patch_redis.keys("reregister-cooldown:*"):
        await patch_redis.delete(key)
    fresh = await _make_user_via_email(user_service, patch_redis, "r@example.com", "r2")
    assert fresh.user.email == "r@example.com"


@pytest.mark.asyncio
async def test_remove_voter_wipes_password_hash_and_identities(
    user_service, patch_redis, session_maker
):
    """Soft delete requires old_password when set and purges credential artefacts."""
    from sqlalchemy import select

    from src.db_model.user import User

    # Set up a user with a password set
    login = await _make_user_via_email(
        user_service, patch_redis, "wipe@example.com", "w"
    )
    await user_service.update_password(
        UpdatePasswordRequest(
            user_token=login.session_token,
            new_password="willbewiped",
            meta=Meta(),
        )
    )

    # Confirm hash exists pre-removal (VoterFE doesn't carry user_id, so
    # look the row up by email)
    pre = await user_service.identities.resolve(
        IdentityProvider.EMAIL, "wipe@example.com"
    )
    assert pre is not None
    assert pre.password_hash is not None
    user_id = pre.id

    # Missing or wrong password must be rejected when a password is set
    with pytest.raises(ValidationError) as exc_missing:
        await user_service.remove_voter(
            RemoveVoterRequest(user_token=login.session_token, meta=Meta())
        )
    assert exc_missing.value.message == "OLD_PASSWORD_REQUIRED"

    with pytest.raises(ValidationError) as exc_wrong:
        await user_service.remove_voter(
            RemoveVoterRequest(
                user_token=login.session_token,
                old_password="wrong-password",
                meta=Meta(),
            )
        )
    assert exc_wrong.value.message == "INCORRECT_PASSWORD"

    await user_service.remove_voter(
        RemoveVoterRequest(
            user_token=login.session_token,
            old_password="willbewiped",
            meta=Meta(),
        )
    )

    # Inspect the soft-deleted row directly (bypassing UserDAO.get_by_id
    # which filters out removed=True)
    async with session_maker() as s:
        row = (
            await s.execute(select(User).where(User.id == user_id))
        ).scalar_one()

    assert row.removed is True
    assert row.password_hash is None, "password_hash must be wiped on remove"
    assert row.identities == [], "every identity row must be deleted on remove"
