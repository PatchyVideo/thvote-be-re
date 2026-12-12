"""GraphQL submit 桥 — 前端(旧 Rust gateway)契约的投票提交/回读。

业务逻辑全在 SubmitService;本模块只做:
  voteToken → user_id(即 vote_id)→ 服务端造 meta → service。
契约与决策见 docs/superpowers/specs/2026-06-07-graphql-submit-bridge-design.md。
旧自创字段(resolvers/submit.py)按用户决策原样保留,与本模块并存。
"""

from __future__ import annotations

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
from src.apps.submit.audit import submission
from src.apps.submit.dao import SubmitDAO
from src.apps.submit.locking import submission_lock
from src.apps.submit.metadata import build_client_env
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
    ServiceUnavailableError,
    UnauthorizedError,
    ValidationError,
)
from src.common.middleware.rate_limit import get_redis_client, rate_limit
from src.common.security import JWTValidationError, VoteTokenPayload, decode_vote_token
from src.common.voting import ensure_vote_token_allowed
from src.db_model.security_event import EventType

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
    return (
        ctx.get("request") if isinstance(ctx, dict) else getattr(ctx, "request", None)
    )


def _build_client_env(
    info: "strawberry.Info", client_env_raw: str | None
) -> dict | None:
    request = _request_from_info(info)
    ua = request.headers.get("user-agent") if request is not None else None
    return build_client_env(client_env_raw, ua)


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
async def _vote_submission(
    info: strawberry.Info, event_type: EventType,
    content: CharacterSubmitGQL | MusicSubmitGQL | CPSubmitGQL | DojinSubmitGQL,
) -> AsyncIterator[tuple[SubmitService, SubmitMetadata]]:
    meta = _server_meta(
        "", info, content.device_id, content.fill_duration_ms, content.client_env
    )
    async for db in get_db_session():
        try:
            async with submission(
                event_type, db, meta, get_settings().vote_year
            ) as event:
                event.source = "graphql"
                claims = _vote_claims(content.vote_token, writing=True)
                meta.vote_id = event.user_id = claims.user_id
                redis = await get_redis_client()
                await rate_limit(claims.user_id, redis, audit_ip=False)
                async with submission_lock(claims.user_id, redis):
                    await ensure_active_voter(db, claims.user_id)
                    yield SubmitService(SubmitDAO(db, claims.vote_year)), meta
        except QuestionnaireNotCompletedError as exc:
            raise ValidationError("QUESTIONNAIRE_NOT_COMPLETED", details=422) from exc
        except InvalidCandidateError as exc:
            raise ValidationError(
                "INVALID_CANDIDATE", details=422, human_readable_message=str(exc),
            ) from exc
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
        return


# ── Mutations ─────────────────────────────────────────────────────────


@strawberry.type
class SubmitBridgeMutation:
    @strawberry.mutation
    async def submit_character_vote(
        self, info: strawberry.Info, content: CharacterSubmitGQL
    ) -> bool:
        async with map_app_errors(service=_SERVICE):
            async with _vote_submission(info, "vote_character", content) as (
                service,
                meta,
            ):
                body = CharacterSubmitRest(
                    characters=[
                        CharacterSubmitPydantic(id=c.id, reason=c.reason, first=c.first)
                        for c in content.characters
                    ],
                    meta=meta,
                )
                await service.submit_character(body)
                return True
        raise RuntimeError("unreachable")  # pragma: no cover

    @strawberry.mutation
    async def submit_music_vote(
        self, info: strawberry.Info, content: MusicSubmitGQL
    ) -> bool:
        async with map_app_errors(service=_SERVICE):
            async with _vote_submission(info, "vote_music", content) as (service, meta):
                body = MusicSubmitRest(
                    music=[  # REST 模型字段是单数 music(入参是复数 musics)
                        MusicSubmitPydantic(id=m.id, reason=m.reason, first=m.first)
                        for m in content.musics
                    ],
                    meta=meta,
                )
                await service.submit_music(body)
                return True
        raise RuntimeError("unreachable")  # pragma: no cover

    @strawberry.mutation(name="submitCPVote")
    async def submit_cp_vote(
        self, info: strawberry.Info, content: CPSubmitGQL
    ) -> bool:
        async with map_app_errors(service=_SERVICE):
            async with _vote_submission(info, "vote_cp", content) as (service, meta):
                body = CPSubmitRest(
                    cps=[
                        CPSubmitPydantic(
                            id_a=c.id_a, id_b=c.id_b, id_c=c.id_c,
                            active=c.active, first=c.first, reason=c.reason,
                        )
                        for c in content.cps
                    ],
                    meta=meta,
                )
                await service.submit_cp(body)
                return True
        raise RuntimeError("unreachable")  # pragma: no cover

    @strawberry.mutation
    async def submit_paper_vote(
        self, info: strawberry.Info, content: PaperSubmitGQL
    ) -> bool:
        async with map_app_errors(service=_SERVICE):
            claims = _vote_claims(content.vote_token, writing=True)
            user_id = claims.user_id
            await rate_limit(user_id, await get_redis_client())
            async with submission_lock(user_id, await get_redis_client()):
                body = PaperSubmitRest(
                    papers_json=content.paper_json,
                    meta=_server_meta(
                        user_id, info, content.device_id, content.fill_duration_ms,
                        content.client_env,
                    ),
                )
                async for db in get_db_session():
                    await ensure_active_voter(db, user_id)
                    try:
                        await SubmitService(
                            SubmitDAO(db, claims.vote_year)
                        ).submit_paper(body)
                    except ValueError as exc:
                        raise ValidationError(
                            "INVALID_CONTENT",
                            details=422,
                            human_readable_message=str(exc),
                        ) from exc
                    return True
        raise RuntimeError("unreachable")  # pragma: no cover

    @strawberry.mutation
    async def submit_dojin(
        self, info: strawberry.Info, content: DojinSubmitGQL
    ) -> DojinSubmitResultGQL:
        async with map_app_errors(service=_SERVICE):
            async with _vote_submission(info, "vote_dojin", content) as (service, meta):
                body = DojinSubmitRest(
                    dojins=[
                        DojinSubmitPydantic(
                            dojin_type=d.dojin_type.value,  # 入库存枚举名("MUSIC")
                            url=d.url, title=d.title, author=d.author,
                            reason=d.reason, image_url=d.image_url,
                        )
                        for d in content.dojins
                    ],
                    meta=meta,
                )
                result = await service.submit_dojin_nominations(
                    body, get_settings(), ScraperService()
                )
                if result.approved_list_changed:
                    await invalidate_prefix(
                        await get_redis_client(), "nominations:approved:"
                    )
                return DojinSubmitResultGQL(
                    accepted=result.accepted,
                    rejected=[NominationItemResultGQL(index=r.index, reason=r.reason)
                              for r in result.rejected],
                    skipped=[NominationItemResultGQL(index=r.index, reason=r.reason)
                             for r in result.skipped],
                )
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
