"""Submit API routes."""

import uuid

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from src.apps.scraper.service import ScraperService
from src.apps.submit.dao import SubmitDAO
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
from src.common.voting import ensure_vote_write_allowed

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
    token: str | None, session: AsyncSession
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
    return payload


async def _bind_submit_identity(
    meta: SubmitMetadata, client_ip: str, session: AsyncSession
) -> VoteTokenPayload:
    """Verify the vote_token and pin server-controlled metadata fields.

    ``vote_id`` is the token subject (user_id), never the client-supplied
    value — otherwise any token holder could write as another voter.  Mirrors
    the old Rust gateway's ``generate_submit_metadata`` and the GraphQL bridge.
    ``user_ip``, ``created_at`` and ``attempt`` likewise ignore client input so
    a caller cannot forge future timestamps to pin a ballot or skew trends.
    """
    payload = await _verify_vote_token(meta.vote_token, session)
    try:
        ensure_vote_write_allowed(payload)
    except AppException as exc:
        raise HTTPException(status_code=exc.details, detail=exc.message) from exc
    meta.vote_id = payload.user_id
    meta.user_ip = client_ip
    meta.created_at = utcnow()
    meta.attempt = None
    return payload


async def _readback_user_id(
    body: QuerySubmitRequest, session: AsyncSession
) -> str:
    """Read-back is scoped by the vote_token; a raw ``vote_id`` is ignored."""
    return (await _verify_vote_token(body.vote_token, session)).user_id


async def _acquire_vote_lock(user_id: str) -> tuple[str, str]:
    redis_client = await get_redis_client()
    lock_key = f"lock-submit-{user_id}"
    lock_value = str(uuid.uuid4())
    acquired = await redis_client.set(lock_key, lock_value, nx=True, px=10_000)
    if not acquired:
        raise HTTPException(status_code=429, detail="SUBMIT_LOCKED")
    return lock_key, lock_value


async def _release_vote_lock(lock_key: str, lock_value: str) -> None:
    redis_client = await get_redis_client()
    current = await redis_client.get(lock_key)
    if current == lock_value:
        await redis_client.delete(lock_key)


@router.post("/character/", response_model=EmptyJSON)
async def submit_character_v1(
    body: CharacterSubmitRest,
    session: AsyncSession = Depends(get_db_session),
    client_ip: str = Depends(get_client_ip),
) -> EmptyJSON:
    payload = await _bind_submit_identity(body.meta, client_ip, session)
    service = SubmitService(SubmitDAO(session, payload.vote_year))
    redis_client = await get_redis_client()
    await rate_limit(payload.user_id, redis_client)
    lock_key, lock_value = await _acquire_vote_lock(payload.user_id)
    try:
        await service.submit_character(body)
    except QuestionnaireNotCompletedError as exc:
        raise HTTPException(
            status_code=422, detail="QUESTIONNAIRE_NOT_COMPLETED"
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        await _release_vote_lock(lock_key, lock_value)
    return EmptyJSON()


@router.post("/music/", response_model=EmptyJSON)
async def submit_music_v1(
    body: MusicSubmitRest,
    session: AsyncSession = Depends(get_db_session),
    client_ip: str = Depends(get_client_ip),
) -> EmptyJSON:
    payload = await _bind_submit_identity(body.meta, client_ip, session)
    service = SubmitService(SubmitDAO(session, payload.vote_year))
    redis_client = await get_redis_client()
    await rate_limit(payload.user_id, redis_client)
    lock_key, lock_value = await _acquire_vote_lock(payload.user_id)
    try:
        await service.submit_music(body)
    except QuestionnaireNotCompletedError as exc:
        raise HTTPException(
            status_code=422, detail="QUESTIONNAIRE_NOT_COMPLETED"
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        await _release_vote_lock(lock_key, lock_value)
    return EmptyJSON()


@router.post("/cp/", response_model=EmptyJSON)
async def submit_cp_v1(
    body: CPSubmitRest,
    session: AsyncSession = Depends(get_db_session),
    client_ip: str = Depends(get_client_ip),
) -> EmptyJSON:
    payload = await _bind_submit_identity(body.meta, client_ip, session)
    service = SubmitService(SubmitDAO(session, payload.vote_year))
    redis_client = await get_redis_client()
    await rate_limit(payload.user_id, redis_client)
    lock_key, lock_value = await _acquire_vote_lock(payload.user_id)
    try:
        await service.submit_cp(body)
    except QuestionnaireNotCompletedError as exc:
        raise HTTPException(
            status_code=422, detail="QUESTIONNAIRE_NOT_COMPLETED"
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        await _release_vote_lock(lock_key, lock_value)
    return EmptyJSON()


@router.post("/paper/", response_model=EmptyJSON)
async def submit_paper_v1(
    body: PaperSubmitRest,
    session: AsyncSession = Depends(get_db_session),
    client_ip: str = Depends(get_client_ip),
) -> EmptyJSON:
    payload = await _bind_submit_identity(body.meta, client_ip, session)
    service = SubmitService(SubmitDAO(session, payload.vote_year))
    redis_client = await get_redis_client()
    await rate_limit(payload.user_id, redis_client)
    lock_key, lock_value = await _acquire_vote_lock(payload.user_id)
    try:
        await service.submit_paper(body)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        await _release_vote_lock(lock_key, lock_value)
    return EmptyJSON()


@router.post("/dojin/", response_model=NominationSubmitResult)
async def submit_dojin_v1(
    body: DojinSubmitRest,
    session: AsyncSession = Depends(get_db_session),
    client_ip: str = Depends(get_client_ip),
) -> NominationSubmitResult:
    payload = await _bind_submit_identity(body.meta, client_ip, session)
    service = SubmitService(SubmitDAO(session, payload.vote_year))
    redis_client = await get_redis_client()
    await rate_limit(payload.user_id, redis_client)
    lock_key, lock_value = await _acquire_vote_lock(payload.user_id)
    try:
        result = await service.submit_dojin_nominations(
            body, get_settings(), ScraperService(),
        )
        if result.approved_list_changed:
            await invalidate_prefix(redis_client, "nominations:approved:")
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
    finally:
        await _release_vote_lock(lock_key, lock_value)
    return result


@router.post("/get-character/", response_model=CharacterSubmitRest)
async def get_submit_character_v1(
    body: QuerySubmitRequest,
    service: SubmitService = Depends(get_submit_service),
    session: AsyncSession = Depends(get_db_session),
) -> CharacterSubmitRest:
    user_id = await _readback_user_id(body, session)
    return await service.get_character_submit(user_id)


@router.post("/get-music/", response_model=MusicSubmitRest)
async def get_submit_music_v1(
    body: QuerySubmitRequest,
    service: SubmitService = Depends(get_submit_service),
    session: AsyncSession = Depends(get_db_session),
) -> MusicSubmitRest:
    user_id = await _readback_user_id(body, session)
    return await service.get_music_submit(user_id)


@router.post("/get-cp/", response_model=CPSubmitRest)
async def get_submit_cp_v1(
    body: QuerySubmitRequest,
    service: SubmitService = Depends(get_submit_service),
    session: AsyncSession = Depends(get_db_session),
) -> CPSubmitRest:
    user_id = await _readback_user_id(body, session)
    return await service.get_cp_submit(user_id)


@router.post("/get-paper/", response_model=PaperSubmitRest)
async def get_submit_paper_v1(
    body: QuerySubmitRequest,
    service: SubmitService = Depends(get_submit_service),
    session: AsyncSession = Depends(get_db_session),
) -> PaperSubmitRest:
    user_id = await _readback_user_id(body, session)
    return await service.get_paper_submit(user_id)


@router.post("/get-dojin/", response_model=DojinSubmitRest)
async def get_submit_dojin_v1(
    body: QuerySubmitRequest,
    service: SubmitService = Depends(get_submit_service),
    session: AsyncSession = Depends(get_db_session),
) -> DojinSubmitRest:
    user_id = await _readback_user_id(body, session)
    return await service.get_dojin_submit(user_id)


@router.post("/voting-status/", response_model=VotingStatus)
async def get_voting_status_v1(
    body: QuerySubmitRequest,
    service: SubmitService = Depends(get_submit_service),
    session: AsyncSession = Depends(get_db_session),
) -> VotingStatus:
    user_id = await _readback_user_id(body, session)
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
