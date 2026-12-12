"""GraphQL bridge for structured questionnaire (v2) submit + read-back.

voteToken → user_id(vote_id);answer state 用 JSON 标量承载
QuestionnaireAnswerStateV2(结构复杂且逐年变,标量最省事,与 result 查询同风格)。
"""
from __future__ import annotations

from typing import Optional

import strawberry

from src.api.graphql.errors import map_app_errors
from src.api.graphql.resolvers.submit_bridge import (
    _server_meta,
    ensure_active_voter,
    vote_user_id,
)
from src.api.graphql.types import JSON
from src.apps.questionnaire.dao import QuestionnaireDAO
from src.apps.questionnaire.service import QuestionnaireService
from src.apps.submit.audit import submission
from src.apps.submit.locking import submission_lock
from src.common.config import get_settings
from src.common.database import get_db_session
from src.common.middleware.rate_limit import get_redis_client, rate_limit

_SERVICE = "submit-handler"


@strawberry.type
class PaperV2Mutation:
    @strawberry.mutation
    async def submit_paper_v2(
        self, info: strawberry.Info, vote_token: str, answers: JSON,
        device_id: Optional[str] = None, client_env: Optional[str] = None,
        fill_duration_ms: Optional[int] = None,
    ) -> bool:
        async with map_app_errors(service=_SERVICE):
            year = get_settings().vote_year
            meta = _server_meta("", info, device_id, fill_duration_ms, client_env)
            async for db in get_db_session():
                async with submission("questionnaire_submit", db, meta, year) as event:
                    event.source = "graphql"
                    user_id = event.user_id = vote_user_id(vote_token, writing=True)
                    redis_client = await get_redis_client()
                    await rate_limit(user_id, redis_client, audit_ip=False)
                    async with submission_lock(user_id, redis_client):
                        await ensure_active_voter(db, user_id)
                        svc = QuestionnaireService(QuestionnaireDAO(db))
                        await svc.submit_answers(user_id, year, answers)
                        return True
        raise RuntimeError("unreachable")  # pragma: no cover


@strawberry.type
class PaperV2Query:
    @strawberry.field
    async def get_paper_v2(
        self, info: strawberry.Info, vote_token: str
    ) -> JSON:
        async with map_app_errors(service=_SERVICE):
            user_id = vote_user_id(vote_token)
            year = get_settings().vote_year
            async for db in get_db_session():
                await ensure_active_voter(db, user_id)
                svc = QuestionnaireService(QuestionnaireDAO(db))
                return await svc.get_answers(user_id, year)
        raise RuntimeError("unreachable")  # pragma: no cover
