"""Validate cleaned department rankings; replace complete archives only with --apply."""

import argparse
import asyncio
import json
from collections.abc import Sequence
from math import isclose
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.common.database import get_engine
from src.db_model.candidate import FinalRanking
from src.db_model.voteable import VoteableCharacter, VoteableMusic

Category = Literal["character", "music"]
Positive = Annotated[int, Field(gt=0)]
Count = Annotated[int, Field(ge=0)]
Ratio = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]


class HistoricalRow(BaseModel):
    model_config = ConfigDict(strict=True)
    vote_year: Positive
    category: Category
    rank: Positive
    display_rank: Positive
    raw_name: Annotated[str, Field(min_length=1, max_length=255)]
    voteable_id: Positive
    voteable_name: Annotated[str, Field(min_length=1)]
    match_method: Literal["exact_name_jp_work_date", "manual_override"]
    vote_count: Count
    first_vote_count: Count
    vote_percentage: Ratio
    first_vote_percentage: Ratio


class DepartmentRanking(BaseModel):
    model_config = ConfigDict(strict=True)
    vote_year: Positive
    category: Category
    total_votes: Count
    rows: Annotated[list[HistoricalRow], Field(min_length=1)]

    def validate_ranks(self) -> None:
        previous_votes = None
        display_rank = 0
        ids = set()
        for ordinal, row in enumerate(self.rows, start=1):
            votes, first = row.vote_count, row.first_vote_count
            if votes != previous_votes:
                display_rank = ordinal
            if (
                (row.vote_year, row.category) != (self.vote_year, self.category)
                or row.rank != ordinal or row.display_rank != display_rank
                or (previous_votes is not None and votes > previous_votes)
                or not first <= votes <= self.total_votes or row.voteable_id in ids
            ):
                raise ValueError(f"Invalid scope, rank, counts or ID at row {ordinal}")
            expected = votes / self.total_votes if self.total_votes else 0.0
            expected_first = first / votes if votes else 0.0
            if not (
                isclose(row.vote_percentage, expected, rel_tol=0, abs_tol=1e-12)
                and isclose(row.first_vote_percentage, expected_first,
                            rel_tol=0, abs_tol=1e-12)
            ):
                raise ValueError(f"Percentage mismatch at row {ordinal}")
            previous_votes = votes
            ids.add(row.voteable_id)


async def import_rankings(
    session: AsyncSession, paths: Sequence[Path], *, apply: bool,
) -> int:
    scopes = set()
    total = 0
    async with session.begin():
        for path in paths:
            ranking = DepartmentRanking.model_validate_json(path.read_bytes())
            ranking.validate_ranks()
            year, category = ranking.vote_year, ranking.category
            # Frozen exports carry the original counts, including the zero-vote tail.
            report = path.with_name("validation_report.json")
            if report.is_file():
                source = json.loads(report.read_bytes())
                stats = source["departments"][category]
                if (source["vote_year"], stats["raw_rows"], stats["total_votes"]) != (
                    year, len(ranking.rows), ranking.total_votes,
                ):
                    raise ValueError(f"{path.name}: source report count/year mismatch")
            if (year, category) in scopes:
                raise ValueError(f"Repeated department in input: {year}/{category}")
            scopes.add((year, category))
            model = VoteableMusic if category == "music" else VoteableCharacter
            ids = {r.voteable_id for r in ranking.rows}
            found = await session.scalars(select(model.id).where(model.id.in_(ids)))
            missing = ids.difference(found)
            if missing:
                raise ValueError(f"{year}/{category}: unknown IDs {sorted(missing)}")
            if apply:
                scope = (FinalRanking.vote_year == year,
                         FinalRanking.category == category)
                records = [
                    dict(
                        vote_year=year, category=category, rank=r.rank,
                        display_rank=r.display_rank, name=r.raw_name,
                        voteable_id=r.voteable_id, vote_count=r.vote_count,
                        first_vote_count=r.first_vote_count,
                        vote_percentage=r.vote_percentage,
                        first_vote_percentage=r.first_vote_percentage,
                    )
                    for r in ranking.rows
                ]
                columns = [getattr(FinalRanking, key) for key in records[0]]
                existing = await session.execute(
                    select(*columns).where(*scope).order_by(FinalRanking.rank)
                )
                if existing.mappings().all() != records:
                    await session.execute(delete(FinalRanking).where(*scope))
                    await session.execute(insert(FinalRanking), records)
                stored = await session.scalar(
                    select(func.count()).select_from(FinalRanking).where(*scope)
                )
                if stored != len(ranking.rows):
                    raise ValueError(f"{year}/{category}: archive row count mismatch")
            total += len(ranking.rows)
            print(f"validated {year}/{category}: {len(ranking.rows)} rows, "
                  f"{ranking.total_votes} ballots")
    return total


async def run(paths: list[Path], apply: bool) -> None:
    engine = get_engine()
    try:
        async with AsyncSession(engine) as session:
            total = await import_rankings(session, paths, apply=apply)
    finally:
        await engine.dispose()
    if apply:
        print(f"已写入 {total} 行。需重算目标届主榜以刷新 Redis 快照与 snapshot_version。")
    else:
        print(f"dry-run：已校验 {total} 行，未写入。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", type=Path, nargs="+")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="apply", action="store_false")
    mode.add_argument("--apply", action="store_true")
    parser.set_defaults(apply=False)
    args = parser.parse_args()
    asyncio.run(run(args.paths, args.apply))
