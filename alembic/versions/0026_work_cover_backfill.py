"""Backfill verified November 2026 work covers; never create or reclassify works."""
from logging import getLogger

from alembic import op
import sqlalchemy as sa

revision = "0026_work_cover_backfill"
down_revision = "0025_work_image_url"
branch_labels = None
depends_on = None

logger = getLogger(__name__)

# Source: albumlist_covers.csv (2026-11-28), matched by catalog name and type.
_COVERS = (
    ('东方灵异传', 'old',
     'https://image.touhou.ai/i/2026/11/28/6b0a50d4e27fc.jpg'),
    ('东方封魔录', 'old',
     'https://image.touhou.ai/i/2026/11/28/6b0a4aa24f0c9.jpg'),
    ('东方梦时空', 'old',
     'https://image.touhou.ai/i/2026/11/28/6b0a4aa91859b.jpg'),
    ('东方幻想乡', 'old',
     'https://image.touhou.ai/i/2026/11/28/6b0a5112b8c60.jpg'),
    ('东方怪绮谈', 'old',
     'https://image.touhou.ai/i/2026/11/28/6b0a4aa7ef3b6.jpg'),
    ('东方红魔乡', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a511594598.png'),
    ('东方妖妖梦', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a5117b3291.png'),
    ('幻想曲拔萃', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a5119ae45f.png'),
    ('东方永夜抄', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a4a9faa983.png'),
    ('东方花映塚', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a4a8c52b6f.png'),
    ('东方文花帖', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a4a92235b7.png'),
    ('东方风神录', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a4a8c88527.png'),
    ('全人类的天乐录', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a4a8c3c5fc.png'),
    ('东方地灵殿', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a511b6b6f5.png'),
    ('东方星莲船', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a511d28777.png'),
    ('核热造神非想天则', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a511ee4d2e.png'),
    ('东方文花帖DS', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a4a92b95c9.png'),
    ('妖精大战争', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a4a9a5830b.png'),
    ('东方神灵庙', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a4a9ccbefc.png'),
    ('暗黑能乐集心绮楼', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a5120a96ff.png'),
    ('东方辉针城', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a4a9c680ce.png'),
    ('弹幕天邪鬼', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a51231f7e0.png'),
    ('深秘乐曲集', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a5124d3631.png'),
    ('深秘乐曲集·补', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a4aa5dd9d4.jpg'),
    ('东方绀珠传', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a4aa0eb535.png'),
    ('完全凭依唱片名录', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a5126d063b.png'),
    ('东方天空璋', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a4a9e28786.png'),
    ('秘封噩梦日记', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a4a95f12be.png'),
    ('东方鬼形兽', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a5128c773d.png'),
    ('贪欲之兽的音乐', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a512ada53e.png'),
    ('东方虹龙洞', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a512cd5ee9.png'),
    ('弹幕狂们的黑市', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a512e9899a.png'),
    ('东方兽王园', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a51309c44c.png'),
    ('蓬莱人形', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a4a8e7e2d5.png'),
    ('莲台野夜行', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a4a9c1872c.png'),
    ('梦违科学世纪', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a4a9eb3e2b.png'),
    ('卯酉东海道', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a5132e737f.png'),
    ('幺乐团的历史', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a5134eb3c9.png'),
    ('大空魔术', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a5136bd08e.png'),
    ('未知之花 魅知之旅', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a4aa129c9c.png'),
    ('鸟船遗迹', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a5138c2ddf.png'),
    ('伊奘诺物质', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a4a970c2f1.png'),
    ('燕石博物志', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a513ac3c1e.png'),
    ('旧约酒馆', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a4a9687d07.png'),
    ('虹色的北斗七星', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a513cca841.png'),
    ('七夕坂梦幻能', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a513ea184c.png'),
    ('东方求闻史纪', 'book',
     'https://image.touhou.ai/i/2026/11/28/6b0a4aa4e404a.jpg'),
    ('东方三月精', 'book',
     'https://image.touhou.ai/i/2026/11/28/6b0a51402ab3f.jpg'),
    ('东方紫香花', 'book',
     'https://image.touhou.ai/i/2026/11/28/6b0a4aa2bf9a9.jpg'),
    ('东方儚月抄', 'book',
     'https://image.touhou.ai/i/2026/11/28/6b0a4aa5826fa.jpg'),
    ('东方铃奈庵', 'book',
     'https://image.touhou.ai/i/2026/11/28/6b0a514258d4a.jpg'),
    ('东方文花帖（书籍）', 'book',
     'https://image.touhou.ai/i/2026/11/28/6b0a4aa0b64c0.jpg'),
    ('The Grimoire of Marisa', 'book',
     'https://image.touhou.ai/i/2026/11/28/6b0a5143c20d1.jpg'),
    ('东方外来韦编', 'book',
     'https://image.touhou.ai/i/2026/11/28/6b0a514541a93.jpg'),
    ('秋霜玉', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a5146af284.jpg'),
    ('稀翁玉', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a4aa1d8039.jpg'),
    ('Torte Le Magic', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a4aa48bd1f.jpg'),
    ('黄昏酒场', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a514860728.png'),
    ('神魔讨绮传', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a4aa3288f5.jpg'),
    ('东方幻想麻将', 'new',
     'https://image.touhou.ai/i/2026/11/28/6b0a5149d0d43.jpg'),
    ('Cradle - 东方幻乐祀典', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a4aa8a3ca2.jpg'),
    ('8BIT MUSIC POWER FINAL', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a514b3f6a9.jpg'),
    ('东方音焰火', 'CD',
     'https://image.touhou.ai/i/2026/11/28/6b0a4aa65ea92.jpg'),
)

_WORK = sa.table(
    "work",
    sa.column("id", sa.Integer()),
    sa.column("name", sa.String()),
    sa.column("type", sa.String()),
    sa.column("image_url", sa.Text()),
)


def upgrade() -> None:
    bind = op.get_bind()
    updated = 0
    for name, kind, url in _COVERS:
        row = bind.execute(
            sa.select(_WORK.c.id, _WORK.c.type, _WORK.c.image_url)
            .where(_WORK.c.name == name)
        ).one_or_none()
        if row is None or row.type != kind:
            logger.warning("Work cover skipped: %s (missing or type mismatch)", name)
            continue
        if row.image_url is not None:
            logger.info("Work cover retained: id=%s name=%s", row.id, name)
            continue
        result = bind.execute(
            _WORK.update().where(
                _WORK.c.id == row.id,
                _WORK.c.name == name,
                _WORK.c.type == kind,
                _WORK.c.image_url.is_(None),
            ).values(image_url=url)
        )
        if result.rowcount != 1:
            raise RuntimeError(f"Work cover changed during import: {name}")
        updated += 1
        logger.info("Work cover updated: id=%s name=%s", row.id, name)
    logger.info("Work cover backfill: %s/%s updated", updated, len(_COVERS))


def downgrade() -> None:
    bind = op.get_bind()
    for name, kind, url in _COVERS:
        bind.execute(
            _WORK.update().where(
                _WORK.c.name == name,
                _WORK.c.type == kind,
                _WORK.c.image_url == url,
            ).values(image_url=None)
        )
