"""REST API v1 endpoints - combine all module routers."""

from fastapi import APIRouter, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError

from src.apps.admin.monitor.router import monitor_router
from src.apps.admin.router import router as admin_router
from src.apps.autocomplete.router import router as autocomplete_router
from src.apps.questionnaire.admin_router import router as questionnaire_admin_router
from src.apps.questionnaire.router import router as questionnaire_router
from src.apps.questionnaire.submission_admin_router import (
    router as questionnaire_submissions_router,
)
from src.apps.result.router import router as result_router
from src.apps.scraper.router import router as scraper_router
from src.apps.submit.metadata import build_client_env, normalize_fill_duration
from src.apps.submit.router import router as submit_router
from src.apps.user.router import router as user_router
from src.apps.vote_objects.router import router as vote_objects_router
from src.common.config import get_settings
from src.common.security_event import Operation
from src.db_model.security_event import EventType

api_router = APIRouter(prefix="/api/v1")

api_router.include_router(submit_router)
api_router.include_router(user_router)
api_router.include_router(vote_objects_router)
api_router.include_router(result_router)
api_router.include_router(scraper_router)
api_router.include_router(autocomplete_router)
api_router.include_router(questionnaire_router)
api_router.include_router(questionnaire_admin_router)
api_router.include_router(questionnaire_submissions_router)
api_router.include_router(admin_router)
api_router.include_router(monitor_router)

# These requests failed FastAPI parsing before their service could observe them.
_VALIDATION_EVENTS: dict[str, EventType] = {
    "submit_character_v1": "vote_character", "submit_music_v1": "vote_music",
    "submit_cp_v1": "vote_cp", "submit_dojin_v1": "vote_dojin",
    "login_email": "auth_login", "login_email_password": "auth_login",
    "login_phone": "auth_login", "send_email_code": "auth_send_code",
    "send_sms_code": "auth_send_code", "update_email": "auth_contact",
    "update_phone": "auth_contact",
}


async def record_invalid_request(
    request: Request, exc: RequestValidationError
) -> Response:
    route = request.scope.get("route")
    if route and (kind := _VALIDATION_EVENTS.get(route.name)):
        if kind.startswith("vote_"):
            # Keep only allowed telemetry, never the claimed identity.
            raw = exc.body.get("meta") if isinstance(exc.body, dict) else None
            meta = raw if isinstance(raw, dict) else {}
            event = Operation(
                kind,
                vote_year=get_settings().vote_year,
                device_id=meta.get("additional_fingreprint"),
                fill_duration_ms=normalize_fill_duration(meta.get("fill_duration_ms")),
                client_env=build_client_env(
                    meta.get("client_env"), request.headers.get("user-agent")
                ),
            )
        else:
            event = Operation(kind)
        await event.record_detached("rejected", "INVALID_CONTENT")
    return await request_validation_exception_handler(request, exc)
