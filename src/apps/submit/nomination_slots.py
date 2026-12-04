"""Reconcile a submitted ballot with the current, ordered nomination slots."""

from src.apps.submit.schemas import (
    DojinSubmit, NominationItemResult, NominationSubmitResult,
)
from src.db_model.dojin_nomination import DojinNomination


def nomination_item(row: DojinNomination) -> DojinSubmit:
    return DojinSubmit(
        url=row.url, title=row.title, author=row.author, dojin_type=row.dojin_type,
        reason=row.reason or "", image_url=row.image_url,
    )


def _same_work(a: DojinNomination, b: DojinNomination) -> bool:
    return a.url == b.url or bool(a.udid and a.udid == b.udid)


def reconcile_slots(
    current: list[DojinNomination],
    submitted: list[DojinNomination | None],
    result: NominationSubmitResult,
) -> list[DojinNomination]:
    """None denotes an item rejected by input checks; keep its old slot if possible."""
    if not any(submitted):
        return current

    selected: dict[int, DojinNomination] = {}
    for index, candidate in enumerate(submitted):
        if candidate is None:
            continue
        previous = next((r for r in current if r.url == candidate.url), None)
        if previous and candidate.udid is None:
            # A temporary scraper failure must not erase a known work identity.
            candidate.udid = previous.udid
            candidate.publish_date = previous.publish_date
        if any(_same_work(candidate, r) for r in selected.values()):
            result.skipped.append(NominationItemResult(index=index, reason="重复提名"))
            continue
        if (previous and previous.udid == candidate.udid
                and nomination_item(previous) == nomination_item(candidate)):
            selected[index] = previous
            result.skipped.append(NominationItemResult(index=index, reason="已在当前名单中"))
        else:
            selected[index] = candidate
            result.accepted += 1

    for index, previous in enumerate(current):
        if (index < len(submitted) and submitted[index] is None
                and not any(_same_work(previous, r) for r in selected.values())):
            selected[index] = previous
    return [row for _, row in sorted(selected.items())]
