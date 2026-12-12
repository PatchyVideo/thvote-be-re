"""Recompute registration IP correlation fields from original evidence only."""

import argparse
import asyncio
import json
import sys
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, raiseload

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.common.crypto import ip_blind_index, ip_prefix, normalize_ip
from src.common.database import get_session_maker
from src.db_model.user import User


async def backfill(session: AsyncSession, *, apply: bool = False) -> dict[str, int]:
    counts = {"scanned": 0, "unavailable": 0, "changed": 0}
    stmt = select(User).options(
        load_only(User.id, User.register_ip_enc, User.register_ip_address,
                  User.register_ip_idx, User.register_ip_prefix),
        raiseload(User.identities),
    ).execution_options(yield_per=500)
    users = await session.stream_scalars(stmt)
    async for batch in users.partitions():
        for user in batch:
            counts["scanned"] += 1
            ip = normalize_ip(user.register_ip_plain)
            if ip is None:
                counts["unavailable"] += 1
                continue
            index, prefix = ip_blind_index(ip), ip_prefix(ip)
            if (index, prefix) == (user.register_ip_idx, user.register_ip_prefix):
                continue
            counts["changed"] += 1
            if apply:
                user.register_ip_idx, user.register_ip_prefix = index, prefix
        if apply:
            await session.flush()
    if apply:
        await session.commit()
    return counts


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Report only (default)")
    mode.add_argument("--apply", action="store_true", help="Commit changed fields")
    args = parser.parse_args()
    maker = get_session_maker()
    async with maker() as session:
        counts = await backfill(session, apply=args.apply)
    print(json.dumps({"mode": "apply" if args.apply else "dry-run", **counts}))


if __name__ == "__main__":
    asyncio.run(main())
