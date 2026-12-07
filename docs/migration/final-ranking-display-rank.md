# 最终榜单归档与跨届对比

## 表与快照

`0025` 将部门内唯一的顺位 `rank` 和可并列的 `display_rank` 分开。
`0029_final_ranking_history` 合流 `0025` 与 `0028_character_color`，仅新增
`vote_percentage`、`first_vote_percentage` 两个可空双精度列，不设默认值、不回填。
部门、届次、唯一顺位的原约束保留。旧归档展示名次为空时用唯一顺位；旧数据缺比例时仍是未知，不能写成零。

完整角色／音乐榜归档从同一批 Redis 快照读取排名、部门有效票人数与计票时冻结的零票候选。
零票尾行按系统顺序分配唯一顺位、共享一个展示名次；不改变公开主榜或筛选榜的行集合。
每个对象的票数占比为对象票数 / 部门有效票人数，本命率为本命票数 / 对象票数；零分母记 0.0。
归档保留未提前舍入的值。组合保持原有排名口径，没有跨届本体或历史展示字段。
旧 Redis 主榜仍可查询；执行新版归档前须先重新计票生成完整快照。

## 封榜与更正

`POST /api/v1/admin/finalize-ranking?vote_year=N` 首次封存整届结果。只要该届已有任一部门归档，
默认返回 HTTP 409（`detail=RANKING_ALREADY_FINALIZED`），不覆盖，也不会触发重新计票。
更正时先核对快照，再显式传 `overwrite=true`。管理台在收到 409 后提供独立的更正确认；
公开结果页无需改变。PostgreSQL 按届加事务级咨询锁，空榜首次写入也串行。
历史清洗文件仍使用专用导入 CLI；本接口不用于替换导入的往届结果。

角色、音乐每部门须有至少一个归档对象（含冻结的零票尾行）；CP 可为空。残缺快照不能封榜，
即使显式更正也不替换已有归档。计票只使用当前配置届次的时间窗，不重算其他届。

## 读取契约

显式传入 `voteYear` 只查该届，缺快照返回 `RESULT_NOT_COMPUTED`；省略时使用配置届次。

主榜和高级搜索各用一次查询取得前两届角色、音乐最终榜，按部门、本体 ID、实际届次关联；
没有本体 ID 的旧记录不按名称推测。DSL 只过滤查询届，历史列保持该历史届的正式整榜数据。
Redis `rank[0]` 仍表示本届；有历史的行增加 `last1` / `last2`，不因缺上一届而挪动上上届。
GraphQL 角色／音乐 `RankingEntry` 增加 `displayRankLast1/2: Int!`；既有 `rankLast1/2` 为唯一顺位。
历史行缺失时对应名次、票数和比例均为 -1；实际参选零票为 0 并保留真实名次。
只有某个比例未知时，仅该比例为 -1.0。比例单位为 0–1，前端乘 100 显示。

## 指定环境导入（实际执行须另行授权）

1. 备份原有目标部门归档；核对目标数据库和当前 Alembic revision，在部署流程运行
   `python -m alembic upgrade head`，确认新 head 后部署匹配的后端。
2. 提供已核验的第 10／11 届角色与音乐完整清洗 JSON，保留原始导出、当届部门分母及校验报告。
   在仓库根运行以下命令（两个目录参数按实际路径替换）：

   ```bash
   files=( /path/to/history-v10/cleaned_v10_{character,music}.json /path/to/history-v11/cleaned_v11_{character,music}.json )
   python -m scripts.import_historical_rankings --dry-run "${files[@]}"
   python -m scripts.import_historical_rankings --apply "${files[@]}"
   ```

   默认只检查，不写入。输入必须是整榜（非截取的榜单或筛选结果），源行数须与原始校验报告核对：
   本批为 239、595、244、612 行，共 1,690 行。同目录有原始 validation_report.json 时，脚本也核对源届次、原始行数及部门分母。导入前核对所有本体存在、顺位、并列、票数、两项比例。
   同一事务替换所有指定届次／部门，失败全部回滚；相同内容重跑不改变记录 ID。脚本不写用户、候选、原票或 Redis。
3. 在获准重新计票的时点，通过管理端调用 `POST /api/v1/admin/compute-results?vote_year=12`，
   刷新主榜及 `snapshot_version`（高级搜索切到新版本）。用同一对象检查普通榜及 DSL 的历史列。
   不要对第 10／11 届重新计票或调用 finalize-ranking 覆盖导入的真实历史。
   最后发布请求新 GraphQL 字段的结果前端。
4. 回滚：前端先回退，再回退后端；可空列可暂留。要撤销数据导入，应按备份恢复指定部门并刷新目标届快照。
   必须删除新列时先备份两项比例，再从 **0029 本身**运行
   `python -m alembic downgrade 0028_character_color`；此步撤销合流，保留两个父 head 和
   已有 `display_rank`。不要用歧义的 `downgrade -1`，也不要继续回退两条父链。
