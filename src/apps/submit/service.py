"""Submit service layer."""

import json
from datetime import datetime, timezone

from src.apps.submit.audit import submission
from src.apps.submit.dao import SubmitDAO
from src.apps.submit.locking import lock_active_voter
from src.apps.submit.nomination_service import (
    domain_allowed,
    publish_date_eligible,
    within_window,
)
from src.apps.submit.nomination_slots import nomination_item, reconcile_slots
from src.apps.submit.schemas import (
    CharacterSubmitRest,
    CPSubmitRest,
    DojinSubmitRest,
    MusicSubmitRest,
    NominationItemResult,
    NominationSubmitResult,
    PaperSubmitRest,
    SubmitMetadata,
    VotingStatistics,
    VotingStatus,
    scrub_metadata,
)

from src.apps.scraper.service import ScraperService
from src.common.config import Settings
from src.common.security_event import Operation
from src.db_model.dojin_nomination import DojinNomination


class QuestionnaireNotCompletedError(Exception):
    """Raised when a user tries to vote before completing the questionnaire."""

    reason_code = "QUESTIONNAIRE_NOT_COMPLETED"


class InvalidCandidateError(ValueError):
    """Raised when a submitted character/music/cp id is not a candidate of the year.

    Subclass of ``ValueError`` so the REST routers keep mapping it to 422; the
    GraphQL bridge maps it to ``INVALID_CANDIDATE`` (R-04/D-09: unknown ids used
    to be stored silently and then dropped by the tally, so the user saw
    "vote submitted" while nothing counted).
    """

    reason_code = "INVALID_CANDIDATE"


class NominationClosedError(Exception):
    """Raised when nomination is attempted outside the nomination window."""

    reason_code = "NOMINATION_CLOSED"


class NominationNotConfiguredError(Exception):
    """Raised when the nomination window is not configured."""

    reason_code = "NOMINATION_NOT_CONFIGURED"


class SubmitValidator:
    """Validator for submit data."""

    # papers_json 上限:防滥用存储。前端真实问卷 ≈ 几 KB,256KB 给足余量。
    PAPERS_JSON_MAX_BYTES = 256 * 1024

    # 二创提名(PRD 2.6):共 5 个票位;字段长度按 PRD 上限。
    DOJIN_MAX_ITEMS = 5
    DOJIN_URL_MAX = 2048
    DOJIN_TITLE_MAX = 256
    DOJIN_AUTHOR_MAX = 128
    DOJIN_REASON_MAX = 1024
    DOJIN_IMAGE_URL_MAX = 2048

    # CP 组合(PRD 2.5.4):2~3 人;每人最多 4 个组合。
    CP_MIN_MEMBERS = 2
    CP_MAX_MEMBERS = 3
    CP_MAX_ITEMS = 4

    def validate_character(
        self, data: CharacterSubmitRest, canonical_ids: dict[str, str] | None = None,
    ) -> CharacterSubmitRest:
        """Validate character submit data."""
        canonical_ids = canonical_ids or {}
        chset: set[str] = set()
        first_set = False
        if len(data.characters) < 1 or len(data.characters) > 8:
            raise ValueError(f"数量{len(data.characters)}不在范围内[1,8]")
        for c in data.characters:
            if not c.id:
                raise ValueError("角色ID为空")
            if (c.reason is not None) and len(c.reason) > 4096:
                raise ValueError("理由过长")
            if bool(c.first):
                if first_set:
                    raise ValueError("多个本命")
                first_set = True
            candidate_id = canonical_ids.get(c.id, c.id)
            if candidate_id in chset:
                raise ValueError(f"{c.id}已存在")
            chset.add(candidate_id)
        return data

    def validate_music(
        self, data: MusicSubmitRest, canonical_ids: dict[str, str] | None = None,
    ) -> MusicSubmitRest:
        """Validate music submit data."""
        canonical_ids = canonical_ids or {}
        chset: set[str] = set()
        first_set = False
        if len(data.music) < 1 or len(data.music) > 12:
            raise ValueError(f"数量{len(data.music)}不在范围内[1,12]")
        for c in data.music:
            if not c.id:
                raise ValueError("曲目ID为空")
            if (c.reason is not None) and len(c.reason) > 4096:
                raise ValueError("理由过长")
            if bool(c.first):
                if first_set:
                    raise ValueError("多个本命")
                first_set = True
            candidate_id = canonical_ids.get(c.id, c.id)
            if candidate_id in chset:
                raise ValueError(f"{c.id}已存在")
            chset.add(candidate_id)
        return data

    def validate_cp(
        self, data: CPSubmitRest, canonical_ids: dict[str, str] | None = None,
    ) -> CPSubmitRest:
        """Validate CP submit data against PRD 2.5.4 combination rules.

        Rejects (message pinpoints the offending combination, as the PRD asks):
        - fewer than 2 or more than 3 members, or a blank member id;
        - a 3-member combination with a repeated member (PRD 2.5.4: "可选取两个
          相同的角色" 但 "当同一组合选择了两个相同的角色，则不能添加第三个
          角色" / "不得存在相同角色的三人组合": A,A,B 与 A,A,A 都拒绝);
        - the same combination twice (order-insensitive — "包含相同角色的组合，
          即使角色顺序不同…也视为同样的组合");
        - an ``active`` member outside the combination.

        A 2-member combination of the *same* character (A×A) is legal (PRD 2.5.4
        "可选取两个相同的角色"), so the duplicate rule only applies at 3 members.
        Combination keys are multisets — ``tuple(sorted(members))`` — never sets:
        the repeat count is part of the identity (A×A ≠ A×B), and it matches the
        recount key (``src/apps/result/compute.py``) so dedupe can't disagree
        with the tally.
        """
        canonical_ids = canonical_ids or {}
        first_set = False
        if len(data.cps) < 1 or len(data.cps) > self.CP_MAX_ITEMS:
            raise ValueError(f"数量{len(data.cps)}不在范围内[1,{self.CP_MAX_ITEMS}]")
        seen_keys: set[tuple[str, ...]] = set()
        for idx, c in enumerate(data.cps, start=1):
            if (c.reason is not None) and len(c.reason) > 4096:
                raise ValueError(f"第{idx}个组合理由过长")
            if bool(c.first):
                if first_set:
                    raise ValueError("多个本命")
                first_set = True

            members = [c.id_a, c.id_b] + ([c.id_c] if c.id_c else [])
            if any(not m for m in members):
                raise ValueError(f"第{idx}个组合存在未填写的角色")
            if not (self.CP_MIN_MEMBERS <= len(members) <= self.CP_MAX_MEMBERS):
                raise ValueError(
                    f"第{idx}个组合人数{len(members)}不在范围内"
                    f"[{self.CP_MIN_MEMBERS},{self.CP_MAX_MEMBERS}]"
                )
            members = [canonical_ids.get(member, member) for member in members]
            # 2 人组合允许 A×A（PRD「可选取两个相同的角色」）；
            # 3 人组合不允许任何重复成员（A,A,B / A,A,A 拒绝）。
            if (
                len(members) == self.CP_MAX_MEMBERS
                and len(set(members)) != len(members)
            ):
                raise ValueError(f"第{idx}个组合存在相同角色")

            key = tuple(sorted(members))
            if key in seen_keys:
                raise ValueError(f"第{idx}个组合与前面的组合重复")
            seen_keys.add(key)

            if (
                c.active is not None
                and canonical_ids.get(c.active, c.active) not in members
            ):
                raise ValueError(f"第{idx}个组合的主动方{c.active}不存在")
        return data

    def validate_paper(self, data: PaperSubmitRest) -> PaperSubmitRest:
        """Validate legacy paper submit data.

        papers_json 是不透明业务数据:前端把整棵问卷答案树序列化成一个 JSON
        字符串,结构随问卷内容逐年变化,统计侧也不读这张原始表——所以这里只把
        关「合法 JSON」+「大小上限」+「不能是空/标量载荷」,不校验内部结构
        (对齐旧 Rust 的透传语义,外加大小护栏;详见
        docs/superpowers/specs/2026-06-07-graphql-submit-bridge-design.md §5)。

        「不能是空载荷」是 R-03 的止损:``"{}"`` 这类空 JSON 曾被当作
        「已完成问卷」解锁投票,现在提交期直接拒绝(历史存量行由
        ``SubmitService._require_questionnaire`` 用同一判定兜底)。
        """
        if len(data.papers_json.encode("utf-8")) > self.PAPERS_JSON_MAX_BYTES:
            raise ValueError("问卷数据过大")
        try:
            payload = json.loads(data.papers_json)
        except (json.JSONDecodeError, ValueError):
            raise ValueError("问卷数据不是合法 JSON，请重试")
        if not isinstance(payload, (dict, list)) or not payload:
            raise ValueError("问卷数据为空")
        return data

    @staticmethod
    def is_paper_meaningful(papers_json: str | None) -> bool:
        """True when a stored ``raw_paper`` payload is a non-empty container.

        Shared by ``validate_paper`` (write path) and the vote gate (read path)
        so a row written before this rule existed cannot keep unlocking voting.
        """
        if not papers_json:
            return False
        try:
            payload = json.loads(papers_json)
        except (json.JSONDecodeError, ValueError, TypeError):
            return False
        return isinstance(payload, (dict, list)) and len(payload) > 0

    def validate_dojin(self, data: DojinSubmitRest) -> DojinSubmitRest:
        """Validate dojin submit data (PRD 2.6: 5 nomination slots + lengths)."""
        if not 1 <= len(data.dojins) <= self.DOJIN_MAX_ITEMS:
            raise ValueError(
                f"数量{len(data.dojins)}不在范围内[1,{self.DOJIN_MAX_ITEMS}]"
            )
        for idx, item in enumerate(data.dojins, start=1):
            if len(item.author) > self.DOJIN_AUTHOR_MAX:
                raise ValueError(f"第{idx}条作者名过长")
            if len(item.reason) > self.DOJIN_REASON_MAX:
                raise ValueError(f"第{idx}条理由过长")
            if len(item.title) > self.DOJIN_TITLE_MAX:
                raise ValueError(f"第{idx}条作品名过长")
            if len(item.url) > self.DOJIN_URL_MAX:
                raise ValueError(f"第{idx}条URL过长")
            if (
                item.image_url is not None
                and len(item.image_url) > self.DOJIN_IMAGE_URL_MAX
            ):
                raise ValueError(f"第{idx}条图片链接过长")
        return data


class SubmitService:
    """Service for submit operations."""

    def __init__(self, submit_dao: SubmitDAO):
        self.submit_dao = submit_dao
        self.validator = SubmitValidator()

    async def _require_questionnaire(self, vote_id: str) -> None:
        """Require current-year saved V2 answers to meet the completion policy."""
        from src.apps.questionnaire.dao import QuestionnaireDAO
        from src.apps.questionnaire.service import QuestionnaireService

        await lock_active_voter(self.submit_dao.session, vote_id)
        year = self.submit_dao.vote_year
        qsvc = QuestionnaireService(QuestionnaireDAO(self.submit_dao.session))
        answers = await qsvc.get_answers(vote_id, year)
        if not answers or not await qsvc.is_complete(vote_id, year, answers=answers):
            raise QuestionnaireNotCompletedError(vote_id)

    async def _require_candidates(
        self,
        category: str,
        tokens: list[str],
        *,
        extra_tokens: list[str] | None = None,
    ) -> dict[str, str]:
        """Reject unknown candidates and resolve identities for validation.

        The tally drops unknown ids (``compute.dropped``) while the submit is
        stored, so callers saw "submitted" for a ballot that counted nothing.
        Tokens are matched exactly like the tally does (canonical ``candidate_id``
        or the legacy 8-hex ``old_id``).
        Extra references (e.g. CP active members) are resolved when known but
        checked against the actual members by the ballot validator.

        Fail-open only when the year has **no** candidates imported at all —
        there is no whitelist to check against, and such a deployment cannot
        tally anything anyway.  A partially imported year still validates.
        """
        from src.apps.result.whitelist import load_whitelist_db

        whitelist = await load_whitelist_db(
            self.submit_dao.session, category, self.submit_dao.vote_year
        )
        if not whitelist.entries:
            return {}
        unknown = sorted(
            {token for token in tokens if token and token not in whitelist}
        )
        if unknown:
            raise InvalidCandidateError(f"候选{unknown[0]}不存在")
        return {
            token: canonical for token in [*tokens, *(extra_tokens or [])]
            if (canonical := whitelist.canonical(token)) is not None
        }

    async def submit_character(self, data: CharacterSubmitRest) -> int:
        """Submit character votes."""
        async with submission(
            "vote_character", self.submit_dao.session, data.meta,
            self.submit_dao.vote_year, user_id=data.meta.vote_id,
        ):
            await self._require_questionnaire(data.meta.vote_id)
            canonical_ids = await self._require_candidates(
                "character", [c.id for c in data.characters]
            )
            validated = self.validator.validate_character(data, canonical_ids)
            row_data = {
                **validated.meta.model_dump(exclude={"vote_token"}),
                "payload": [x.model_dump() for x in validated.characters],
            }
            return await self.submit_dao.create_character_submit(row_data)

    async def get_character_submit(self, vote_id: str) -> CharacterSubmitRest:
        """Get character submit for a vote ID."""
        row = await self.submit_dao.get_character_submit(vote_id)
        if row is None:
            return CharacterSubmitRest(characters=[], meta=SubmitMetadata())
        return CharacterSubmitRest(
            characters=row["payload"],
            meta=scrub_metadata(
                SubmitMetadata(
                    vote_id=row["vote_id"],
                    attempt=row["attempt"],
                    created_at=row["created_at"],
                    user_ip=row["user_ip"],
                    additional_fingreprint=row["additional_fingreprint"],
                )
            ),
        )

    async def submit_music(self, data: MusicSubmitRest) -> int:
        """Submit music votes."""
        async with submission(
            "vote_music", self.submit_dao.session, data.meta,
            self.submit_dao.vote_year, user_id=data.meta.vote_id,
        ):
            await self._require_questionnaire(data.meta.vote_id)
            canonical_ids = await self._require_candidates(
                "music", [c.id for c in data.music]
            )
            validated = self.validator.validate_music(data, canonical_ids)
            row_data = {
                **validated.meta.model_dump(exclude={"vote_token"}),
                "payload": [x.model_dump() for x in validated.music],
            }
            return await self.submit_dao.create_music_submit(row_data)

    async def get_music_submit(self, vote_id: str) -> MusicSubmitRest:
        """Get music submit for a vote ID."""
        row = await self.submit_dao.get_music_submit(vote_id)
        if row is None:
            return MusicSubmitRest(music=[], meta=SubmitMetadata())
        return MusicSubmitRest(
            music=row["payload"],
            meta=scrub_metadata(
                SubmitMetadata(
                    vote_id=row["vote_id"],
                    attempt=row["attempt"],
                    created_at=row["created_at"],
                    user_ip=row["user_ip"],
                    additional_fingreprint=row["additional_fingreprint"],
                )
            ),
        )

    async def submit_cp(self, data: CPSubmitRest) -> int:
        """Submit CP votes."""
        async with submission(
            "vote_cp", self.submit_dao.session, data.meta,
            self.submit_dao.vote_year, user_id=data.meta.vote_id,
        ):
            await self._require_questionnaire(data.meta.vote_id)
            canonical_ids = await self._require_candidates(
                "character",
                [
                    member
                    for cp in data.cps
                    for member in (cp.id_a, cp.id_b, cp.id_c)
                    if member
                ],
                extra_tokens=[cp.active for cp in data.cps if cp.active],
            )
            validated = self.validator.validate_cp(data, canonical_ids)
            row_data = {
                **validated.meta.model_dump(exclude={"vote_token"}),
                "payload": [x.model_dump() for x in validated.cps],
            }
            return await self.submit_dao.create_cp_submit(row_data)

    async def get_cp_submit(self, vote_id: str) -> CPSubmitRest:
        """Get CP submit for a vote ID."""
        row = await self.submit_dao.get_cp_submit(vote_id)
        if row is None:
            return CPSubmitRest(cps=[], meta=SubmitMetadata())
        return CPSubmitRest(
            cps=row["payload"],
            meta=scrub_metadata(
                SubmitMetadata(
                    vote_id=row["vote_id"],
                    attempt=row["attempt"],
                    created_at=row["created_at"],
                    user_ip=row["user_ip"],
                    additional_fingreprint=row["additional_fingreprint"],
                )
            ),
        )

    async def submit_paper(self, data: PaperSubmitRest) -> int:
        """Submit paper votes."""
        validated = self.validator.validate_paper(data)
        row_data = {
            "vote_id": validated.meta.vote_id,
            "attempt": validated.meta.attempt,
            "created_at": validated.meta.created_at,
            "user_ip": validated.meta.user_ip,
            "additional_fingreprint": validated.meta.additional_fingreprint,
            "fill_duration_ms": validated.meta.fill_duration_ms,
            "client_env": validated.meta.client_env,
            "papers_json": validated.papers_json,
        }
        return await self.submit_dao.create_paper_submit(row_data)

    async def get_paper_submit(self, vote_id: str) -> PaperSubmitRest:
        """Get paper submit for a vote ID."""
        row = await self.submit_dao.get_paper_submit(vote_id)
        if row is None:
            return PaperSubmitRest(papers_json="{}", meta=SubmitMetadata())
        return PaperSubmitRest(
            papers_json=row["papers_json"],
            meta=scrub_metadata(
                SubmitMetadata(
                    vote_id=row["vote_id"],
                    attempt=row["attempt"],
                    created_at=row["created_at"],
                    user_ip=row["user_ip"],
                    additional_fingreprint=row["additional_fingreprint"],
                )
            ),
        )

    async def submit_dojin_nominations(
        self, data: DojinSubmitRest, settings: Settings, scraper: ScraperService,
        now: datetime | None = None,
    ) -> NominationSubmitResult:
        """Replace the current ballot, retaining prior review decisions."""
        async with submission(
            "vote_dojin", self.submit_dao.session, data.meta,
            self.submit_dao.vote_year, user_id=data.meta.vote_id,
        ) as event:
            return await self._nominate(data, settings, scraper, now, event)

    async def _nominate(
        self, data: DojinSubmitRest, settings: Settings, scraper: ScraperService,
        now: datetime | None, event: Operation,
    ) -> NominationSubmitResult:
        now = now or datetime.now(timezone.utc)
        self.validator.validate_dojin(data)
        if not settings.nomination_start_iso and not settings.nomination_end_iso:
            raise NominationNotConfiguredError()
        if not within_window(
            now, settings.nomination_start_iso, settings.nomination_end_iso,
        ):
            raise NominationClosedError()

        year = self.submit_dao.vote_year
        voter = data.meta.vote_id
        result = NominationSubmitResult()
        submitted: list[DojinNomination | None] = []
        # Resolve external metadata before acquiring database locks.
        for index, item in enumerate(data.dojins):
            if not domain_allowed(item.url, settings.dojin_domain_allowlist):
                result.rejected.append(
                    NominationItemResult(index=index, reason="域名不允许")
                )
                submitted.append(None)
                continue
            udid, published = await self._scrape_meta(scraper, item.url)
            if not publish_date_eligible(
                published, settings.work_eligible_start_iso,
                settings.work_eligible_end_iso,
            ):
                result.rejected.append(
                    NominationItemResult(index=index, reason="作品发布时间不符")
                )
                submitted.append(None)
                continue
            submitted.append(DojinNomination(
                vote_year=year, vote_id=voter, status="pending",
                udid=udid or None, publish_date=published, **item.model_dump(),
            ))

        if not any(submitted):
            await self.submit_dao.session.rollback()
            await event.record_detached("rejected", "NOMINATION_REJECTED")
            return result

        current = await self.submit_dao.current_nominations(
            voter, year, for_update=True,
        )
        desired = reconcile_slots(current, submitted, result)
        result.approved_list_changed = any(
            row.status == "approved" and row not in desired for row in current
        )
        archive = {
            **data.meta.model_dump(exclude={"vote_token"}),
            "vote_year": year,
            "payload": [item.model_dump() for item in data.dojins],
        }
        await self.submit_dao.save_nomination_ballot(current, desired, archive)
        return result

    @staticmethod
    async def _scrape_meta(scraper, url: str):
        """Return (udid, publish_date) from scraper; (None, None) on failure."""
        import asyncio

        try:
            resp = await asyncio.wait_for(scraper.scrape_url(url), timeout=5)
        except Exception:
            return None, None
        data = getattr(resp, "data", None)
        if data is None:
            return None, None
        udid = getattr(data, "udid", None)
        ptime = getattr(data, "ptime", None)
        publish_date = None
        if ptime:
            try:
                publish_date = datetime.fromisoformat(
                    str(ptime).replace("Z", "+00:00")
                )
                if publish_date.tzinfo is None:
                    publish_date = publish_date.replace(tzinfo=timezone.utc)
            except ValueError:
                publish_date = None
        return udid, publish_date

    async def get_dojin_submit(self, vote_id: str) -> DojinSubmitRest:
        year = self.submit_dao.vote_year
        rows = await self.submit_dao.current_nominations(vote_id, year)
        metadata = await self.submit_dao.latest_dojin_metadata(vote_id, year)
        return DojinSubmitRest(
            dojins=[nomination_item(row) for row in rows],
            meta=scrub_metadata(SubmitMetadata(**(metadata or {}))),
        )

    async def get_voting_status(self, vote_id: str) -> VotingStatus:
        """Get voting status for a vote ID."""
        status = await self.submit_dao.has_submit(vote_id)
        return VotingStatus(**status)

    async def get_voting_statistics(self) -> VotingStatistics:
        """Get voting statistics."""
        stats = await self.submit_dao.get_statistics()
        return VotingStatistics(**stats)
