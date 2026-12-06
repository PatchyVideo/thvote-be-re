import json

import pytest
from sqlalchemy import select

from scripts.import_historical_rankings import import_rankings
from src.db_model.candidate import FinalRanking
from src.db_model.voteable import VoteableMusic


@pytest.mark.asyncio
async def test_import_is_readonly_by_default_idempotent_and_atomic(session, tmp_path):
    session.add(VoteableMusic(id=7, name="标准名"))
    await session.commit()
    path = tmp_path / "music.json"
    row = dict(vote_year=11, category="music", rank=1, display_rank=1, raw_name="旧译名",
               voteable_id=7, voteable_name="标准名", match_method="manual_override",
               vote_count=1, first_vote_count=0, vote_percentage=1/3,
               first_vote_percentage=0.0)
    data = dict(vote_year=11, category="music", rows=[row], total_votes=3)
    path.write_text(json.dumps(data))
    await import_rankings(session, [path], apply=False)
    async with session.begin():
        assert await session.scalar(select(FinalRanking.id)) is None

    await import_rankings(session, [path], apply=True)
    async with session.begin():
        original_id = await session.scalar(select(FinalRanking.id))
    await import_rankings(session, [path], apply=True)

    # Change the first file, then reject another department; neither may be applied.
    row.update(vote_count=2, vote_percentage=2/3)
    path.write_text(json.dumps(data))
    other = tmp_path / "other.json"
    other.write_text(json.dumps({**data, "vote_year": 10, "rows": [
        {**row, "vote_year": 10, "voteable_id": 9},
    ]}))
    with pytest.raises(ValueError, match="unknown IDs"):
        await import_rankings(session, [path, other], apply=True)
    saved = (await session.scalars(select(FinalRanking))).one()
    assert (saved.id, saved.vote_count, saved.vote_percentage) == (original_id, 1, 1/3)
    assert saved.name == "旧译名"


@pytest.mark.asyncio
async def test_report_detects_truncated_zero_vote_tail(session, tmp_path):
    data = dict(vote_year=10, category="character", total_votes=1, rows=[dict(
        vote_year=10, category="character", rank=1, display_rank=1, raw_name="甲",
        voteable_id=1, voteable_name="甲", match_method="manual_override",
        vote_count=1, first_vote_count=0, vote_percentage=1, first_vote_percentage=0,
    )])
    path = tmp_path / "cleaned_v10_character.json"
    path.write_text(json.dumps(data))
    (tmp_path / "validation_report.json").write_text(json.dumps({
        "vote_year": 10,
        "departments": {"character": {"raw_rows": 2, "total_votes": 1}},
    }))
    with pytest.raises(ValueError, match="source report"):
        await import_rankings(session, [path], apply=True)
