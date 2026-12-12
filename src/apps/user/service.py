"""User service layer — business orchestration for the auth flows.

Responsibilities:
- Decode session tokens for mutation endpoints.
- Drive verification-code services (email Redis-backed; SMS via PNVS).
- Read/write accounts through ``UserDAO`` and identities through
  ``IdentityService`` (the only place that touches ``user_identity``).
- Audit every mutation through ``ActivityLogDAO`` on a best-effort
  basis (audit failures never abort the primary request).
- Sign session and (when eligible) vote tokens at login time.

Routers should call this layer; they should not import DAOs directly.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime

from src.apps.user.dao import ActivityLogDAO, UserDAO, UserIdentityDAO
from src.apps.user.identity import (
    IdentityProvider,
    normalize_subject,
    subject_lookup_forms,
    vote_eligible_providers,
)
from src.apps.user.identity_service import IdentityService
from src.apps.user.schemas import (
    LoginEmailPasswordRequest,
    LoginEmailRequest,
    LoginPhoneRequest,
    LoginResponse,
    Meta,
    RemoveVoterRequest,
    SendEmailCodeRequest,
    SendSmsCodeRequest,
    TokenStatusRequest,
    UpdateEmailRequest,
    UpdateNicknameRequest,
    UpdatePasswordRequest,
    UpdatePhoneRequest,
    VoterFE,
    voter_fe_from_user,
)
from src.apps.user.utils.security import AuthProvider
from src.common.config import get_settings
from src.common.crypto import blind_index
from src.common.exceptions import (
    AppException,
    NotFoundError,
    RateLimitError,
    UnauthorizedError,
    ValidationError,
    VoteWindowError,
)
from src.common.middleware.rate_limit import rate_limit
from src.common.security_event import Operation
from src.db_model.security_event import EventType
from src.common.voting import ensure_contact_changes_allowed, vote_window
from src.common import redis as common_redis
from src.common.verification.send_budget import reserve_send
from src.common.verification import (
    CaptchaService,
    EmailCodeService,
    SmsCodeService,
    get_captcha_service,
    get_email_code_service,
    get_sms_code_service,
)
from src.db_model.user import User

logger = logging.getLogger(__name__)

_audit_log_failures: int = 0

# Redis LoginSession keys (sso_session.py) → provider.  The key names are
# the wire format the OAuth callbacks write; keep them stable.
_SSO_SESSION_KEYS: dict[str, IdentityProvider] = {
    "thbwiki_uid": IdentityProvider.THBWIKI,
    "qq_openid": IdentityProvider.QQ,
}

_REREGISTER_COOLDOWN_PREFIX = "reregister-cooldown:"


def get_audit_log_failures() -> int:
    """Return the count of ActivityLog write failures since process start."""
    return _audit_log_failures


@dataclass
class UserService:
    """Business orchestration for the user/auth module.

    Inject DAOs and verification services for testability.  Defaults are
    process-wide singletons so the FastAPI dependency wiring stays small.
    """

    user_dao: UserDAO
    activity_dao: ActivityLogDAO
    email_code_service: EmailCodeService = field(default_factory=get_email_code_service)
    sms_code_service: SmsCodeService = field(default_factory=get_sms_code_service)
    captcha_service: CaptchaService = field(default_factory=get_captcha_service)
    auth: AuthProvider = field(default_factory=AuthProvider)
    redis: object = field(default=None)
    settings: object = field(default=None)
    identities: IdentityService | None = None

    def __post_init__(self) -> None:
        if self.identities is None:
            self.identities = IdentityService(
                user_dao=self.user_dao,
                identity_dao=UserIdentityDAO(self.user_dao.session),
            )

    # ─── verification-code endpoints ──────────────────────────────────
    #
    # 先限制 IP 请求总量，再验证 CAPTCHA，最后原子检查联系方式重发间隔和
    # 日发送额度；只有取得发送资格的尝试计入联系方式及渠道日累计量。
    _SEND_CODE_IP_WINDOW = 60
    _SEND_CODE_IP_MAX = 30

    def _auth_event(
        self, kind: EventType, provider: IdentityProvider, contact: str, meta: Meta,
    ) -> Operation:
        # Request schemas already canonicalize both contact types.
        return Operation(
            kind, self.user_dao.session, provider=provider.value,
            contact_idx=blind_index(provider.value, contact),
            ip=meta.user_ip, device_id=meta.additional_fingureprint,
        )

    @asynccontextmanager
    async def _send_attempt(
        self, provider: IdentityProvider, contact: str, meta: Meta, captcha: str | None,
    ) -> AsyncIterator[None]:
        await rate_limit(
            f"sendcode-ip-{meta.user_ip or 'unknown'}",
            window=self._SEND_CODE_IP_WINDOW, max_requests=self._SEND_CODE_IP_MAX,
            ip=meta.user_ip, session=self.user_dao.session,
        )
        event = self._auth_event("auth_captcha", provider, contact, meta)
        async with event.guard():
            await self.captcha_service.verify_or_raise(captcha)
            event.event_type = "auth_send_code"
            yield
        # Delivery is an external side effect, with no business DB transaction.
        await event.record_detached("accepted")

    async def send_email_code(self, request: SendEmailCodeRequest) -> None:
        async with self._send_attempt(
            IdentityProvider.EMAIL,
            request.email,
            request.meta,
            request.captcha_verify_param,
        ):
            await self.email_code_service.send(request.email)
        await self._safe_log(
            event_type="send_email",
            target_email=request.email,
            requester_ip=request.meta.user_ip,
            additional_fingerprint=request.meta.additional_fingureprint,
        )

    async def send_sms_code(self, request: SendSmsCodeRequest) -> None:
        async with self._send_attempt(
            IdentityProvider.PHONE,
            request.phone,
            request.meta,
            request.captcha_verify_param,
        ):
            await reserve_send(await common_redis.get_redis(), "sms", request.phone)
            result = await self.sms_code_service.send(request.phone)
        await self._safe_log(
            event_type="send_sms",
            target_phone=request.phone,
            detail=f"BizId={result.biz_id}" if result.biz_id else None,
            requester_ip=request.meta.user_ip,
            additional_fingerprint=request.meta.additional_fingureprint,
        )

    # ─── login endpoints ─────────────────────────────────────────────

    async def login_with_email_password(
        self, request: LoginEmailPasswordRequest
    ) -> LoginResponse:
        event = self._auth_event(
            "auth_login", IdentityProvider.EMAIL, request.email, request.meta
        )
        async with event.guard():
            # find_owner 而非 resolve：resolve 对封禁账号直接抛 USER_REMOVED，
            # 而它跑在验口令之前——未认证的调用方就能区分"这个邮箱属于封禁
            # 账号"和"查无此邮箱"。先验口令，口令对了才谈封禁。
            user = await self.identities.find_owner(
                IdentityProvider.EMAIL, request.email
            )
            if user is None or not user.password_hash:
                raise ValidationError("INCORRECT_PASSWORD", details=400)

            result = self.auth.verify_any_password(
                request.password, user.password_hash, user.legacy_salt
            )
            if not result.valid:
                raise ValidationError("INCORRECT_PASSWORD", details=400)
            event.user_id = user.id
            if user.removed:
                raise UnauthorizedError("USER_REMOVED", details=403)
            if result.needs_rehash and result.upgraded_hash:
                user.password_hash = result.upgraded_hash
                user.legacy_salt = None
            await self.identities.touch_login(user, IdentityProvider.EMAIL, event=event)
        await self._safe_log(
            event_type="voter_login",
            user_id=user.id,
            target_email=request.email,
            requester_ip=request.meta.user_ip,
            additional_fingerprint=request.meta.additional_fingureprint,
        )
        await self._merge_sso_session(user, request.sid, request.meta)
        return self._build_login_response(user)

    async def login_with_email_code(self, request: LoginEmailRequest) -> LoginResponse:
        event = self._auth_event(
            "auth_login", IdentityProvider.EMAIL, request.email, request.meta
        )
        async with event.guard():
            await self.email_code_service.consume(request.email, request.verify_code)
            return await self._login_by_identity(
                IdentityProvider.EMAIL,
                request.email,
                event=event, nickname=request.nickname,
                meta=request.meta,
                sid=request.sid,
            )

    async def login_with_phone_code(self, request: LoginPhoneRequest) -> LoginResponse:
        event = self._auth_event(
            "auth_login", IdentityProvider.PHONE, request.phone, request.meta
        )
        async with event.guard():
            await self.sms_code_service.consume(request.phone, request.verify_code)
            return await self._login_by_identity(
                IdentityProvider.PHONE,
                request.phone,
                event=event, nickname=request.nickname,
                meta=request.meta,
                sid=request.sid,
            )

    async def _login_by_identity(
        self,
        provider: IdentityProvider,
        subject: str,
        *,
        event: Operation,
        nickname: str | None,
        meta: Meta,
        sid: str | None,
    ) -> LoginResponse:
        """Shared tail of every verified-identity login: find-or-register,
        audit, merge a pending SSO session, sign tokens."""
        user = await self.identities.resolve(provider, subject)
        if user is None:
            event.event_type = "auth_register"
            await self._check_reregister_cooldown(provider, subject)
            user = await self.identities.register(
                provider, subject, nickname, meta, event=event
            )
            await self._safe_log(
                event_type="voter_creation",
                user_id=user.id,
                new_value=nickname,
                requester_ip=meta.user_ip,
                additional_fingerprint=meta.additional_fingureprint,
                **_target_fields(provider, subject),
            )
        else:
            await self.identities.touch_login(user, provider, event=event, proven=True)
            await self._safe_log(
                event_type="voter_login",
                user_id=user.id,
                requester_ip=meta.user_ip,
                additional_fingerprint=meta.additional_fingureprint,
                **_target_fields(provider, subject),
            )

        await self._merge_sso_session(user, sid, meta)
        return self._build_login_response(user)

    # ─── update endpoints ────────────────────────────────────────────

    async def update_email(self, request: UpdateEmailRequest) -> None:
        event = self._auth_event(
            "auth_contact", IdentityProvider.EMAIL, request.email, request.meta
        )
        async with event.guard():
            user = await self._authenticate(request.user_token)
            event.user_id = user.id
            ensure_contact_changes_allowed()
            await self.email_code_service.consume(request.email, request.verify_code)
            await self._rebind_contact(
                user,
                IdentityProvider.EMAIL,
                request.email,
                request.meta,
                "update_email",
                event,
            )

    async def update_phone(self, request: UpdatePhoneRequest) -> None:
        event = self._auth_event(
            "auth_contact", IdentityProvider.PHONE, request.phone, request.meta
        )
        async with event.guard():
            user = await self._authenticate(request.user_token)
            event.user_id = user.id
            ensure_contact_changes_allowed()
            await self.sms_code_service.consume(request.phone, request.verify_code)
            await self._rebind_contact(
                user,
                IdentityProvider.PHONE,
                request.phone,
                request.meta,
                "update_phone",
                event,
            )

    async def _rebind_contact(
        self,
        user: User,
        provider: IdentityProvider,
        subject: str,
        meta: Meta,
        event_type: str,
        event: Operation,
    ) -> None:
        bound = await self.identities.bind(
            user,
            provider,
            subject,
            meta,
            conflict_code="USER_ALREADY_EXIST",
            event=event,
        )
        await self._safe_log(
            event_type=event_type,
            user_id=user.id,
            old_value=bound.replaced_subject,
            new_value=bound.identity.subject_plain,
            requester_ip=meta.user_ip,
            additional_fingerprint=meta.additional_fingureprint,
        )

    async def update_nickname(self, request: UpdateNicknameRequest) -> None:
        user = await self._authenticate(request.user_token)
        old_value = user.nickname
        user.nickname = request.nickname
        await self.user_dao.save(user)
        await self._safe_log(
            event_type="update_nickname",
            user_id=user.id,
            old_value=old_value,
            new_value=request.nickname,
            requester_ip=request.meta.user_ip,
            additional_fingerprint=request.meta.additional_fingureprint,
        )

    async def update_password(self, request: UpdatePasswordRequest) -> None:
        user = await self._authenticate(request.user_token)

        if user.password_hash:
            if not request.old_password:
                raise ValidationError("OLD_PASSWORD_REQUIRED", details=400)
            verification = self.auth.verify_any_password(
                request.old_password, user.password_hash, user.legacy_salt
            )
            if not verification.valid:
                raise ValidationError("INCORRECT_PASSWORD", details=400)

        user.password_hash = self.auth.hash_password(request.new_password)
        user.legacy_salt = None
        await self.user_dao.save(user)
        await self._safe_log(
            event_type="update_password",
            user_id=user.id,
            requester_ip=request.meta.user_ip,
            additional_fingerprint=request.meta.additional_fingureprint,
        )

    # ─── token + lifecycle ───────────────────────────────────────────

    async def token_status(self, request: TokenStatusRequest) -> None:
        """Validate the token and ensure the user is still active."""
        try:
            payload = self.auth.decode_session_token(request.user_token)
        except AppException as exc:
            raise UnauthorizedError("INVALID_TOKEN", details=401) from exc
        if not await self.user_dao.is_active_user(payload.user_id):
            raise UnauthorizedError("INVALID_TOKEN", details=401)

    async def remove_voter(self, request: RemoveVoterRequest) -> None:
        user = await self._authenticate(request.user_token)

        if user.password_hash:
            if not request.old_password:
                raise ValidationError("OLD_PASSWORD_REQUIRED", details=400)
            verification = self.auth.verify_any_password(
                request.old_password, user.password_hash, user.legacy_salt
            )
            if not verification.valid:
                raise ValidationError("INCORRECT_PASSWORD", details=400)

        # 删号前提取所有身份的不可逆盲索引，用于写入冷却键（不存明文 PII）。
        cooldown_indices = _identity_blind_indices(user)

        # Soft delete: drop every identity row and the credential so nothing
        # can re-identify or re-authenticate this account (GDPR / 个保法 §47).
        # The account row stays as a tombstone for vote-record linkage.
        user.removed = True
        user.password_hash = None
        user.legacy_salt = None
        await self.identities.unbind_all(user)
        await self._set_reregister_cooldown(cooldown_indices)
        await self._safe_log(
            event_type="remove_voter",
            user_id=user.id,
            requester_ip=request.meta.user_ip,
            additional_fingerprint=request.meta.additional_fingureprint,
        )

    # ─── SSO binding ─────────────────────────────────────────────────

    async def _merge_sso_session(self, user: User, sid, meta: Meta) -> None:
        """Attach identities from a pending Redis LoginSession (if any).

        A conflict (openid already owned by someone else) is logged and
        skipped rather than raised: the user has already passed
        verification, the SSO attach is a courtesy (spec §5.3).
        """
        if not sid or not self.redis:
            return
        from .sso_session import consume_sso_session

        data = await consume_sso_session(self.redis, sid)
        if not data:
            return
        for key, provider in _SSO_SESSION_KEYS.items():
            subject = data.get(key)
            if not subject:
                continue
            # 这条路径是"补绑"，不是"改绑"：账号已有该 provider 的绑定时
            # 不得顶掉。bind() 的语义是替换——被顶掉的 openid 会随之释放，
            # 任何人都能再去认领；而这里只是登录顺带的 courtesy，用户并未
            # 表达换绑意图。换绑走 update_* / bind_sso 的显式入口。
            current = user.identity(provider.value)
            if current is not None and current.subject_plain != subject:
                logger.warning(
                    "SSO merge skipped for user_id=%s provider=%s: "
                    "already bound to a different subject",
                    user.id,
                    provider.value,
                )
                continue
            try:
                bound = await self.identities.bind(
                    user, provider, subject, meta, conflict_code="SSO_ID_ALREADY_BOUND"
                )
            except ValidationError as exc:
                logger.warning(
                    "SSO merge skipped for user_id=%s provider=%s: %s",
                    user.id,
                    provider.value,
                    exc.message,
                )
                continue
            if bound.changed:
                await self._safe_log(
                    event_type="bind_sso",
                    user_id=user.id,
                    new_value=bound.identity.subject_plain,
                    requester_ip=meta.user_ip,
                    additional_fingerprint=meta.additional_fingureprint,
                )

    async def bind_sso(
        self, user_token: str, sso_data: dict, meta: Meta | None = None
    ) -> VoterFE:
        """Bind an SSO identifier to an already-authenticated user.

        Raises:
            UnauthorizedError: if user_token is invalid
            ValidationError(SSO_ID_ALREADY_BOUND, 409): if the SSO ID
                belongs to another account
        """
        user = await self._require_session_token(user_token)
        meta = meta or Meta()
        for key, provider in _SSO_SESSION_KEYS.items():
            subject = sso_data.get(key)
            if not subject:
                continue
            await self.identities.bind(
                user, provider, subject, meta, conflict_code="SSO_ID_ALREADY_BOUND"
            )
        return voter_fe_from_user(user)

    # ─── shared helpers ──────────────────────────────────────────────

    async def _authenticate(self, token: str) -> User:
        """Decode the session token and return the (active) User row."""
        try:
            payload = self.auth.decode_session_token(token)
        except AppException as exc:
            raise UnauthorizedError("INVALID_TOKEN", details=401) from exc
        user = await self.user_dao.get_by_id(payload.user_id)
        if user is None:
            raise NotFoundError("USER_NOT_FOUND", details=404)
        return user

    def _build_login_response(self, user: User) -> LoginResponse:
        session_token = self.auth.create_session_token(user.id)
        vote_token = self._maybe_sign_vote_token(user)
        return LoginResponse(
            user=voter_fe_from_user(user),
            session_token=session_token,
            vote_token=vote_token,
        )

    def _maybe_sign_vote_token(self, user: User) -> str:
        eligible = vote_eligible_providers()
        if not any(
            identity.verified and identity.provider in eligible
            for identity in user.identities
        ):
            return ""

        settings = get_settings()
        try:
            start, end = vote_window(settings)
        except VoteWindowError:
            # Misconfigured vote window must be loud, not silent — otherwise
            # every login succeeds with vote_token="" and submit silently
            # fails for every user with no operator-visible signal.
            logger.error(
                "Invalid VOTE_START_ISO=%r or VOTE_END_ISO=%r — every login "
                "will return an empty vote_token until config is fixed",
                settings.vote_start_iso,
                settings.vote_end_iso,
            )
            return ""

        now = datetime.now(UTC)
        if not start <= now < end:
            return ""
        return self.auth.create_vote_token(user.id, start, end)

    async def _safe_log(self, **fields) -> None:
        """Write an ActivityLog row best-effort; swallow any failure."""
        global _audit_log_failures
        cleaned = {k: v for k, v in fields.items() if v is not None}
        try:
            await self.activity_dao.write(**cleaned)
        except Exception:  # noqa: BLE001 -- audit must never break primary flow
            _audit_log_failures += 1
            logger.exception(
                "ActivityLog write failed (event_type=%s); continuing",
                cleaned.get("event_type"),
            )

    async def _require_session_token(self, user_token: str) -> User:
        """Decode a session token and return the User.

        Raises UnauthorizedError if the token is missing, invalid, or the user
        is removed.
        """
        if not user_token:
            raise UnauthorizedError("INVALID_SESSION_TOKEN", "Missing session token")
        try:
            payload = self.auth.decode_session_token(user_token)
        except AppException as exc:
            raise UnauthorizedError(
                "INVALID_SESSION_TOKEN", "Invalid session token"
            ) from exc
        user = await self.user_dao.get_by_id(payload.user_id)
        if user is None or user.removed:
            raise UnauthorizedError("INVALID_SESSION_TOKEN", "User not found")
        return user

    def _reregister_cooldown_seconds(self) -> int:
        cfg = self.settings or get_settings()
        return int(getattr(cfg, "reregister_cooldown_seconds", 0) or 0)

    async def _get_cooldown_redis(self):
        if self.redis is not None:
            return self.redis
        return await common_redis.get_redis()

    async def _set_reregister_cooldown(self, indices: list[str]) -> None:
        ttl = self._reregister_cooldown_seconds()
        if ttl <= 0 or not indices:
            return
        try:
            redis_client = await self._get_cooldown_redis()
            for idx in indices:
                await redis_client.set(
                    f"{_REREGISTER_COOLDOWN_PREFIX}{idx}", "1", ex=ttl
                )
        except Exception:  # noqa: BLE001 -- do not fail after commit
            logger.warning("Failed to record reregister cooldown in Redis")

    async def _check_reregister_cooldown(
        self, provider: IdentityProvider, raw_subject: str
    ) -> None:
        if self._reregister_cooldown_seconds() <= 0:
            return
        canonical = normalize_subject(provider, raw_subject)
        try:
            redis_client = await self._get_cooldown_redis()
            for form in subject_lookup_forms(provider.value, canonical):
                idx = blind_index(provider.value, form)
                if await redis_client.get(f"{_REREGISTER_COOLDOWN_PREFIX}{idx}"):
                    break
            else:
                return
        except Exception:  # noqa: BLE001 -- Redis outage degrades gracefully
            logger.warning("Failed to check reregister cooldown in Redis")
            return
        raise RateLimitError("REREGISTER_COOLDOWN", details=429)


def _identity_blind_indices(user: User) -> list[str]:
    """Collect irreversible blind indices for all identities bound to *user*."""
    indices: list[str] = []
    for identity in user.identities:
        idx = identity.subject_idx
        if not idx and identity.subject_plain:
            idx = blind_index(identity.provider, identity.subject_plain)
        if idx:
            indices.append(idx)
    return indices


def _target_fields(provider: IdentityProvider, subject: str) -> dict[str, str]:
    """ActivityLog target column for a contact identity (none for SSO)."""
    if provider is IdentityProvider.EMAIL:
        return {"target_email": subject}
    if provider is IdentityProvider.PHONE:
        return {"target_phone": subject}
    return {}
