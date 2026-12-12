"""Submit API routes."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from src.apps.scraper.service import ScraperService
from src.apps.submit.audit import submission
from src.apps.submit.dao import SubmitDAO
from src.apps.submit.locking import submission_lock
from src.apps.submit.metadata import build_client_env
from src.apps.submit.schemas import (
    CharacterSubmitRest,
    CPSubmitRest,
    DojinSubmitRest,
    EmptyJSON,
    MusicSubmitRest,
    NominationSubmitResult,
    PaperSubmitRest,
    QuerySubmitRequest,
    SubmitMetadata,
    VotingStatistics,
    VotingStatus,
    utcnow,
)
from src.apps.submit.service import (
    NominationClosedError, NominationNotConfiguredError,
    QuestionnaireNotCompletedError, SubmitService,
)
from src.apps.user.dao import UserDAO
from src.apps.user.deps import get_client_ip
from src.common.cache import cache_get_json, cache_set_json, invalidate_prefix
from src.common.config import get_settings
from src.common.database import get_db_session
from src.common.exceptions import AppException
from src.common.middleware.rate_limit import get_redis_client, rate_limit
from src.common.redis import get_redis
from src.common.security.jwt import (
    JWTValidationError,
    VoteTokenPayload,
    decode_vote_token,
)
from src.common.voting import ensure_vote_token_allowed
from src.db_model.security_event import EventType

router = APIRouter(prefix="", tags=["submit-handler"])

# 公开的「已通过提名」列表,60s 缓存;审核动作按 nominations: 前缀失效。
NOMINATIONS_CACHE_TTL = 60


async def get_submit_service(
    session: AsyncSession = Depends(get_db_session),
) -> SubmitService:
    """Dependency to get SubmitService instance."""
    dao = SubmitDAO(session)
    return SubmitService(dao)


async def _verify_vote_token(
    token: str | None, session: AsyncSession, *, writing: bool
) -> VoteTokenPayload:
    """Decode, validate, and check active-user status for a vote_token."""
    if not token:
        raise HTTPException(status_code=401, detail="VOTE_TOKEN_REQUIRED")
    try:
        payload = decode_vote_token(token)
    except JWTValidationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    if not await UserDAO(session).is_active_user(payload.user_id):
        raise HTTPException(status_code=401, detail="INVALID_TOKEN")
    try:
        ensure_vote_token_allowed(payload, writing=writing)
    except AppException as exc:
        raise HTTPException(status_code=exc.details, detail=exc.message) from exc
    return payload


async def _bind_submit_identity(
    meta: SubmitMetadata, client_ip: str, session: AsyncSession, request: Request
) -> VoteTokenPayload:
    """Verify the vote_token and pin server-controlled metadata fields.

    ``vote_id`` is the token subject (user_id), never the client-supplied
    value — otherwise any token holder could write as another voter.  Mirrors
    the old Rust gateway's ``generate_submit_metadata`` and the GraphQL bridge.
    ``user_ip``, ``created_at`` and ``attempt`` likewise ignore client input so
    a caller cannot forge future timestamps to pin a ballot or skew trends.
    """
    _prepare_telemetry(meta, client_ip, request)
    return await _bind_token(meta, session)


def _prepare_telemetry(meta: SubmitMetadata, client_ip: str, request: Request) -> None:
    meta.user_ip = client_ip
    meta.client_env = build_client_env(
        meta.client_env, request.headers.get("user-agent")
    )


async def _bind_token(meta: SubmitMetadata, session: AsyncSession) -> VoteTokenPayload:
    payload = await _verify_vote_token(meta.vote_token, session, writing=True)
    meta.vote_id = payload.user_id
    meta.created_at = utcnow()
    meta.attempt = None
    return payload


async def _readback(
    body: QuerySubmitRequest, session: AsyncSession,
) -> tuple[SubmitService, str]:
    claims = await _verify_vote_token(body.vote_token, session, writing=False)
    return SubmitService(SubmitDAO(session, claims.vote_year)), claims.user_id


@asynccontextmanager
async def _vote_submission(
    event_type: EventType, meta: SubmitMetadata, client_ip: str,
    session: AsyncSession, request: Request,
) -> AsyncIterator[SubmitService]:
    _prepare_telemetry(meta, client_ip, request)
    async with submission(event_type, session, meta, get_settings().vote_year) as event:
        payload = await _bind_token(meta, session)
        event.user_id = payload.user_id
        redis = await get_redis_client()
        await rate_limit(payload.user_id, redis, audit_ip=False)
        async with submission_lock(payload.user_id, redis):
            yield SubmitService(SubmitDAO(session, payload.vote_year))


@router.post("/character/", response_model=EmptyJSON)
async def submit_character_v1(
    body: CharacterSubmitRest,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    client_ip: str = Depends(get_client_ip),
) -> EmptyJSON:
    try:
        async with _vote_submission(
            "vote_character", body.meta, client_ip, session, request,
        ) as service:
            await service.submit_character(body)
    except QuestionnaireNotCompletedError as exc:
        raise HTTPException(
            status_code=422, detail="QUESTIONNAIRE_NOT_COMPLETED"
        ) from exc
    except AppException as exc:
        raise HTTPException(status_code=exc.details, detail=exc.message) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return EmptyJSON()


@router.post("/music/", response_model=EmptyJSON)
async def submit_music_v1(
    body: MusicSubmitRest,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    client_ip: str = Depends(get_client_ip),
) -> EmptyJSON:
    try:
        async with _vote_submission(
            "vote_music", body.meta, client_ip, session, request,
        ) as service:
            await service.submit_music(body)
    except QuestionnaireNotCompletedError as exc:
        raise HTTPException(
            status_code=422, detail="QUESTIONNAIRE_NOT_COMPLETED"
        ) from exc
    except AppException as exc:
        raise HTTPException(status_code=exc.details, detail=exc.message) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return EmptyJSON()


@router.post("/cp/", response_model=EmptyJSON)
async def submit_cp_v1(
    body: CPSubmitRest,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    client_ip: str = Depends(get_client_ip),
) -> EmptyJSON:
    try:
        async with _vote_submission(
            "vote_cp", body.meta, client_ip, session, request,
        ) as service:
            await service.submit_cp(body)
    except QuestionnaireNotCompletedError as exc:
        raise HTTPException(
            status_code=422, detail="QUESTIONNAIRE_NOT_COMPLETED"
        ) from exc
    except AppException as exc:
        raise HTTPException(status_code=exc.details, detail=exc.message) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return EmptyJSON()


@router.post("/paper/", response_model=EmptyJSON)
async def submit_paper_v1(
    body: PaperSubmitRest,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    client_ip: str = Depends(get_client_ip),
) -> EmptyJSON:
    payload = await _bind_submit_identity(body.meta, client_ip, session, request)
    service = SubmitService(SubmitDAO(session, payload.vote_year))
    redis_client = await get_redis_client()
    await rate_limit(payload.user_id, redis_client)
    try:
        async with submission_lock(payload.user_id, redis_client):
            await service.submit_paper(body)
    except AppException as exc:
        raise HTTPException(status_code=exc.details, detail=exc.message) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return EmptyJSON()


@router.post("/dojin/", response_model=NominationSubmitResult)
async def submit_dojin_v1(
    body: DojinSubmitRest,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    client_ip: str = Depends(get_client_ip),
) -> NominationSubmitResult:
    try:
        async with _vote_submission(
            "vote_dojin", body.meta, client_ip, session, request,
        ) as service:
            result = await service.submit_dojin_nominations(
                body, get_settings(), ScraperService(),
            )
            if result.approved_list_changed:
                await invalidate_prefix(
                    await get_redis_client(), "nominations:approved:"
                )
    except NominationClosedError as exc:
        raise HTTPException(status_code=422, detail="NOMINATION_CLOSED") from exc
    except NominationNotConfiguredError as exc:
        raise HTTPException(
            status_code=503, detail="NOMINATION_NOT_CONFIGURED"
        ) from exc
    except AppException as exc:
        raise HTTPException(status_code=exc.details, detail=exc.message) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return result


@router.post("/get-character/", response_model=CharacterSubmitRest)
async def get_submit_character_v1(
    body: QuerySubmitRequest,
    session: AsyncSession = Depends(get_db_session),
) -> CharacterSubmitRest:
    service, user_id = await _readback(body, session)
    return await service.get_character_submit(user_id)


@router.post("/get-music/", response_model=MusicSubmitRest)
async def get_submit_music_v1(
    body: QuerySubmitRequest,
    session: AsyncSession = Depends(get_db_session),
) -> MusicSubmitRest:
    service, user_id = await _readback(body, session)
    return await service.get_music_submit(user_id)


@router.post("/get-cp/", response_model=CPSubmitRest)
async def get_submit_cp_v1(
    body: QuerySubmitRequest,
    session: AsyncSession = Depends(get_db_session),
) -> CPSubmitRest:
    service, user_id = await _readback(body, session)
    return await service.get_cp_submit(user_id)


@router.post("/get-paper/", response_model=PaperSubmitRest)
async def get_submit_paper_v1(
    body: QuerySubmitRequest,
    session: AsyncSession = Depends(get_db_session),
) -> PaperSubmitRest:
    service, user_id = await _readback(body, session)
    return await service.get_paper_submit(user_id)


@router.post("/get-dojin/", response_model=DojinSubmitRest)
async def get_submit_dojin_v1(
    body: QuerySubmitRequest,
    session: AsyncSession = Depends(get_db_session),
) -> DojinSubmitRest:
    service, user_id = await _readback(body, session)
    return await service.get_dojin_submit(user_id)


@router.post("/voting-status/", response_model=VotingStatus)
async def get_voting_status_v1(
    body: QuerySubmitRequest,
    session: AsyncSession = Depends(get_db_session),
) -> VotingStatus:
    service, user_id = await _readback(body, session)
    return await service.get_voting_status(user_id)


@router.post("/voting-statistics/", response_model=VotingStatistics)
async def get_voting_statistics_v1(
    service: SubmitService = Depends(get_submit_service),
) -> VotingStatistics:
    return await service.get_voting_statistics()


@router.get("/nominations/approved")
async def list_approved_nominations_v1(
    page: int = Query(1, ge=1, le=10000),
    page_size: int = Query(50, ge=1, le=100),
    session: AsyncSession = Depends(get_db_session),
    redis: aioredis.Redis = Depends(get_redis),
) -> dict:
    """Public: approved dojin nominations, deduped by udid with count.

    Redis 缓存 60s；管理员审核动作会按 ``nominations:`` 前缀失效。
    """
    year = get_settings().vote_year
    key = f"nominations:approved:{year}:{page}:{page_size}"
    cached = await cache_get_json(redis, key)
    if cached is not None:
        return cached
    rows = await SubmitDAO(session).list_approved_nominations(
        page, page_size, vote_year=year,
    )
    items = [
        {
            "udid": r.udid,
            "title": r.title,
            "url": r.url,
            "author": r.author,
            "nomination_count": r.cnt,
        }
        for r in rows
    ]
    payload = {"items": items, "page": page}
    if items or page == 1:
        await cache_set_json(redis, key, payload, NOMINATIONS_CACHE_TTL)
    return payload
