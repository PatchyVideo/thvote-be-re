"""GraphQL submit 桥 — 前端(旧 Rust gateway)契约的投票提交/回读。

业务逻辑全在 SubmitService;本模块只做:
  voteToken → user_id(即 vote_id)→ 服务端造 meta → service。
契约与决策见 docs/superpowers/specs/2026-06-07-graphql-submit-bridge-design.md。
旧自创字段(resolvers/submit.py)按用户决策原样保留,与本模块并存。
"""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from enum import Enum
from typing import AsyncIterator, Optional

import strawberry

from src.api.graphql.errors import _client_ip_from_info, map_app_errors
from src.api.graphql.types import (
    CharacterSubmit,
    CharacterSubmitInput,
    CPSubmit,
    CPSubmitInput,
    DojinSubmit,
    MusicSubmit,
    MusicSubmitInput,
    pydantic_to_graphql_characters,
    pydantic_to_graphql_cps,
    pydantic_to_graphql_dojins,
    pydantic_to_graphql_musics,
)
from src.apps.submit.dao import SubmitDAO
from src.apps.submit.schemas import CharacterSubmit as CharacterSubmitPydantic
from src.apps.submit.schemas import CPSubmit as CPSubmitPydantic
from src.apps.submit.schemas import DojinSubmit as DojinSubmitPydantic
from src.apps.submit.schemas import MusicSubmit as MusicSubmitPydantic
from src.apps.submit.schemas import (
    CharacterSubmitRest,
    CPSubmitRest,
    DojinSubmitRest,
    MusicSubmitRest,
    PaperSubmitRest,
    SubmitMetadata,
)
from src.apps.submit.service import (
    InvalidCandidateError,
    NominationClosedError,
    NominationNotConfiguredError,
    QuestionnaireNotCompletedError,
    SubmitService,
)
from src.apps.scraper.service import ScraperService
from src.apps.user.dao import UserDAO
from src.common.cache import invalidate_prefix
from src.common.config import get_settings
from src.common.database import get_db_session
from src.common.exceptions import (
    RateLimitError,
    ServiceUnavailableError,
    UnauthorizedError,
    ValidationError,
)
from src.common.middleware.rate_limit import get_redis_client, rate_limit
from src.common.security import JWTValidationError, VoteTokenPayload, decode_vote_token
from src.common.voting import ensure_vote_token_allowed

_SERVICE = "submit-handler"  # extensions.service,对齐旧 Rust 服务名


# ── GraphQL 类型(名字以前端 gql 文档为准,大小写精确) ────────────────


@strawberry.enum
class DojinType(Enum):
    MUSIC = "MUSIC"
    VIDEO = "VIDEO"
    DRAWING = "DRAWING"
    SOFTWARE = "SOFTWARE"
    ARTICLE = "ARTICLE"
    CRAFT = "CRAFT"
    OTHER = "OTHER"


@strawberry.input(name="DojinSubmitItemGQL")
class DojinSubmitItemGQL:
    title: str
    author: str
    url: str
    dojin_type: DojinType
    reason: str
    image_url: Optional[str] = None


# device_id: 客户端设备指纹(localStorage UUID);fill_duration_ms: 本次填写活跃
# 耗时(毫秒)。二者均仅作反刷票取证记录,不作拦截门(客户端可控)。落库到
# raw_*.additional_fingreprint / fill_duration_ms。可空,老客户端不传。
@strawberry.input(name="CharacterSubmitGQL")
class CharacterSubmitGQL:
    vote_token: str
    characters: list[CharacterSubmitInput]
    device_id: Optional[str] = None
    fill_duration_ms: Optional[int] = None
    client_env: Optional[str] = None


@strawberry.input(name="MusicSubmitGQL")
class MusicSubmitGQL:
    vote_token: str
    musics: list[MusicSubmitInput]  # 提交字段是复数;回读结果字段是单数 music(旧契约怪癖)
    device_id: Optional[str] = None
    fill_duration_ms: Optional[int] = None
    client_env: Optional[str] = None


@strawberry.input(name="CPSubmitGQL")
class CPSubmitGQL:
    vote_token: str
    cps: list[CPSubmitInput]
    device_id: Optional[str] = None
    fill_duration_ms: Optional[int] = None
    client_env: Optional[str] = None


@strawberry.input(name="PaperSubmitGQL")
class PaperSubmitGQL:
    vote_token: str
    paper_json: str
    device_id: Optional[str] = None
    fill_duration_ms: Optional[int] = None
    client_env: Optional[str] = None


@strawberry.input(name="DojinSubmitGQL")
class DojinSubmitGQL:
    vote_token: str
    dojins: list[DojinSubmitItemGQL]
    device_id: Optional[str] = None
    fill_duration_ms: Optional[int] = None
    client_env: Optional[str] = None


@strawberry.type
class CharacterSubmitRestQuery:
    characters: list[CharacterSubmit]


@strawberry.type
class MusicSubmitRestQuery:
    music: list[MusicSubmit]


@strawberry.type
class CPSubmitRestQuery:
    cps: list[CPSubmit]


@strawberry.type
class DojinSubmitRestQuery:
    dojins: list[DojinSubmit]


@strawberry.type
class PaperSubmitRestQuery:
    papers_json: str


@strawberry.type(name="NominationItemResultGQL")
class NominationItemResultGQL:
    index: int
    reason: str


@strawberry.type(name="DojinNominationResult")
class DojinSubmitResultGQL:
    accepted: int
    rejected: list[NominationItemResultGQL]
    skipped: list[NominationItemResultGQL]


# ── 共享 helpers ──────────────────────────────────────────────────────


def _utcnow() -> datetime:
    return datetime.now(tz=timezone.utc)


def _vote_claims(vote_token: str, *, writing: bool) -> VoteTokenPayload:
    """验证 voteToken 并保留其身份与已校验届次。缺失/伪造/过期(含窗口外)统一 INVALID_TOKEN。"""
    if not vote_token:
        raise UnauthorizedError("INVALID_TOKEN", details=401)
    try:
        payload = decode_vote_token(vote_token)
        ensure_vote_token_allowed(payload, writing=writing)
        return payload
    except JWTValidationError as exc:
        raise UnauthorizedError("INVALID_TOKEN", details=401) from exc


def vote_user_id(vote_token: str, *, writing: bool = False) -> str:
    return _vote_claims(vote_token, writing=writing).user_id


async def ensure_active_voter(db, user_id: str) -> None:
    """Reject vote_token requests belonging to banned/deleted/missing accounts."""
    if not await UserDAO(db).is_active_user(user_id):
        raise UnauthorizedError("INVALID_TOKEN", details=401)


def _request_from_info(info: "strawberry.Info"):
    ctx = info.context
    return ctx["request"] if isinstance(ctx, dict) else getattr(ctx, "request", None)


# 客户端只允许上报这几个环境键;其余一律丢弃(防塞垃圾/PII)
_CLIENT_ENV_KEYS = ("tz", "screen", "lang")


def _build_client_env(
    info: "strawberry.Info", client_env_raw: str | None
) -> dict | None:
    """组装环境指纹 {ua(服务端从请求头取), tz, screen, lang}。
    ua 服务端读取(连纯 API 机器人也跑不掉);tz/screen/lang 由前端 JSON 上报,
    只白名单取键、值截断,防塞垃圾。反刷票取证,不作拦截门。"""
    env: dict[str, str] = {}
    request = _request_from_info(info)
    if request is not None:
        ua = request.headers.get("user-agent")
        if ua:
            env["ua"] = ua[:512]
    if client_env_raw and len(client_env_raw) <= 2048:
        try:
            obj = json.loads(client_env_raw)
        except (ValueError, TypeError):
            obj = None
        if isinstance(obj, dict):
            for k in _CLIENT_ENV_KEYS:
                v = obj.get(k)
                if v is not None:
                    env[k] = str(v)[:128]
    return env or None


def _server_meta(
    user_id: str,
    info: "strawberry.Info",
    device_id: str | None = None,
    fill_duration_ms: int | None = None,
    client_env_raw: str | None = None,
) -> SubmitMetadata:
    """meta 由服务端生成:vote_id 取自 token,时间与 IP 不信任客户端。
    device_id / fill_duration_ms / client_env 是客户端反刷票取证信号,仅记录不作
    拦截门。attempt(第几次提交)由 DAO 服务端计算,此处不设。"""
    return SubmitMetadata(
        vote_id=user_id,
        created_at=_utcnow(),
        user_ip=_client_ip_from_info(info) or "<unknown>",
        additional_fingreprint=device_id or None,
        fill_duration_ms=fill_duration_ms,
        client_env=_build_client_env(info, client_env_raw),
    )


@asynccontextmanager
async def _submit_lock(user_id: str) -> AsyncIterator[None]:
    """同一用户的并发提交互斥。冲突抛 AppException(SUBMIT_LOCKED),
    走 map_app_errors 出正确 extensions(旧 resolver 抛裸 Exception 会被全局
    格式化器脱敏,这里刻意不复用)。"""
    redis_client = await get_redis_client()
    lock_key = f"lock-submit-{user_id}"
    lock_value = str(uuid.uuid4())
    acquired = await redis_client.set(lock_key, lock_value, nx=True, px=10_000)
    if not acquired:
        raise RateLimitError("SUBMIT_LOCKED", details=429)
    try:
        yield
    finally:
        current = await redis_client.get(lock_key)
        if current == lock_value:
            await redis_client.delete(lock_key)


async def _run_submit(body, service_method_name: str, vote_year: int) -> bool:
    """统一的 service 调用:未知候选 → INVALID_CANDIDATE;ValueError →
    INVALID_CONTENT(中文原文透传);问卷门禁未过 → QUESTIONNAIRE_NOT_COMPLETED。"""
    async for db in get_db_session():
        await ensure_active_voter(db, body.meta.vote_id)
        service = SubmitService(SubmitDAO(db, vote_year))
        try:
            await getattr(service, service_method_name)(body)
        except QuestionnaireNotCompletedError as exc:
            raise ValidationError(
                "QUESTIONNAIRE_NOT_COMPLETED", details=422
            ) from exc
        except InvalidCandidateError as exc:
            raise ValidationError(
                "INVALID_CANDIDATE",
                details=422,
                human_readable_message=str(exc),
            ) from exc
        except ValueError as exc:
            raise ValidationError(
                "INVALID_CONTENT", details=422, human_readable_message=str(exc)
            ) from exc
        return True
    raise RuntimeError("unreachable")  # pragma: no cover


async def _run_dojin_nominations(body, vote_year: int) -> "DojinSubmitResultGQL":
    """二创提名:校验+审核队列。
    NominationClosed → NOMINATION_CLOSED(422);未配置 → NOMINATION_NOT_CONFIGURED(503);
    条数/字段长度不合规 → INVALID_CONTENT(422,与 REST 同源校验)。
    """
    settings = get_settings()
    scraper = ScraperService()
    async for db in get_db_session():
        await ensure_active_voter(db, body.meta.vote_id)
        service = SubmitService(SubmitDAO(db, vote_year))
        try:
            result = await service.submit_dojin_nominations(body, settings, scraper)
        except NominationNotConfiguredError as exc:
            raise ServiceUnavailableError(
                "NOMINATION_NOT_CONFIGURED", details=503
            ) from exc
        except NominationClosedError as exc:
            raise ValidationError("NOMINATION_CLOSED", details=422) from exc
        except ValueError as exc:
            raise ValidationError(
                "INVALID_CONTENT", details=422, human_readable_message=str(exc)
            ) from exc
        if result.approved_list_changed:
            await invalidate_prefix(await get_redis_client(), "nominations:approved:")
        return DojinSubmitResultGQL(
            accepted=result.accepted,
            rejected=[
                NominationItemResultGQL(index=r.index, reason=r.reason)
                for r in result.rejected
            ],
            skipped=[
                NominationItemResultGQL(index=s.index, reason=s.reason)
                for s in result.skipped
            ],
        )
    raise RuntimeError("unreachable")  # pragma: no cover


# ── Mutations ─────────────────────────────────────────────────────────


@strawberry.type
class SubmitBridgeMutation:
    @strawberry.mutation
    async def submit_character_vote(
        self, info: strawberry.Info, content: CharacterSubmitGQL
    ) -> bool:
        async with map_app_errors(service=_SERVICE):
            claims = _vote_claims(content.vote_token, writing=True)
            user_id = claims.user_id
            await rate_limit(user_id, await get_redis_client())
            async with _submit_lock(user_id):
                body = CharacterSubmitRest(
                    characters=[
                        CharacterSubmitPydantic(id=c.id, reason=c.reason, first=c.first)
                        for c in content.characters
                    ],
                    meta=_server_meta(
                        user_id, info, content.device_id, content.fill_duration_ms,
                        content.client_env,
                    ),
                )
                return await _run_submit(body, "submit_character", claims.vote_year)
        raise RuntimeError("unreachable")  # pragma: no cover

    @strawberry.mutation
    async def submit_music_vote(
        self, info: strawberry.Info, content: MusicSubmitGQL
    ) -> bool:
        async with map_app_errors(service=_SERVICE):
            claims = _vote_claims(content.vote_token, writing=True)
            user_id = claims.user_id
            await rate_limit(user_id, await get_redis_client())
            async with _submit_lock(user_id):
                body = MusicSubmitRest(
                    music=[  # REST 模型字段是单数 music(入参是复数 musics)
                        MusicSubmitPydantic(id=m.id, reason=m.reason, first=m.first)
                        for m in content.musics
                    ],
                    meta=_server_meta(
                        user_id, info, content.device_id, content.fill_duration_ms,
                        content.client_env,
                    ),
                )
                return await _run_submit(body, "submit_music", claims.vote_year)
        raise RuntimeError("unreachable")  # pragma: no cover

    @strawberry.mutation(name="submitCPVote")
    async def submit_cp_vote(
        self, info: strawberry.Info, content: CPSubmitGQL
    ) -> bool:
        async with map_app_errors(service=_SERVICE):
            claims = _vote_claims(content.vote_token, writing=True)
            user_id = claims.user_id
            await rate_limit(user_id, await get_redis_client())
            async with _submit_lock(user_id):
                body = CPSubmitRest(
                    cps=[
                        CPSubmitPydantic(
                            id_a=c.id_a, id_b=c.id_b, id_c=c.id_c,
                            active=c.active, first=c.first, reason=c.reason,
                        )
                        for c in content.cps
                    ],
                    meta=_server_meta(
                        user_id, info, content.device_id, content.fill_duration_ms,
                        content.client_env,
                    ),
                )
                return await _run_submit(body, "submit_cp", claims.vote_year)
        raise RuntimeError("unreachable")  # pragma: no cover

    @strawberry.mutation
    async def submit_paper_vote(
        self, info: strawberry.Info, content: PaperSubmitGQL
    ) -> bool:
        async with map_app_errors(service=_SERVICE):
            claims = _vote_claims(content.vote_token, writing=True)
            user_id = claims.user_id
            await rate_limit(user_id, await get_redis_client())
            async with _submit_lock(user_id):
                body = PaperSubmitRest(
                    papers_json=content.paper_json,
                    meta=_server_meta(
                        user_id, info, content.device_id, content.fill_duration_ms,
                        content.client_env,
                    ),
                )
                return await _run_submit(body, "submit_paper", claims.vote_year)
        raise RuntimeError("unreachable")  # pragma: no cover

    @strawberry.mutation
    async def submit_dojin(
        self, info: strawberry.Info, content: DojinSubmitGQL
    ) -> DojinSubmitResultGQL:
        async with map_app_errors(service=_SERVICE):
            claims = _vote_claims(content.vote_token, writing=True)
            user_id = claims.user_id
            await rate_limit(user_id, await get_redis_client())
            async with _submit_lock(user_id):
                body = DojinSubmitRest(
                    dojins=[
                        DojinSubmitPydantic(
                            dojin_type=d.dojin_type.value,  # 入库存枚举名("MUSIC")
                            url=d.url, title=d.title, author=d.author,
                            reason=d.reason, image_url=d.image_url,
                        )
                        for d in content.dojins
                    ],
                    meta=_server_meta(
                        user_id, info, content.device_id, content.fill_duration_ms,
                        content.client_env,
                    ),
                )
                return await _run_dojin_nominations(body, claims.vote_year)
        raise RuntimeError("unreachable")  # pragma: no cover


# ── Queries(凭 voteToken 回读;空结果=空数组/"{}") ──────────────────


@strawberry.type
class SubmitBridgeQuery:
    @strawberry.field
    async def get_submit_character_vote(
        self, info: strawberry.Info, vote_token: str
    ) -> CharacterSubmitRestQuery:
        async with map_app_errors(service=_SERVICE):
            claims = _vote_claims(vote_token, writing=False)
            async for db in get_db_session():
                await ensure_active_voter(db, claims.user_id)
                service = SubmitService(SubmitDAO(db, claims.vote_year))
                data = await service.get_character_submit(claims.user_id)
                return CharacterSubmitRestQuery(
                    characters=pydantic_to_graphql_characters(data.characters)
                )
        raise RuntimeError("unreachable")  # pragma: no cover

    @strawberry.field
    async def get_submit_music_vote(
        self, info: strawberry.Info, vote_token: str
    ) -> MusicSubmitRestQuery:
        async with map_app_errors(service=_SERVICE):
            claims = _vote_claims(vote_token, writing=False)
            async for db in get_db_session():
                await ensure_active_voter(db, claims.user_id)
                service = SubmitService(SubmitDAO(db, claims.vote_year))
                data = await service.get_music_submit(claims.user_id)
                return MusicSubmitRestQuery(
                    music=pydantic_to_graphql_musics(data.music)
                )
        raise RuntimeError("unreachable")  # pragma: no cover

    @strawberry.field(name="getSubmitCPVote")
    async def get_submit_cp_vote(
        self, info: strawberry.Info, vote_token: str
    ) -> CPSubmitRestQuery:
        async with map_app_errors(service=_SERVICE):
            claims = _vote_claims(vote_token, writing=False)
            async for db in get_db_session():
                await ensure_active_voter(db, claims.user_id)
                service = SubmitService(SubmitDAO(db, claims.vote_year))
                data = await service.get_cp_submit(claims.user_id)
                return CPSubmitRestQuery(cps=pydantic_to_graphql_cps(data.cps))
        raise RuntimeError("unreachable")  # pragma: no cover

    @strawberry.field
    async def get_submit_dojin_vote(
        self, info: strawberry.Info, vote_token: str
    ) -> DojinSubmitRestQuery:
        async with map_app_errors(service=_SERVICE):
            claims = _vote_claims(vote_token, writing=False)
            async for db in get_db_session():
                await ensure_active_voter(db, claims.user_id)
                service = SubmitService(SubmitDAO(db, claims.vote_year))
                data = await service.get_dojin_submit(claims.user_id)
                return DojinSubmitRestQuery(
                    dojins=pydantic_to_graphql_dojins(data.dojins)
                )
        raise RuntimeError("unreachable")  # pragma: no cover

    @strawberry.field
    async def get_submit_paper_vote(
        self, info: strawberry.Info, vote_token: str
    ) -> PaperSubmitRestQuery:
        async with map_app_errors(service=_SERVICE):
            claims = _vote_claims(vote_token, writing=False)
            async for db in get_db_session():
                await ensure_active_voter(db, claims.user_id)
                service = SubmitService(SubmitDAO(db, claims.vote_year))
                data = await service.get_paper_submit(claims.user_id)
                # 空结果回 "{}"(service 现行为),不转 null —— spec §3.2
                return PaperSubmitRestQuery(papers_json=data.papers_json)
        raise RuntimeError("unreachable")  # pragma: no cover
