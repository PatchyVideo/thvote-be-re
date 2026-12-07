"""Submit schemas for request/response validation."""

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field, field_validator

from src.apps.submit.metadata import normalize_device_id, normalize_fill_duration


def utcnow() -> datetime:
    return datetime.now(tz=timezone.utc)


class SubmitMetadata(BaseModel):
    vote_token: str | None = None
    vote_id: str = "<unknown>"
    attempt: int | None = None
    created_at: datetime = Field(default_factory=utcnow)
    user_ip: str = "<unknown>"
    additional_fingreprint: str | None = None
    fill_duration_ms: int | None = None
    client_env: dict | None = None

    @field_validator("additional_fingreprint", mode="before")
    @classmethod
    def validate_device_id(cls, value: object) -> str | None:
        return normalize_device_id(value)

    @field_validator("fill_duration_ms", mode="before")
    @classmethod
    def validate_fill_duration(cls, value: object) -> int | None:
        return normalize_fill_duration(value)

    @field_validator("client_env", mode="before")
    @classmethod
    def validate_client_env(cls, value: object) -> dict | None:
        return value if isinstance(value, dict) else None


class CharacterSubmit(BaseModel):
    id: str
    reason: str | None = None
    first: bool | None = None


class MusicSubmit(BaseModel):
    id: str
    reason: str | None = None
    first: bool | None = None


class CPSubmit(BaseModel):
    id_a: str
    id_b: str
    id_c: str | None = None
    active: str | None = None
    first: bool | None = None
    reason: str | None = None


class DojinSubmit(BaseModel):
    dojin_type: str
    url: str
    title: str
    author: str
    reason: str
    image_url: str | None = None


class CharacterSubmitRest(BaseModel):
    characters: list[CharacterSubmit]
    meta: SubmitMetadata


class MusicSubmitRest(BaseModel):
    music: list[MusicSubmit]
    meta: SubmitMetadata


class CPSubmitRest(BaseModel):
    cps: list[CPSubmit]
    meta: SubmitMetadata


class PaperSubmitRest(BaseModel):
    papers_json: str
    meta: SubmitMetadata


class DojinSubmitRest(BaseModel):
    dojins: list[DojinSubmit]
    meta: SubmitMetadata


class QuerySubmitRequest(BaseModel):
    """Read-back request: the caller proves identity with ``vote_token``.

    ``vote_id`` is accepted but ignored.  It survives only so pre-2026-09-13
    clients that still send ``{"vote_id": ...}`` get a clean 401 instead of a
    422; drop it once no caller sends it (see docs/api/voteable-api-contract.md §3.3).
    """

    vote_token: str | None = None
    vote_id: str | None = None


class VotingStatus(BaseModel):
    characters: bool
    musics: bool
    cps: bool
    papers: bool
    dojin: bool


class VotingStatistics(BaseModel):
    num_user: int
    num_finished_paper: int
    num_finished_voting: int
    num_character: int
    num_cp: int
    num_music: int
    num_dojin: int


class EmptyJSON(BaseModel):
    ok: bool = True


class NominationItemResult(BaseModel):
    index: int
    reason: str


class NominationSubmitResult(EmptyJSON):
    approved_list_changed: bool = Field(default=False, exclude=True)
    accepted: int = 0
    rejected: list[NominationItemResult] = Field(default_factory=list)
    skipped: list[NominationItemResult] = Field(default_factory=list)


def scrub_metadata(meta: SubmitMetadata) -> SubmitMetadata:
    data: dict[str, Any] = meta.model_dump()
    data["additional_fingreprint"] = None
    data["user_ip"] = ""
    data["vote_id"] = ""
    return SubmitMetadata(**data)
