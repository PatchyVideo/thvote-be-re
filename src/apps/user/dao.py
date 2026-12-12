"""Data access for the user module.

Three DAOs are colocated here because they share the same session and
their write paths interleave inside service-layer flows:
- ``UserDAO`` for the ``user`` (account) table.
- ``UserIdentityDAO`` for ``user_identity`` lookups.
- ``ActivityLogDAO`` for the ``activity_log`` audit table.

Identity rows are *written* through the ``User.identities`` collection
(append / remove / clear) followed by ``UserDAO.save`` — the ORM cascade
turns that into INSERT / DELETE, so there is exactly one commit path.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import and_, func, select
from sqlalchemy.exc import InvalidRequestError, MultipleResultsFound
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.apps.admin.disposition import (
    AdminPrincipal,
    SHARED_ADMIN,
    affected_years,
    commit_disposition,
)
from src.apps.user.identity import (
    IdentityProvider, normalize_subject, subject_lookup_forms,
)
from src.common.config import get_settings
from src.common.crypto import aad_for, blind_index, decrypt_text, encrypt_text
from src.common.exceptions import ValidationError
from src.common.security_event import Operation
from src.db_model.activity_log import ActivityLog
from src.db_model.user import User
from src.db_model.user_identity import UserIdentity


class UserDAO:
    """CRUD for the ``user`` table.

    ``get_by_id`` excludes soft-deleted (``removed=True``) accounts so a
    session token of a deleted account stops working; ``get_by_id_any``
    is for admin tooling that must see them.
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_id(self, user_id: str) -> User | None:
        result = await self.session.execute(
            select(User).where(User.id == user_id, User.removed.is_(False))
        )
        return result.scalar_one_or_none()

    async def get_by_id_any(self, user_id: str) -> User | None:
        result = await self.session.execute(select(User).where(User.id == user_id))
        return result.scalar_one_or_none()

    async def is_active_user(self, user_id: str) -> bool:
        """Return True iff *user_id* exists and is not soft-deleted/banned.

        Selects only the primary-key scalar so SQLAlchemy skips the selectin
        load of ``User.identities`` on every vote / token-status request.
        """
        result = await self.session.execute(
            select(User.id).where(User.id == user_id, User.removed.is_(False))
        )
        return result.scalar_one_or_none() is not None

    async def list_removed_user_ids(self) -> set[str]:
        """Return all soft-deleted / banned ``user.id`` values."""
        result = await self.session.execute(
            select(User.id).where(User.removed.is_(True))
        )
        return set(result.scalars().all())

    async def _commit_user(self, user: User, event: Operation | None) -> User:
        if event:
            event.user_id = user.id
            event.record_in_tx(self.session)
        await self.session.commit()
        if event:
            event.committed = True
        await self.session.refresh(user)
        return user

    async def create(self, user: User, *, event: Operation | None = None) -> User:
        self.session.add(user)
        return await self._commit_user(user, event)

    async def save(self, user: User, *, event: Operation | None = None) -> User:
        """Commit in-place modifications on a **managed** user instance.

        Every caller obtains ``user`` from this same session (``IdentityService``
        is the single entry point), so the instance is always managed here.  A
        detached instance is rejected outright rather than re-attached: merging
        one would rebuild ``User.identities`` from the stale copy, and because
        that relationship is ``delete-orphan`` any identity row missing from the
        copy is DELETEd — silently dropping a binding made elsewhere.  The same
        blind overwrite would resurrect a hard-deleted row and reset ``removed``,
        undoing a ban.  Losing a write loudly beats corrupting three rows
        quietly, so this stays an error (B-024 / U-18).
        """
        self._reject_detached(user)
        return await self._commit_user(user, event)

    def _reject_detached(self, user: User) -> None:
        """Raise unless *user* is tracked by this session."""
        if user in self.session.sync_session:
            return
        raise InvalidRequestError(
            f"UserDAO.save() requires an instance managed by this session; "
            f"got a detached/transient User(id={user.id!r}). Re-load it via "
            f"UserDAO.get_by_id() and apply the change to that instance."
        )

    async def search_users(
        self,
        email: str | None = None,
        phone: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[User], int]:
        query = select(User)
        if email:
            try:
                canonical = normalize_subject(IdentityProvider.EMAIL, email)
            except ValueError:
                return [], 0
            query = query.where(_has_identity_exact("email", canonical))
        if phone:
            try:
                canonical = normalize_subject(IdentityProvider.PHONE, phone)
            except ValueError:
                # Admins may still look up historical non-standard identifiers.
                canonical = phone.strip()
                if not canonical:
                    return [], 0
            query = query.where(_has_identity_exact("phone", canonical))
        count_result = await self.session.execute(
            select(func.count()).select_from(query.subquery())
        )
        total = count_result.scalar_one()
        result = await self.session.execute(
            query.order_by(User.id).offset((page - 1) * page_size).limit(page_size)
        )
        return list(result.scalars().all()), total

    async def set_removed(
        self, user_id: str, removed: bool, *, actor: AdminPrincipal = SHARED_ADMIN,
        current_year: int | None = None,
    ) -> User | None:
        user = await self.session.scalar(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if user is None:
            return None
        previous = user.removed
        years = await affected_years(
            self.session, user_id, current_year or get_settings().vote_year,
        ) if previous != removed else set()
        user.removed = removed
        await commit_disposition(
            self.session,
            actor,
            action="ban" if removed else "unban",
            year=None,
            target_type="user",
            target_id=user_id,
            before={"removed": previous},
            after={"removed": removed, "affected_years": sorted(years)},
            revisions=years,
        )
        await self.session.refresh(user)
        return user


def _has_identity_exact(provider: str, subject: str):
    """EXISTS(...) over the blind index — encrypted subjects cannot be
    fuzzy-matched, so admin search is exact on the canonical identifier."""
    return User.identities.any(_identity_subject_match(provider, subject))


def _identity_subject_match(provider: str, subject: str):
    return and_(
        UserIdentity.provider == provider,
        UserIdentity.subject_idx.in_([
            blind_index(provider, form)
            for form in subject_lookup_forms(provider, subject)
        ]),
    )


class UserIdentityDAO:
    """Read side of ``user_identity``.

    Lookups deliberately do *not* filter on ``User.removed``: the
    ``(provider, subject)`` unique constraint is absolute, so callers need
    to see a banned account's identity to answer "is this subject taken".
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def find_identity(self, provider: str, subject: str) -> UserIdentity | None:
        result = await self.session.execute(
            select(UserIdentity).where(_identity_subject_match(provider, subject))
        )
        try:
            return result.scalar_one_or_none()
        except MultipleResultsFound as exc:
            # Legacy collisions require human resolution, never auto-merge.
            raise ValidationError("USER_ALREADY_EXIST", details=409) from exc

    async def find_user(self, provider: str, subject: str) -> User | None:
        """The account owning ``(provider, subject)``, removed or not."""
        result = await self.session.execute(
            select(User)
            .join(User.identities)
            .where(_identity_subject_match(provider, subject))
        )
        try:
            return result.scalar_one_or_none()
        except MultipleResultsFound as exc:
            raise ValidationError("USER_ALREADY_EXIST", details=409) from exc


ACTIVITY_LOG_ENCRYPTED_FIELDS: tuple[str, ...] = (
    "target_email",
    "target_phone",
    "old_value",
    "new_value",
    "requester_ip",
)


def encrypt_activity_field(
    column: str, event_type: str, value: str | None
) -> str | None:
    """Encrypt one PII-bearing activity_log column under the shared PII DEK."""
    if not value:
        return value
    return encrypt_text(value, aad_for("activity_log", column, event_type))


def decrypt_activity_field(
    column: str, event_type: str, value: str | None
) -> str | None:
    """Decrypt one activity_log column (passes through legacy plaintext rows)."""
    if not value:
        return value
    return decrypt_text(value, aad_for("activity_log", column, event_type))


class ActivityLogDAO:
    """Append-only writes to the ``activity_log`` audit table.

    Writes live in their own session/transaction so an audit failure
    cannot poison the primary business transaction.  The constructor
    accepts a session_maker rather than a session for that reason.
    """

    def __init__(self, session_maker: async_sessionmaker[AsyncSession]) -> None:
        self._session_maker = session_maker

    async def write(self, **fields: Any) -> None:
        """Insert one row with PII fields encrypted under the shared DEK."""
        event_type = str(fields.get("event_type") or "")
        secured = dict(fields)
        for col in ACTIVITY_LOG_ENCRYPTED_FIELDS:
            val = secured.get(col)
            if isinstance(val, str) and val:
                secured[col] = encrypt_activity_field(col, event_type, val)
        entry = ActivityLog(**secured)
        async with self._session_maker() as session:
            session.add(entry)
            await session.commit()
