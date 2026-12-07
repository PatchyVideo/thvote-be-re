"""Legacy ``/user-token-status`` compat endpoint — parity with the old Rust
gateway handler (``thvote-be/gateway/src/main.rs::user_token_status``).

The frontend logs the user out unless the response is ``{"status": "valid"}``,
so these tests pin the exact branching: invalid token -> "invalid"; valid token
-> "valid" (+ voting_status / papers_json only when a usable vote_token is
present).
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from freezegun import freeze_time

from src.api.rest.legacy.router import TokenStatusInputs, user_token_status
from src.apps.submit.schemas import PaperSubmitRest, SubmitMetadata, VotingStatus
from src.common.security.jwt import create_session_token, create_vote_token


class _FakeSubmitService:
    """Records the vote_id used to query, so we can assert it's the vote
    token's user_id (not the request body)."""

    def __init__(self, voting_status: VotingStatus, papers_json: str = "{}") -> None:
        self._vs = voting_status
        self._papers_json = papers_json
        self.voting_status_calls: list[str] = []
        self.paper_calls: list[str] = []

    async def get_voting_status(self, vote_id: str) -> VotingStatus:
        self.voting_status_calls.append(vote_id)
        return self._vs

    async def get_paper_submit(self, vote_id: str) -> PaperSubmitRest:
        self.paper_calls.append(vote_id)
        return PaperSubmitRest(papers_json=self._papers_json, meta=SubmitMetadata())


class _FakeUserDAO:
    def __init__(self, active_ids: set[str] | None = None) -> None:
        self._active = active_ids if active_ids is not None else {"user-1", "user-9"}

    async def is_active_user(self, user_id: str) -> bool:
        return user_id in self._active


async def _status(body, service, user_dao):
    with patch("src.api.rest.legacy.router.SubmitService", return_value=service):
        return await user_token_status(body, None, user_dao)


def _vs(**over: bool) -> VotingStatus:
    base = dict(characters=False, musics=False, cps=False, papers=False, dojin=False)
    base.update(over)
    return VotingStatus(**base)


@pytest.mark.asyncio
async def test_invalid_user_token_returns_invalid() -> None:
    svc = _FakeSubmitService(_vs())
    out = await _status(
        TokenStatusInputs(user_token="not.a.token"), svc, _FakeUserDAO()
    )
    assert out.status == "invalid"
    assert out.voting_status is None
    assert svc.voting_status_calls == []  # submissions never queried


@pytest.mark.asyncio
async def test_session_token_in_user_field_only() -> None:
    """A vote token in the user_token slot must be rejected (wrong audience)."""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = datetime(2026, 12, 31, tzinfo=UTC)
    with freeze_time("2026-06-01"):
        vote = create_vote_token("user-1", start, end)
        out = await _status(
            TokenStatusInputs(user_token=vote),
            _FakeSubmitService(_vs()),
            _FakeUserDAO(),
        )
    assert out.status == "invalid"


@pytest.mark.asyncio
async def test_removed_user_returns_invalid_without_querying_submissions() -> None:
    svc = _FakeSubmitService(_vs(characters=True))
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = datetime(2026, 12, 31, tzinfo=UTC)
    with freeze_time("2026-06-01"):
        session = create_session_token("user-banned")
        vote = create_vote_token("user-banned", start, end)
        out = await _status(
            TokenStatusInputs(user_token=session, vote_token=vote),
            svc,
            _FakeUserDAO(active_ids={"user-1"}),
        )
    assert out.status == "invalid"
    assert out.voting_status is None
    assert svc.voting_status_calls == []


@pytest.mark.asyncio
async def test_mismatched_vote_token_subject_is_ignored() -> None:
    """A vote_token belonging to another user must not expose their status."""
    svc = _FakeSubmitService(_vs(characters=True, papers=True), papers_json='{"q":1}')
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = datetime(2026, 12, 31, tzinfo=UTC)
    with freeze_time("2026-06-01"):
        session = create_session_token("user-1")
        other_vote = create_vote_token("user-9", start, end)
        out = await _status(
            TokenStatusInputs(user_token=session, vote_token=other_vote),
            svc,
            _FakeUserDAO(),
        )
    assert out.status == "valid"
    assert out.voting_status is None
    assert out.papers_json is None
    assert svc.voting_status_calls == []


@pytest.mark.asyncio
async def test_valid_user_no_vote_token_is_valid_without_status() -> None:
    svc = _FakeSubmitService(_vs())
    token = create_session_token("user-1")
    out = await _status(
        TokenStatusInputs(user_token=token, vote_token=""), svc, _FakeUserDAO()
    )
    assert out.status == "valid"
    assert out.voting_status is None
    assert svc.voting_status_calls == []


@pytest.mark.asyncio
async def test_valid_user_invalid_vote_token_is_valid_without_status() -> None:
    svc = _FakeSubmitService(_vs())
    token = create_session_token("user-1")
    out = await _status(
        TokenStatusInputs(user_token=token, vote_token="garbage"),
        svc,
        _FakeUserDAO(),
    )
    assert out.status == "valid"
    assert out.voting_status is None


@pytest.mark.asyncio
async def test_valid_tokens_attach_voting_status_no_papers() -> None:
    svc = _FakeSubmitService(_vs(characters=True, papers=False))
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = datetime(2026, 12, 31, tzinfo=UTC)
    with freeze_time("2026-06-01"):
        session = create_session_token("user-9")
        vote = create_vote_token("user-9", start, end)
        out = await _status(
            TokenStatusInputs(user_token=session, vote_token=vote),
            svc,
            _FakeUserDAO(),
        )
    assert out.status == "valid"
    assert out.voting_status is not None
    assert out.voting_status.characters is True
    assert out.papers_json is None  # papers not done -> not fetched
    assert svc.voting_status_calls == ["user-9"]  # queried by vote token's user_id
    assert svc.paper_calls == []


@pytest.mark.asyncio
async def test_valid_tokens_with_papers_include_papers_json() -> None:
    svc = _FakeSubmitService(_vs(papers=True), papers_json='{"q":1}')
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = datetime(2026, 12, 31, tzinfo=UTC)
    with freeze_time("2026-06-01"):
        session = create_session_token("user-9")
        vote = create_vote_token("user-9", start, end)
        out = await _status(
            TokenStatusInputs(user_token=session, vote_token=vote),
            svc,
            _FakeUserDAO(),
        )
    assert out.status == "valid"
    assert out.papers_json == '{"q":1}'
    assert svc.paper_calls == ["user-9"]
