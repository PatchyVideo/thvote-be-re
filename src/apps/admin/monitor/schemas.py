"""管理端监控接口输入输出契约(B-049)。显式模型,不返回随意 JSON。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from src.db_model.security_event import EventType, Outcome, Source


class QuestionnaireEvents(BaseModel):
    accepted: int = 0
    idempotent_noop: int = 0
    rejected: int = 0
    failed: int = 0


class SnapshotStatus(BaseModel):
    vote_year: int
    status: Literal["synced", "stale", "unknown"]
    current_revision: int
    published_revision: int | None
    last_disposition_at: datetime | None


class OverviewResponse(BaseModel):
    snapshot: SnapshotStatus
    questionnaire_participants: int
    questionnaire_events: QuestionnaireEvents
    category_totals: dict[str, int]
    distinct_ips: int
    distinct_devices: int
    submissions_by_day: list[dict[str, Any]]


class GroupItem(BaseModel):
    key: str
    voter_count: int


class GroupsResponse(BaseModel):
    kind: str
    items: list[GroupItem]


class SuspectItem(BaseModel):
    vote_id: str
    score: int
    reasons: list[str]


class SuspectsResponse(BaseModel):
    items: list[SuspectItem]
    total: int
    page: int
    page_size: int
    truncated: bool = False


class VoteRow(BaseModel):
    id: int
    vote_id: str
    user_ip: str
    device: Optional[str]
    fill_duration_ms: Optional[int]
    client_env: Optional[dict[str, Any]]
    attempt: Optional[int]
    invalidated: bool
    created_at: Optional[str]


class VotesPage(BaseModel):
    items: list[VoteRow]
    total: int
    page: int
    page_size: int


class EventItem(BaseModel):
    id: str
    occurred_at: datetime
    vote_year: int | None
    source: Source
    event_type: EventType
    outcome: Outcome
    reason_code: str | None
    provider: str | None
    ip_prefix: str | None
    ip_relation: Literal["same_ip", "same_prefix", "different_prefix", "unknown"]
    device_id: str | None
    fill_duration_ms: int | None
    ua_kind: Literal["present", "missing", "scripted"]
    business_category: str | None
    business_attempt: int | None


class QuestionnaireBatch(BaseModel):
    attempt: int | None
    created_at: datetime
    answer_count: int
    invalidated: bool


class ExclusionState(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    excluded: bool = False
    reason_code: str | None = None
    note: str | None = None
    updated_at: datetime | None = None
    actor_id: str | None = None


class AdminAuditItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    occurred_at: datetime
    request_id: str | None
    actor_kind: str
    actor_id: str
    action: str
    vote_year: int | None
    target_type: str
    target_id: str
    before_state: dict[str, Any] | None
    after_state: dict[str, Any] | None
    reason_code: str | None
    note: str | None


class AuditPage(BaseModel):
    items: list[AdminAuditItem]
    total: int
    page: int
    page_size: int


class AccountDetail(BaseModel):
    vote_year: int
    exclusion: ExclusionState
    register_date: datetime | None
    register_ip_prefix: str | None
    register_device_id: str | None
    register_to_vote_ip_match: bool | None
    register_to_questionnaire_ip_match: bool | None
    security_events: list[EventItem]
    event_total: int
    event_page: int
    event_page_size: int
    rejected_count: int
    failed_count: int
    questionnaire_batch_total: int
    questionnaire_batches: list[QuestionnaireBatch]
    vote_id: str
    votes: dict[str, list[dict[str, Any]]]
    review: Optional[dict[str, Any]] = None
    ip_groups: list[str] = []
    device_groups: list[str] = []


class ExclusionRequest(BaseModel):
    vote_year: int | None = Field(None, gt=0)
    excluded: StrictBool
    reason_code: str | None = Field(None, max_length=64)
    note: str | None = None


class ReviewRequest(BaseModel):
    vote_year: int | None = Field(None, gt=0)
    status: str = Field("", max_length=32)
    note: str = ""


class ActionResult(BaseModel):
    ok: bool
    detail: str = ""
