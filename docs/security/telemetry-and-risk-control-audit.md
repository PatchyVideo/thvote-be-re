# 信息收集与风控全链路审计及整改

> 核对日期：2026-12-13。源码基准：后端 `origin/main@20e48db`、前端 `origin/dev@3a7958d`。本页是六项整改的事实及状态来源；阶段 1–3 后端及同仓管理台已在本分支实现，仅在隔离库验证。投票端问卷遥测已在独立分支 `feat/questionnaire-telemetry` 接入并完成本地请求回放，尚未发布。

## 1. 已有能力与边界

| 环节 | 当前实现及事实依据 |
|---|---|
| 前端采集 | 投票端 `packages/vote/src/common/lib/{deviceId,clientEnv,fillTimer}.ts`：浏览器随机设备标识、时区、屏幕尺寸/像素比、语言、页面停留耗时；角色、音乐、CP、提名与 V2 问卷提交复用这三个模块。它们是客户端提供的辅助证据，不是可信硬件身份。 |
| 认证 | `home/components/LoginBox.vue`、`home/UserSettings.vue`、`home/lib/user.ts`：联系方式、验证码、阿里云人机验证结果、登录资料与本地会话令牌。后端 `src/apps/user/service.py`、`identity_service.py` 管理身份、注册来源、登录及账号活动。 |
| 请求上下文 | `src/apps/user/deps.py:get_client_ip` 负责可信代理 IP；`common/middleware/client_ip.py` 提供请求上下文；`apps/submit/metadata.py:build_client_env` 统一 UA 及客户端环境解析。 |
| PostgreSQL | `user`、`user_identity`：账号及加密身份；`raw_character/music/cp/dojin/paper/work`：原票、提交时间、attempt、IP、设备、耗时、环境与作废标记；`paper_answer`：结构化问卷批次；`dojin_nomination`：提名槽位和审核；`security_event`：逐次操作结果；`activity_log`：账号活动；`voter_review`：人工复核。身份加密及盲索引见 `common/crypto.py`，活动日志加密见 `apps/user/dao.py:ActivityLogDAO`。 |
| Redis / 日志 | `common/verification/{email_code,send_budget,sms_code}.py`、`common/middleware/rate_limit.py`、`apps/user/sso_session.py`、`apps/submit/locking.py` 分别维护临时认证、预算、限流及提交协调状态；`apps/admin/monitor/service.py` 缓存监控聚合；`common/middleware/logging.py` 构造请求日志字段，但默认 `main.py` 日志格式未完整输出这些结构化字段。 |
| 分析及处置 | `apps/admin/monitor/{router,dao,service,scoring}.py` 提供概览、IP/设备分组、原票明细、可疑账号、复核。管理台位于 `admin-ui/src/views/monitor/`，新版答卷另有 `QuestionnaireSubmissionsView.vue`。评分使用四类原票的耗时、环境、注册至首投间隔、IP/设备聚集，以及 V2 问卷遥测与短窗拒绝次数。内容重复特征尚未接通数据。评分用于人工复核，不等同于作弊判定。 |

未查询真实数据库、Redis、云配置和日志；历史字段是否已回填以及生产配置以实际受控核验为准。不记录认证秘密、评分阈值或可用于规避防护的操作步骤。

## 2. 六项整改状态

| 编号 | 事实与整改方向 | 当前状态 |
|---|---|---|
| #1 | **异常聚合覆盖**：现有监控侧候选/内容、细粒度时间及网络聚合功能需扩展；`MonitorDAO.submissions_by_day` 目前按日统计，`scoring.AccountFeatures.has_duplicate_payload` 尚无数据计算（`monitor/dao.py` 装配特征时使用固定占位值）。后续补候选维度、小时/短窗、网段变化分析及内容相似性；必须评估自然聚集和误判。 | 待排期 |
| #2 | **复核工作流**：overview、IP/设备分组、suspects 的基础数据来自 `MonitorDAO.category_totals`、`_groups`、`_account_feature_rows` 等当届活动聚合；未按 `invalidated`、`user.removed`、`voter_review` 的状态统一划分有效业务或待复核集合。应分别提供原始证据、有效业务及未处理工作队列，不从原始历史视图删除已处置证据。 | 待排期；#5 状态模型已实现 |
| #3 | **业务原票与安全取证分离、V2 问卷接入**：`SubmitDAO._append_raw`（由 `_upsert` 调用）及 `QuestionnaireDAO.replace_answers` 将业务内容相同的提交幂等化；原票的耗时沿用首次值。每次应用操作的结果、当次设备、耗时及环境独立写入 `security_event`。V2 答卷按答题行存储，监控从事件读取提交遥测，按业务批次展示答卷。 | 后端阶段 1 与独立前端分支均已实现 |
| #4 | **跨阶段统一关联**：注册 IP、账号级及本届操作按已核验账号关联；管理台展示时间线、问卷及网段聚类。验证码临时状态与发码预算共用邮箱盲索引。 | 阶段 2 已实现；历史回填需单独授权 |
| #5 | **按届处置及管理员审计**：复核、静默排除按届保存，原票、整批答卷、全局封禁及提名审核统一追加审计。管理台显示结果快照与处置版本差异。 | 阶段 3 已实现，待授权迁移与发布 |
| #6 | **隐私与取证边界**：账号身份已加密，其他业务/取证资料使用不同存储与导出策略。需统一字段分级、精确值访问授权、脱敏导出、留存及清理；不盲目增加侵入性浏览器指纹。 | 待排期；#3/#4/#5 新数据从设计开始遵循此约束 |

## 3. #3：独立安全事件与问卷遥测

### 3.1 一次操作一行

`0031_security_event` 在 `0030_raw_submit_vote_year` 上只新增表和六个索引。操作有独立 UUID；一个 HTTP 请求中的多个 GraphQL mutation 可共享 request_id。只追加最终结果，不将请求次数用于计票。原票、问卷的幂等、首次耗时、最新有效批次及趋势仍以原有业务表为准。保留 `activity_log` 的既有账号活动记录和独立事务。

| 字段 | 类型 | 语义 |
|---|---|---|
| `id`, `occurred_at` | VARCHAR(36) PK, TIMESTAMPTZ NOT NULL | 服务端 UUID，数据库时间 |
| `request_id`, `source`, `event_type` | VARCHAR(128) NULL, VARCHAR(16), VARCHAR(48) | 请求关联标识，来源 graphql / rest / system，受控操作类型 |
| `outcome`, `reason_code` | VARCHAR(32) NOT NULL, VARCHAR(64) NULL | 结果和受控原因，不存异常文本、上游原文 |
| `user_id`, `vote_year` | VARCHAR(64), INTEGER NULL | 已核验账号和服务端届次，未知留空 |
| `provider`, `contact_idx` | VARCHAR(16), BYTEA NULL | email / phone，按现有身份规范归一化后的同域盲索引，禁止存联系方式明文 |
| `ip_enc`, `ip_idx`, `ip_prefix` | BYTEA, BYTEA, VARCHAR(64) NULL | 完整 IP 密文、精确盲索引、网段，见 §4 |
| `device_id`, `client_env`, `fill_duration_ms` | VARCHAR(128), JSON, INTEGER NULL | 明文设备标识、白名单环境、当次耗时；超长设备标识留空，不截断后合并 |
| `business_category`, `business_row_id`, `business_attempt` | VARCHAR(24), INTEGER, INTEGER NULL | character / music / cp / dojin / questionnaire。原票关联行和批次，问卷按账号、届次、批次关联。拒绝和失败不填行号和批次 |

普通 B-tree 索引：`(user_id, occurred_at)`、`(vote_year, event_type, occurred_at)`、`(ip_idx, occurred_at)`、`(device_id, occurred_at)`、`(ip_prefix, occurred_at)`、`(vote_year, user_id, business_category, business_attempt)`。不回填历史请求，不改变 `raw_*`、`paper_answer` 表结构。禁止记录密码、验证码、原始 JWT、人机凭据、整票、问卷答案及原始请求体。

### 3.2 记录位置与事务

- `src/common/security_event.py` 的 `Operation` 仅接收指定上下文字段。投票与问卷在鉴权前建立内存上下文，服务和 DAO 共用同一次操作。提交时一次性写入 `accepted` 或 `idempotent_noop`，与业务共用事务。事件插入失败会回滚本次业务写入。
- `vote_character`、`vote_music`、`vote_cp`、`vote_dojin` 对应四类提交。`SubmitDAO._append_raw` 返回是否追加、原票 ID 和真实 attempt。相同内容重试关联原行，保留新请求的遥测。二创全部条目被拒时返回原有逐项结果，不写原票；部分成功按实际归档结果记录一次。
- `questionnaire_submit` 对应 V2 合法快照。`QuestionnaireDAO.replace_answers` 返回是否追加及 attempt，多道题只记一条事件。合法的未完成快照可以保存，投票资格仍由完成度门禁判断。
- 认证按实际操作归类。发码前人机拦截记 `auth_captcha`，通过后发码及联系方式冷却、超额记 `auth_send_code`。冷却与当日超额分别记 `SEND_COOLDOWN`、`SEND_DAILY_LIMIT`，客户端仍收到 `REQUEST_TOO_FREQUENT`。外部发送没有业务数据库事务，使用独立短事务。登录、首次注册和联系方式验证分别记 `auth_login`、`auth_register`、`auth_contact`，成功随账号写入提交。人机通过后不额外写一条成功事件。
- 鉴权、校验、门禁、窗口、锁、验证码等正常拒绝记 `rejected`，系统或外部服务异常记 `failed`。回滚后用独立短事务写入，失败则输出带操作标识和受控分类的结构化 ERROR，继续原业务异常。GraphQL 错误日志不输出查询片段或异常原文，避免泄露内联凭据。只读查询无需写入事件。数据库不可用时日志不能代替完整流水。
- 高频 IP 拦截记 `rate_limit`，Redis `SET NX EX 60` 按规范 IP 和 HTTP 路径仅保留窗口首条。业务提交的账号限频、认证、人机、验证码和联系方式预算校验不抽样。只对应用可辨识的操作归类，无法解析的请求不猜测操作类型。

### 3.3 V2 问卷接口

`submitPaperV2(voteToken: String!, answers: JSON!, deviceId: String = null, clientEnv: String = null, fillDurationMs: Int = null): Boolean!`。旧客户端可省略全部新增参数。复用 `submit/metadata.py`，从客户端 JSON 字符串只取 tz、screen、lang，ua 来自服务端读取的 User-Agent，IP 由可信代理规则解析。每次记录本次值，不补造历史行为。

前端问卷复用投票页的设备、环境和计时函数。进入填写页时启动 `paper` 计时，页内切题、切换问卷或继续编辑不重置。耗时表示本次会话停留时间，不能推断真实活跃时间。监控按事件构建时间线，按业务批次展示完成记录，避免把多道题或重试计作多份有效问卷。

## 4. #4：注册、登录及投票跨阶段关联

### 4.1 IP 和身份数据规范

复用 `crypto.encrypt/decrypt`、`aad_for`、`blind_index`。由既有可信 IP 入口统一解析并规范地址，再用同一独立用途域生成 `blind_index("ip", canonical_ip)`；AAD 按数据表、字段及稳定记录标识绑定，避免同一密文被错误用于另一条记录。IPv4 映射 IPv6 的规范化应在所有新旧数据计算中使用同一规则；未知地址不造分组。

`common/crypto.py` 的 `normalize_ip` 将 IPv4-mapped IPv6 还原为 IPv4，`ip_prefix` 按 IPv4 /24、IPv6 /64 归组；无效地址返回 NULL。`ip_blind_index` 统一精确关联域。旧 `user.register_ip_prefix` 可能将 IPv6 错分为 /24，可用下述离线脚本从可信原始记录重算，不能直接转写旧网段。监控直接使用库内网段。若存在错误的历史前缀，须先核实并回填再用于跨网段判断。

`ip_enc` 仅供授权取证解密，`ip_idx` 用于精确关联，`ip_prefix` 用于聚合，均不对外公开。前端随机 UUID 以规范化明文 `device_id` 存储，直接与 `raw_*.additional_fingreprint`、`user.register_device_id` 对齐，不能作为身份凭证。

### 4.2 注册关联与离线回填

`0032_cross_stage_identity` 接 `0031_security_event`，仅增加 `user.register_ip_idx BYTEA NULL` 和普通索引 `ix_user_register_ip_idx`。先升级 schema，再切换应用。新注册对规范 IP 加密并计算索引和网段，历史导入工具也生成相同索引及网段。旧记录不影响登录或提交。

- `python scripts/backfill_cross_stage_identity.py` 默认只读，与 `--dry-run` 相同，输出扫描、缺失或无效、需变更的账号数。脚本使用应用数据库配置和现有 PII 密钥，按批处理，不输出地址和索引。
- 单独授权并备份后才可传 `--apply`。优先用账号 AAD 解密 `register_ip_enc`，缺少密文才读取旧 `register_ip_address`。无有效地址跳过，绝不从网段、选票、活动日志或其他账号猜测。只更新不同的索引和网段，整次事务提交，解密错误时中止；重复执行不再改写已一致的数据。
- 回退应用可保留新增列。降级至 0031 会删除索引及列，不会撤销已修正的网段；若需还原原始网段，使用回填前备份。本阶段不删除原字段，不创建历史操作事件。

### 4.3 邮箱验证码盲索引

验证码、冷却、错误次数和签发标识只使用 `blind_index("email", canonical_email).hex()` 后缀，与发码预算、身份查找共用归一化规则。Lua 在同一操作中检查冷却、预留预算、签发新码并重置错误次数。消费成功或达到试错上限时删除该次验证码状态；SMTP 失败只回滚对应签发标识的状态。冷却独立生效。

切换后，明文键下尚未消费的验证码失效，用户需重新发码；旧键自行到期，无需清库。

### 4.4 管理端复核口径

- 账号详情只按 `user_id` 查询本届和 `vote_year IS NULL` 的账号级事件，不以联系方式、IP 或设备猜测操作者。按时间、事件 ID 倒序，默认每页 30 条，上限 100。两项精确匹配分别表示注册 IP 是否与本届任一成功投票/提名、问卷操作（含幂等重试）相同；没有可比较的索引返回 null。时间线逐条显示同 IP、同网段、跨网段或未知。仅返回网段和比较结果，不向新增字段输出完整 IP、密文、盲索引或原始 UA。原票及旧 IP、设备组字段保持兼容。
- V2 参与人数按本届有保存记录的账号去重，含未完成和作废批次，不代表统计资格。历史批次按账号、届次和 attempt 分组（旧 NULL 合为一批），展示总数和最近 20 批。问卷事件按四种结果逐次统计；旧业务快照没有遥测时不补造。四类原票的去重数和按日趋势保持原口径。
- 问卷耗时只取新增批次的最低耗时，幂等重试不拉低它。成功及幂等事件用于判断是否始终缺少 UA、是否出现脚本 UA。仅有问卷的账号可独立评分，不触发原票缺环境项。近期本届拒绝密集仅作为人工复核信号；系统失败单列计数，不按作弊加分。评分常量集中于 `scoring.py`。
- `ip_prefix` 聚类以本届有明确账号和网段的安全事件为准，含问卷、重试、拒绝和失败；同一账号在同一网段只计一次。共享网络、移动网络切换均可能造成自然聚集或跳变。现有 `ip` 和 `device` 仍按原票聚类，监控只读聚类本身不改变统计或账号资格。

## 5. #5：按届处置、管理员审计和结果同步

### 5.1 处置范围与事务

`require_admin` 沿用共享凭据、IP 白名单和失败限频。鉴权通过后返回服务端 `AdminPrincipal(actor_kind='shared', actor_id='legacy-admin')`，不读取客户端自称的操作者。共享凭据只能归责到共享主体，今后接入个人身份时不改写旧流水。

| 处置 | 业务效果 | 对结果版本的影响 |
|---|---|---|
| 原票作废、恢复 | 保留原票。角色、音乐、CP 按最新行判断，不回退旧票。最新二创原票作废时隐藏该届公开提名并排除其参与计数，保留槽位和审核状态。 | 标记变化递增对应届次 |
| V2 整批作废、恢复 | 按账号、届次、attempt 操作整批，旧 NULL 批次用 0 定位。作废最新批不回退旧批。 | 标记变化递增对应届次 |
| 本届静默排除、恢复 | `voter_exclusion` 仅改变本届统计资格。登录、提交、问卷完成门禁和本人回读保留原语义，排除期间的提交仍追加，恢复后按最新有效快照计入。 | 资格变化递增对应届次 |
| 全局封禁、解封 | `user.removed` 继续控制账号访问及全局统计资格。按届恢复不解除全局封禁，解封不清空各届排除。 | 当前届及该账号有原票、答卷或提名且未封榜的其他届次，按届去重递增 |
| 二创审核 | 变更当届当前槽位的内容审核状态，刷新实时公开提名缓存。此列表不参与主榜快照。 | 只写审计 |
| 人工复核 | `voter_review` 按届更新状态和备注，不改变票权。 | 只写审计 |

管理员成功处置由 `src/apps/admin/disposition.py` 在同一事务提交业务状态、追加流水与受影响届次的原子版本递增。重复请求保留流水，状态未变化不空增版本。审计写入失败整笔回滚。流水仅保存目标标识和必要状态，不复制票面、答卷内容、凭据或联系方式。理由和备注也不应填写敏感信息。

### 5.2 迁移与回退

`0033_election_disposition_audit` 接 `0032_cross_stage_identity`，原地将 `voter_review` 的主键改为 `(vote_year, user_id)`，保留原有 VARCHAR(255) 用户列。按已确认规则，旧备注统一归入第 12 届、历史 actor 留空，移除临时届次默认值。按届状态索引用于复核筛选。另增三张表：

- `voter_exclusion` 使用 `(vote_year, user_id)` 复合主键和仅覆盖 excluded=true 的部分索引，保存当前状态、理由码、备注、更新时间和操作者。
- `admin_audit_log` 以服务端 UUID 字符串为主键，按届次、目标、操作者分别建立时间索引。PostgreSQL 触发器拒绝 UPDATE、DELETE、TRUNCATE。管理台按账号关联全部届次及全局处置，独立流水页支持分页筛选。
- `result_disposition_revision` 每届一行，缺行视为 0。处置递增和封榜互斥，防止版本检查后写入过期归档。

**升级须协调应用切换**，旧复核写入没有届次，不能在新主键上继续运行。回退前先备份新增表及复核记录。降级恢复单账号主键，移除新增表、触发器和复核届次、操作者字段；同一账号存在多届备注时拒绝降级，须先授权处理冲突。回退应用不能继续执行按届排除，须一并核对已发布结果和缓存。正式归档不随迁移或处置自动更改。

### 5.3 计票与快照版本

`result/eligibility.py` 统一合并全局失效与指定届次排除。主榜、净增量趋势、问卷结果与完成率、高级搜索、公开参与统计和公开提名均消费该口径。管理端原票、问卷存档、监控聚类、证据导出和提交量保留原始证据，不能把这些数量当作有效票数。

`compute_all` 在 PostgreSQL 的 REPEATABLE READ 只读事务中先读本届 revision，再载入计票数据。Redis 同一事务写入各结果、timeline、`snapshot_version` 和 `computed_disposition_revision`。计算中途新增处置时仍发布读取时的旧版本，管理台立即显示待重算。该状态仅反映处置同步程度，不代表所有新提交均已计入。

- `synced`：发布版本等于当前版本。两者均为 0 也是已同步。
- `stale`：两者不同。需人工重算，过期结果不能封榜或覆盖归档。
- `unknown`：快照版本信息缺失或 Redis 不可用。缺少快照版本或处置版本时封榜返回 503 `RESULT_NOT_COMPUTED`，须先重算。

高级搜索的缓存按主榜快照版本隔离。重算前已缓存的子集沿用旧快照；未缓存查询若发现已发布的 timeline 缺少处置版本或版本不同，返回现有 `ADVANCED_SEARCH_BUSY` 提示稍后重试，避免把新的统计资格写入旧主榜的缓存。重算后新版本自动切换缓存空间。

## 6. 实施拆解与验收

阶段 1–3 迁移链已在隔离 PostgreSQL 16 验证。

| 阶段 | 迁移/PR | 验收条件 |
|---|---|---|
| 1 | 后端 PR，`0031_security_event` 接 `0030_raw_submit_vote_year`：附加事件表、规范化与公共记录、结构化内部提交结果、可选问卷 GraphQL 参数 | 每次有效动作、重复动作、正常拒绝、业务异常均有独立证据；业务提交/计票原语义保持；在隔离库验证回滚与独立失败记录。 |
| 1 配套 | 前端独立 PR：问卷可选遥测，重新 codegen | 先发布后端并核对 Docker 与 Vercel 实际上游都已支持新增参数，再合入前端 dev。问卷提交、恢复、完成规则不变。 |
| 2 | 后端与管理台已实现，`0032_cross_stage_identity`：注册关联字段及离线回填工具；统一验证码临时状态索引；MonitorDAO、问卷风险分析和管理台时间线 | IPv4/IPv6 各自正确归组、跨阶段同一关联值一致，旧数据不伪造；旧客户端仍可提交；管理端默认脱敏。 |
| 3 | 后端与管理台已实现，`0033_election_disposition_audit`：按届排除、复核、安全身份、审计及版本；同仓管理台联动 | 单票/批次、全局、按届、二创彼此独立；操作审计及状态同事务；重算前后陈旧提示正确，旧正式榜不自动修改；核对高级搜索和普通榜统计一致。 |

回滚原则：接口增量兼容、先加后切换消费者；新事件/审计数据不因服务回退而删除。真实历史回填、删列、运行环境迁移及发布均须独立批准，先核对实际备份和 Alembic revision。默认不运行生产验证。

## 7. 待确认

运营与安全团队需确认精确 IP 的留存期限、解密权限及历史回填范围。旧复核记录按第 12 届迁入。回退阶段 1 服务可保留新增表；Alembic downgrade 会删除事件表及索引，仅可在确认数据可丢弃或已备份后使用。
