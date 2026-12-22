# thvote-be-re CHANGELOG

> 仓库级变更记录，按 CLAUDE.md §4 维护。日期格式 `YYYY-MM-DD`。
>
> 创建日期：2026-04-27
> **2026-08-31 整理**：合并 9 组重复条目、按日期倒序重排；**2026-07-01 之前**的条目已迁至 [2026H1](CHANGELOG-archive-2026H1.md)，**2026 年第三季度**已于 2026-11-08 分离至 [2026Q3](CHANGELOG-archive-2026Q3.md)。

## [2026-12-22] 旧作角色首登日期

- **Fixed**：[测试环境角色目录](catalog/README.md#角色出场顺序)将爱丽丝·玛格特洛依德的首登日期改为《东方怪绮谈》的 1998-12-30，风见幽香改为《东方幻想乡》的 1998-08-14。两人按既有序号分别排第 3、第 4。
- **兼容性 / 迁移 / 配置**：仅调整两条资料的 `first_appearance`。作品归属、候选 ID、本体 ID 和同票排序不变，无需结构迁移或配置变更。

## [2026-12-22] 高级搜索问卷筛选测试

- **Fixed**：集成测试在补录答卷后重新生成主榜快照，避免跨秒时 CP 筛选漏掉测试答卷。问卷用例同时核对全量与筛选结果，确认题目只在筛选后消失。
- **兼容性 / 迁移 / 配置**：仅修改测试，计票逻辑和接口不变，无需迁移或配置变更。

## [2026-12-22] 角色作品内出场顺序

- **Added**：角色本体新增可空 `appearance_order`，管理台可查看、修改或清空。角色候选列表、详情与管理台本体列表提供 `appearanceOrder`，角色目录支持 JSON 导出和 JSON/CSV 导入。
- **Changed**：候选管理将原「排序」标为「同票排序」，与角色出场序号区分。角色列表和详情缓存分别升至 v4、v3。旧目录缺列或空值保留原值，音乐与年度候选计票顺序不变。
- **Changed**：[测试环境角色目录](catalog/README.md#角色出场顺序)按每部作品从 1 连续编号，涵盖 39 部作品的 238 名角色，“其他”组 12 项留空。保留四名角色的作品及分组日期修正、野槌的搜索别名、现有代表色及夹克子日期。接口仍接受序号 0。
- **兼容性 / 迁移 / 配置**：先应用 [0034_character_appearance_order](api/voteable-api-contract.md#角色出场顺序与迁移)，结构迁移不自动回填，无配置变更。旧客户端可忽略新字段。

## [2026-12-13] 安全审计阶段 3（#5）

- **Added**：[按届静默排除、管理员处置审计和结果快照状态](security/telemetry-and-risk-control-audit.md#5-5按届处置管理员审计和结果同步)。同仓管理台增加本届资格操作、按届复核、账号及全局审计查询、快照同步提示。
- **Changed**：原票、整批答卷、按届排除、封禁、提名审核及复核与审计同事务提交。影响统计的状态变化递增处置版本。提名审核只刷新实时提名列表，复核不改票权。
- **Fixed**：计票和高级搜索使用一致资格口径及 PostgreSQL 只读快照；缺少快照或处置版本时封榜返回 503，处置版本过期返回 409。公开参与统计按最新有效原票去重，作废最新二创原票时隐藏当前公开提名。
- **兼容性 / 迁移 / 配置**：`0033_election_disposition_audit` 接 `0032_cross_stage_identity`。复核原表改为按届复合主键，旧行归第 12 届，须协调新旧应用切换。新增接口和字段，复核未指定届次时默认当前届，无新增配置。回退前备份处置及流水，多届复核冲突时拒绝降级。

## [2026-12-12] 安全审计阶段 2（#4）

- **Added**：注册 IP 盲索引、[离线回填方案](security/telemetry-and-risk-control-audit.md#42-注册关联与离线回填)。管理台与监控接口增加注册关联、按届及账号级操作时间线、V2 问卷批次和事件概览、网段聚类、问卷与近期拒绝复核信号。
- **Changed**：邮箱验证码、错误次数、冷却及签发标识仅使用归一化邮箱盲索引。切换前未消费的明文键验证码需重新申请，旧键自然到期。
- **Fixed**：请求上下文缺少 request_id 时审计正常记录，GraphQL 脱敏日志同步兼容。
- **兼容性 / 迁移 / 配置**：先升级 `0032_cross_stage_identity`，新增可空列及索引。历史回填独立授权，默认 dry-run。API 增量兼容，无新增配置，原票和计票口径保持不变。

## [2026-12-12] 后端安全审计阶段 1（#3）

- **Added**：新增 [security_event](security/telemetry-and-risk-control-audit.md)，四类投票/提名、V2 问卷、认证和发码记录逐次结果。成功及幂等提交与业务同事务，拒绝和失败独立记录，高频 IP 限流按 IP 和路径每分钟只记首条。
- **Changed**：`submitPaperV2` 增加可选 `deviceId`、`clientEnv`、`fillDurationMs`，原参数和 Boolean 返回不变。二创整单被拒不再写原票。保留 `activity_log` 及现有计票、问卷批次与趋势口径。
- **Fixed**：IPv4-mapped IPv6 统一为 IPv4，IPv4、IPv6 分别使用 /24、/64，非法地址不生成索引或网段。GraphQL 错误日志不再打印查询片段或上游异常原文，防止内联凭据泄露。同进程运行 Alembic 时保留已有应用 logger，避免关闭审计失败告警。
- **兼容性 / 迁移 / 配置**：先执行增量迁移 `0031_security_event`（接 `0030_raw_submit_vote_year`），只增加表及索引，无回填或新配置。旧客户端兼容；回退应用保留事件表。[切流手册](operations/v12-deployment/cutover-runbook.md)已更正 Vote CI 的生产发布范围，前端合入 dev 前核对实际代理上游。

## [2026-12-07] 认证入口与发码安全加固

- **Fixed**：生产环境强制开启 Captcha 且失败拒绝，开发/测试须明确声明运行环境才能使用例外；配置重载同样执行安全检查。可信代理传递的客户端 IP 统一校验和规范化，非法转发值回退连接对端。
- **Fixed**：邮箱验证码签发、验证、错误次数、消费及发送失败清理改为 Redis 原子操作；发码、验证码登录及联系方式更新复用现有身份归一化口径。
- **Changed**：手机与邮箱统一 120 秒重发间隔（PNVS 间隔配置默认同步为 120 秒）、北京时间每天每联系方式默认最多 10 次（可配置）；增加独立短信/邮件的发送量告警阈值，达到阈值只记录告警，不阻断发送。
- **Fixed**：大陆手机号兼容可选 `+86` 前缀及其后空白并统一保存为 11 位，历史前缀身份及注销冷却继续兼容，冲突身份需要人工核对。邮箱保持现有归一化和参投资格。
- **Fixed**：测试/生产部署 workflow 写入对应环境标记，Compose 透传 `APP_ENVIRONMENT`，两个示例文件同步说明。
- **兼容性影响 / 数据迁移 / 配置变更**：无数据库迁移。新增 `APP_ENVIRONMENT`（默认 `production`）、`SEND_CODE_DAILY_CONTACT_LIMIT`（默认 10）、`SMS_DAILY_SEND_WARNING_THRESHOLD`、`EMAIL_DAILY_SEND_WARNING_THRESHOLD`（默认 50000，0 关闭对应告警）。非生产 Captcha 例外须声明 `development` 或 `test`；运维需结合实际计费预算配置告警阈值并接入日志告警。

## [2026-12-07] 投票并发、幂等与风险监控加固

- **Fixed**：角色、音乐及 CP 按 canonical candidateId 校验身份重复及组合成员；REST、GraphQL 与 V2 问卷统一提交锁并原子释放，投票取证元数据实施统一内容和大小约束。
- **Fixed**：投票和问卷关键写入增加 PostgreSQL 账号行事务锁；相同最新有效内容重试不创建重复历史，真实修改及必要的提名变更继续追加。
- **Fixed**：监控可疑账号使用跨类别 SQL 聚合，预筛覆盖所有已启用的评分维度；移除固定候选数截断，按分数及账号 ID 确定性分页。
- **兼容性影响 / 数据迁移 / 配置变更**：无数据库迁移、无新增配置或日改票限制。合法候选 ID 表示继续兼容，异常可选遥测字段忽略。下一轮取证和处置方向见 BACKLOG。

## [2026-12-07] 换届读写与封榜校验

- **Fixed**：结果查询不跨届回落，主榜拒绝使用当前窗口重算往届；角色、音乐任一部门缺候选不发布快照，空部门不可封榜或覆盖正式榜（有候选但零票仍合法）。
- **Changed**：各投票接口读写均验证令牌届次；旧令牌须更新。0030 降级在任一原票已归届时拒绝删列；无新增迁移或配置。

## [2026-12-07] 原票按届隔离与封榜防误覆盖（本地实现）

- **Changed**：提交、回读、改票、统计、计票及 DSL、管理台监控与 CSV 按届次读取；mock 清理不再跨届，旧留档未归届时保持 NULL。
- **Added**：首次封榜默认拒绝覆盖既有结果（409）；管理台以独立确认发起显式更正。账号和人工复核仍为全局。
- **迁移／兼容性**：0030 接 0029，四张原票表新增可空 vote_year 并替换复合索引；无默认值、无自动回填或新增配置。必须停写切服，旧无届次原票不再出现在本届结果。见[换届与回滚](architecture/backend-overview.md#换届原票统计与归档)。

## [2026-12-07] 最终榜归档与跨届对比（本地实现）

- **Added**：合流迁移 `0029_final_ranking_history`；支持完整历史榜 JSON 校验与事务导入。角色／音乐主榜和 DSL 按本体读取两届官方历史，GraphQL 新增 `displayRankLast1/2`。
- **Changed**：最终榜归档保存未提前舍入的比例和当届真实零票候选。旧快照仍可读，没有历史的指标保留负值哨兵。
- **迁移与兼容性**：部署先升 0029，再部署后端、导入历史和重算目标届；新版结果前端最后发布。无配置变更，未操作云端。详见[导入和回滚](migration/final-ranking-display-rank.md)。

## [2026-12-05] 角色代表色配置

- **Added**：角色本体增加可空 `representative_color`，支持管理台资源编辑、目录导入/导出及候选列表和详情的 `representativeColor`。色值采用 #RRGGBB，前端自行生成浅代表色；音乐颜色契约不变。
- **迁移 / 兼容性**：`0028_character_color` 仅新增可空列，旧记录维持 NULL，不批量回填颜色或修改候选身份。部署后旧客户端可忽略新字段；新版前端对空值回退原默认色。升级后在管理台逐项或批量录入颜色；回滚先恢复旧服务版本，再 downgrade 至 0027（将丢失新增颜色列，若已录入先导出角色目录）。无需新增运行配置。

## [2026-12-04] 二创提名缓存集成测试

- **Fixed**：公开列表读取与提交后的缓存清理在集成测试中共用同一隔离 Redis，并校验已缓存的页面在撤下作品后失效。仅测试变更，无接口、配置或迁移影响。

## [2026-12-04] 二创提名的五个槽位与历史审核

- **Fixed**：REST 和 GraphQL 原子保存本人本届完整的 1～5 项名单。用户回读、管理端当前审核和公开提名人数均按有效槽位计算；移除或更改已批准作品后，原审核记录保留在历史中。
- **Changed**：后台可分别查阅当届、历史及待核对旧记录；历史行不可直接批准。REST 提名进入相同审核流程，响应保留 `ok` 并增加逐项结果。GraphQL 签名保持兼容。
- **迁移 / 运维**：部署需先升级至 `0027_dojin_nomination_slots`。旧数据默认保留、届次未知；确认运营窗口后，通过[兼容核对流程](migration/dojin-nomination-slots.md)预览并选择性回填，维护期间暂停写入。无需新增运行配置。

## [2026-12-04] 投票期联系方式与选民提交权限

- **Fixed**：正式投票期内限制已有账号补绑、更换手机或邮箱。公开参与人数和已审核提名数排除注销、封禁账号。
- **Changed**：REST 和 GraphQL 选票、提名和两版问卷提交逐次检查届次、实时投票窗口和暂停开关。暂停提交期间，原有查询和登录按既有权限运行。
- **兼容性 / 运维**：旧投票凭据需重新登录后才能写入，无数据库迁移。新增可选配置 `VOTE_SUBMISSIONS_PAUSED`（默认 `false`），配置分发和恢复步骤见[登录配置清单](operations/login-config-checklist.md)。

## [2026-12-03] 角色/音乐导入界面与真实基础资料归档

- **Added**：投票对象资源页接入角色/音乐 JSON、CSV 批量导入，支持文件、文本、更新差异、冲突及待新增作品预览，确认后写入基础资料（固定 `vote_year=null`）。
- **Added**：[标准资料目录](catalog/README.md)归档云端实测 77 个作品、250 个角色、617 首音乐；真实全量在空临时库导入再导出逐字段一致，再预览零变动、零冲突。
- **兼容性影响 / 数据迁移 / 配置变更**：复用既有导入接口，无后端 schema、数据迁移、候选或接口变化。归档仅只读业务资料，不含用户、选票、问卷、候选及资源文件本体。

## [2026-12-03] 作品封面资源

- **Added**：作品本体新增可空 `work.image_url`；管理台和作品导入/导出支持修改、保留及清除封面，公开完整作品目录和候选筛选元数据返回 `imageUrl`。
- **Changed**：已有作品新增/编辑先提交事务再失效读取缓存；角色及曲目自身资源字段不变。
- **数据迁移 / 兼容性**：`0025_work_image_url` 新增列；`0026_work_cover_backfill` 按完整作品名称和数据库分类回填 63 个已核验封面，只填 NULL，不新增、删除或重分类作品。详见[迁移与回滚说明](migration/work-cover-urls.md)。无新增运行配置。

## [2026-12-02] 管理台投票作废/恢复提示文案修正

- **Fixed**：监控作废/恢复接口的 `detail` 与管理台确认弹窗不再提示等待 B-050 计票重写，明确说明重新计票后将在榜单结果中生效；处置本身不触发重新计票。
- **Changed**：BACKLOG 关闭 monitor 文案待办，补记第 11→12 届投票与结果首页 `titleNum.svg` 替换事项。
- **兼容性影响 / 数据迁移 / 配置变更**：仅更新提示文字及注释，API 结构和计票行为不变；无需数据迁移或配置变更。

## [2026-12-02] 结果统计归档、趋势及快照正确性修复（本地实现，未部署）

- **Fixed**：最终榜单归档保留唯一顺位，新增并列展示名次，补写角色/音乐 `voteable_id`；同届部门完整归档可重复执行。
- **Fixed**：趋势按 attempt 优先重放，重算清除当届未产出的问卷统计键；主榜和高级搜索复用统一读取截止时刻和快照版本；计票结束仅释放自身持有的锁。
- **兼容性影响 / 数据迁移 / 配置变更**：需 Alembic 0025，无新增配置；GraphQL 时间轴及统计口径不变，旧缓存可读，旧归档 nullable 展示名次。详见 [归档迁移说明](migration/final-ranking-display-rank.md) 与 [快照时间范围](api/result-timeline.md)。

## [2026-12-01] SSO state/aud 校验、Scraper 防 SSRF/大包、管理端限速与 CORS 收紧（M-3~M-6，本地实现未部署）

- **Fixed**（M-3）：QQ 与 THBWiki SSO `authorize` 生成一次性 `state` 存 Redis（10 分钟 TTL），`callback` 原子消费校验防 CSRF；THBWiki `id_token` 启用 `aud == client_id` 校验。
- **Fixed**（M-4）：`src/apps/scraper/utils/network.py` 限制外呼响应体最大 5 MiB、重定向最多 5 跳，且每跳校验目标主机/解析 IP 禁止访问回环、私网与链路本地地址（防大包 OOM 与重定向 SSRF）。
- **Fixed**（M-5 / H-1 代码侧）：`require_admin` 对管理端鉴权失败按 IP 计数限速（5 分钟内超 10 次返回 `429 TOO_MANY_FAILED_ATTEMPTS`），挡住在线爆破。
- **Fixed**（M-6）：当 `CORS_ALLOWED_ORIGINS` 含 `"*"` 时自动设置 `allow_credentials=False`，显式配置正式域名时保持 `allow_credentials=True`。
- **兼容性影响 / 数据迁移 / 配置变更**：无数据库迁移、无新增配置键；SSO 回调须携带 `/authorize` 签发的有效一次性 `state`。

## [2026-12-01] GraphQL 查询防放大/关 Introspection 与公开接口参数上限（M-1、M-2，本地实现未部署）

- **Fixed**（M-1）：GraphQL schema 接入 `QueryDepthLimiter(10)`（豁免 `__` 前缀 introspection 以兼容测试机 codegen）、`MaxAliasesLimiter(15)`、`MaxTokensLimiter(1000)` 与动态 `_ConditionalDisableIntrospection`（`EXPOSE_API_DOCS=false` 时关闭 `__schema`/`__type`）；趋势与排名查询 `names` 上限 50、问卷查询 `question_ids` 上限 100（超限返回 `TOO_MANY_ITEMS`）。
- **Fixed**（M-2）：公开 `/api/v1/nominations/approved` 限制 `1 <= page <= 10000`（修复负数 page 500）、`1 <= page_size <= 100`，且空页（`page > 1`）不写 Redis；`/api/v1/vote-objects/{characters,music}` 与 `/api/v1/autocomplete/search` 限制 `1 <= vote_year <= 9999`、`candidate_id >= 1`，空年份结果不写缓存以防遍历打爆 Redis。
- **兼容性影响 / 数据迁移 / 配置变更**：无迁移、无新配置；测试环境在 `EXPOSE_API_DOCS=true` 时仍正常支持前端 GraphQL codegen。

## [2026-12-01] 人机验证默认开启、启动安全门禁与生产必配清单（S-2，本地实现未部署）

- **Changed**（S-2）：`ALIYUN_CAPTCHA_ENABLED` 代码默认值由 `False` 改为 `True`（不新增额外开关）；仅非生产环境按需显式设 `ALIYUN_CAPTCHA_ENABLED=false`。
- **Added**：`src/main.py` 启动 `lifespan` 增加 `validate_startup_security()`：人机验证开启但缺 `AK / Secret / SceneId` 时直接拒绝启动（fail-fast）；显式关闭人机验证、fail-open、弱 `JWT_SECRET_KEY`/`ADMIN_SECRET`、空 `ADMIN_ALLOWED_IPS` 或通配 `CORS_ALLOWED_ORIGINS` 时打印醒目 `SECURITY WARNING`。
- **Added**：新增高层总览文档 [生产环境必配清单](operations/v12-deployment/production-config-checklist.md) 并挂入 `docs/README.md` 与 `v12-deployment/README.md`。
- **兼容性影响 / 数据迁移 / 配置变更**：无数据库迁移、无新增配置键；**部署前注意**：未配置阿里云人机验证凭据的测试/本地环境须显式配置 `ALIYUN_CAPTCHA_ENABLED=false`，否则容器将按安全门禁拒绝启动。

## [2026-12-01] activity_log 接入统一 PII DEK 加密与管理台自动解密（H-5，本地实现未部署）

- **Added**：`src/common/crypto.py` 新增通用文本加解密 `encrypt_text` / `decrypt_text`（`enc:v1:<urlsafe-b64>`，复用现有 `PII_DEK_PATH` 密钥）；新增 Alembic 迁移 `0024`（`down_revision = "0023"`），在 PostgreSQL 上将 `activity_log` 的 5 个 PII 文本列放宽为 `TEXT`。
- **Fixed**（H-5）：`ActivityLogDAO.write` 落库前统一加密 `target_email`、`target_phone`、`old_value`、`new_value`、`requester_ip`；`AdminService.list_activity_logs` 读取时自动解密 `requester_ip` 返回完整 IP（同时兼容历史明文行），在不削弱反刷票排查能力的前提下消除 DB 明文 PII 旁路。
- **兼容性影响 / 数据迁移 / 配置变更**：无新增密钥或环境变量（复用既有 `PII_DEK_PATH`）；部署前须执行 `alembic upgrade head`（`0024` 仅放宽列类型，无数据修改，历史明文行自动兼容；`downgrade` 为 no-op）。

## [2026-12-01] Scraper 缓存去 pickle 改 JSON 与下线旧管理台（H-2、H-3，本地实现未部署）

- **Fixed**（H-2 代码侧）：`src/apps/scraper/utils/cache.py` 彻底移除 `pickle` 序列化，改用带白名单类型标签的 JSON 信封（支持 `RespBody` 及基础 JSON 值），消除 Redis 缓存投毒反序列化 RCE 风险；旧 hex-pickle 缓存自动安全失效回源。
- **Removed**（H-3）：下线并删除存在存储型 XSS 风险的 `src/admin_ui_legacy/index.html`，移除 `src/main.py` 中的 `/admin-ui-legacy` 静态挂载及 Vue 管理台顶栏的旧版跳转入口，重新构建 `src/admin_ui/`。
- **兼容性影响 / 数据迁移 / 配置变更**：无数据库迁移或配置变更；上线后原 scraper Redis 旧 pickle 缓存自动失效并重建，`/admin-ui-legacy` 不再可访问。

## [2026-12-01] 投票提交服务端时间戳覆写与按 attempt 优先排序（H-7，本地实现未部署）

- **Fixed**（H-7）：REST `/api/v1/{character,music,cp,paper,dojin}/` 的 `_bind_submit_identity` 与 `SubmitDAO._upsert` 强制使用服务端 UTC 时间覆写 `created_at` 并忽略客户端 `attempt`，防止调用方伪造未来时间戳锁死最新票或污染趋势分桶。
- **Changed**：`SubmitDAO.get_*_submit`、`latest_paper_json` 与 `ComputeDAO._latest_per_vote`/`_history_per_vote` 统一按 `(coalesce(attempt, 0) DESC, created_at DESC, id DESC)` 判定最新票；legacy 无 `attempt` 存量行仍按 `created_at` 排序。
- **兼容性影响 / 数据迁移 / 配置变更**：无数据库迁移或新配置；REST 请求体仍接受 `meta.created_at` / `meta.attempt` 字段但服务端不再采信其值。

## [2026-12-01] 失效账号（removed）权限与票权收口（S-1 方案 A + H-8，本地实现未部署）

- **Fixed**（H-8 / 投票与会话鉴权）：REST `/api/v1/{character,music,cp,paper,dojin,get-*,voting-status}/`、GraphQL `submit_bridge`、`questionnaire_v2`、`/api/v1/user/token-status` 与 legacy `/user-token-status` 均在 JWT 验签后校验数据库 `User.removed == False`，封禁或已注销账号持旧 `vote_token` / `session_token` 立即失效；legacy `/user-token-status` 同步交叉校验 `user_token` 与 `vote_token` 归属同一 `user_id`。
- **Fixed**（S-1 / 计票与删号防刷）：`ComputeDAO` 全部 9 项计票、趋势历史与问卷读取统一排除 `User.removed == True` 的 `vote_id`（不误伤无 `user` 行的历史迁移/合成票，管理员解封后重算自动恢复）；`remove_voter` 在账号已设密码时强制校验 `old_password`，并在删号后按不可逆盲索引写入 Redis 重注册冷却键（不存明文 PII）。
- **Added**：新增配置项 `REREGISTER_COOLDOWN_SECONDS`（默认 `86400`，`0` 关闭），并在 GraphQL 错误文案表补充 `USER_REMOVED`、`REREGISTER_COOLDOWN`。
- **兼容性影响 / 数据迁移 / 配置变更**：无数据库 schema 迁移；调用方若以无 `user` 行的伪造 token 调提交或状态接口将被 401/invalid 拒绝；已设密码账号调用 `remove_voter` 须提供正确 `old_password`。已通过全量回归与 `flake8` 检查（见分支 `fix/security-hardening`，尚未提交或部署）。

## [2026-11-10] 候选导入与新版答卷管理（本地实现，未部署）

- **Fixed**：候选导入改为引用既有角色/音乐，预览显示真实名称、作品、排序及新增/更新/不变；校验整数、重复及缺失对象，有错误整批不写，确认重新校验。管理台支持文件与示例，修改输入使预览失效，届次取服务端配置，编辑正确回填引用与排序。
- **Added**：新版答卷管理列表、可读详情、历史提交与整批作废/恢复接口和页面；显示原始填写完成情况及有效资格，孤立引用保留 ID 与输入。
- **Changed**：问卷门禁、统计与趋势排除作废批次；最新作废不回退旧批次，仍保留回填内容和再次提交。已缓存统计/高级筛选需手动重新计票更新，不连带作废其他票。
- **Removed**：管理台候选合并入口和通用监控的旧 paper 类别；账号取证页增加 V2 入口，概览及用户详情的问卷状态改读 V2。旧 raw_paper API、导出、同步与物理表后续退出。
- **兼容性影响**：候选导入错误不再允许部分写入；列表扩展 voteable_id/sort_order。通用监控不再接受 paper 类别，新版答卷使用独立管理接口。
- **数据迁移 / 配置变更**：新增 `0023`（父0022），paper_answer.invalidated 默认 false；需部署前迁移，无新配置。本轮纳入提交，未执行云端迁移或发布；[接口与回退说明](api/questionnaire-submissions.md)。

## [2026-11-10] 授权清理测试答卷与旧统计

- **Removed**：用户明确授权并私有备份后，通过一次性 Actions 删除 test_db 第12届24行非mock问卷答案和两个年份47个旧Redis结果键；复查均为0。
- **Changed**：保留表计数与清理前一致；账号/身份、角色/音乐/作品、候选及问卷定义未修改。结果接口进入 RESULT_NOT_COMPUTED，未重新计票；浏览器旧草稿需退出重登清理，未更改缓存协议。
- **兼容性影响 / 数据迁移 / 配置变更**：清除测试提交和结果，无 schema、应用配置、发布或部署变更。raw_paper仍为空表且代码依赖未退出，私有备份与执行证据见[记录](operations/test-data-cleanup-preflight-2026-11-10.md#授权清理执行结果)。

## [2026-11-10] 测试数据清理前只读调查

- **Added**：记录测试服务健康与第12届公开统计快照，整理模拟提交、旧结果缓存、备份恢复和 raw_paper 退出依赖的[核查说明](operations/test-data-cleanup-preflight-2026-11-10.md)。
- **Changed**：按用户要求通过临时只读 Actions 任务核验 test_db/0022：模拟提交0、raw_paper为0、paper_answer保留1人24行非mock答案；Redis旧结果为第12届37键及2026的10键。基础资料、账号与定义数量已记录，不再沿用历史模拟人数。
- **兼容性影响 / 数据迁移 / 配置变更**：仅调查文档和一次性只读核查；未执行删除、迁移、重算、发布或部署，未更改应用配置与当前开发分支。

## [2026-11-10] 作品批量导入

- **Added**：`POST /api/v1/admin/works/import` 支持 JSON/CSV 作品清单，默认仅预览；作品页增加文件选择、内容查看及新增/更新/跳过/错误预览，确认后批量写入。
- **Changed**：完整名称匹配，同名同分类跳过，分类变化更新已有行并保留 ID 和角色/音乐关联；文件内重复名称或非法记录使整批不写，清单外作品保留。
- **Changed**：BACKLOG 补充当前接手队列，区分已完成的基础资料导入导出与尚未执行的实际归档、模拟数据清理、旧问卷退出及 V2 管理。
- **兼容性影响**：现有作品导出文件可直接导回；恢复顺序为作品→角色/音乐，内部 ID 可变化。角色/音乐随行创建作品、candidate 与旧单条作品接口不变。
- **数据迁移 / 配置变更**：无；未操作真实数据库、推送或部署。范围及验证见[实施计划](superpowers/plans/2026-11-10-work-bulk-import.md)。

## [2026-11-10] 基础资料 JSON 下载

- **Added**：管理员接口 `GET /api/v1/admin/export/catalog?category=work|character|music` 下载完整作品、角色或音乐业务清单；作品页、资源页增加 JSON 下载按钮。
- **Changed**：清单采用业务导入字段，作品使用名称与分类，资源保留 URL，包含全部基础对象及未关联作品；不含数据库 ID、创建时间或 candidate，不受页面搜索和分页影响。
- **兼容性影响**：只读新增功能；角色/音乐可复用现有业务导入，作品独立批量导入暂未提供。设计及验证见[实施计划](superpowers/plans/2026-11-10-catalog-json-export.md)。
- **数据迁移 / 配置变更**：无；未查询、导出或改写真实云端数据，未推送或部署。

## [2026-11-10] 补齐基础资料业务导入的资源字段

- **Added**：角色和音乐 JSON/CSV 业务导入支持 `image_url`，音乐额外支持 `music_url`、`include`；新建预览和更新差异同步展示这些字段。
- **Changed**：收录列表沿用别名的数组/JSON数组文本/分号分隔解析，显式 `[]` 整体清空；省略、null及空白仍保留原值，角色忽略音乐专属字段。
- **兼容性影响**：此前忽略的资源字段现在会写入，其他匹配、作品关联及候选导入规则不变。
- **数据迁移 / 配置变更**：无；未修改真实数据、推送或部署。

## [2026-11-09] 问卷会话阶段文档收尾

- **Fixed**：四阶段计划/设计头部、架构入口和审查页对齐实际提交；不再把第一阶段写为未提交。修复API契约目录编号及锚点错位。
- **Changed**：当前问卷清单汇总前后端提交、真实数据未核验边界和接手顺序；索引明确四份问卷计划已完成，历史记录不作为待实施任务。
- **兼容性影响 / 数据迁移 / 配置变更**：仅文档，无代码、接口、数据或配置改动；未执行真实库检查、推送或部署。

## [2026-11-09] 新增独立问卷定义检查脚本

- **Added**：`python -m scripts.check_questionnaire` 批量只读检查四层定义，报告结构、父子/分支/互斥引用、题型、选项、code及整体必填/选填配置问题；保留孤立节点，一次列出全部发现。
- **Added**：退出0表示无错误（缺code等警告不阻断），退出1表示定义错误，退出2表示配置/查询/执行失败；可用于手动检查或发布前调用，输出不含原始数据库异常详情。操作说明见[问卷定义检查](operations/questionnaire-check.md)。
- **兼容性影响**：检查函数及命令均在单个脚本内，无新业务模块、接口或管理台页面，不改变后台保存/导入及用户作答流程；未自动接入CI或部署。只做静态定义检查，不求解所有答案分支。
- **数据迁移 / 配置变更**：无迁移、写库或新增配置，沿用应用数据库配置；本地相关检查通过，纳入本轮提交，真实库未运行，未推送或部署。

## [2026-11-09] 统一问卷投票闸门，退出旧问卷放行兼容

- **Changed**：角色/音乐/组合仅按本届最新已保存 V2 答案执行全部必填＋至少一份extra选填；移除 raw_paper 直接放行及无题目 row-coverage 完成兜底。
- **Fixed**：REST 将问卷未完成转换为 HTTP 422 / QUESTIONNAIRE_NOT_COMPLETED，避免未处理异常；GraphQL 中文提示说明必填及选填要求。前端区分草稿满足要求、保存成功和整套完成。
- **兼容性影响**：旧问卷 JSON 不再授予投票资格，没有可答题目的问卷不计完成；网站尚未对外发布，按用户确认退出上述兼容。旧接口和数据保留，提名不扩展闸门，单份统计独立于整套配额。
- **数据迁移 / 配置变更**：无表、接口或配置项新增，无迁移、清库、回填或重算；真实题库分类待核验。纳入本轮提交，未推送或部署，验证见[实施记录](superpowers/plans/2026-11-09-questionnaire-completion-gate.md)。

## [2026-11-09] 校正文档中的整体完成闸门边界

- **Fixed**：现役索引与剩余清单不再把已确认的整体条件列为待确认；旧阶段设计/计划标明后续规则入口，原始需求和阶段记录保留。
- **Changed**：说明逐问卷完成率独立于整套配额，保存成功与前端草稿预判不等于整套完成；明确角色/音乐/组合服务端闸门、现存旧兼容分支及其本轮退出计划，以及提名尚未调用同一闸门的现状。
- **兼容性影响 / 数据迁移 / 配置变更**：仅文档校正，无新增接口、数据迁移或配置变更；未核验真实题库或部署。

## [2026-11-09] 接入 main/extra 整体问卷完成政策

- **Changed**：复用 required/category，整体V2条件改为全部必填完成＋至少一份extra选填完成，允许多填；配置缺少必填或选填时不放行。前端预判与分类提示同步，单份完成和部分保存协议不变。
- **Added**：架构总览集中标明单份完成、整体政策、服务编排、实际投票闸门及前端预判的位置，说明以后调整字段/配额的入口。
- **兼容性影响**：以前仅完成必填即可满足V2条件，现在还需选填；legacy raw_paper 放行保留，题目/逐问卷完成率不改。未新增表、接口、配置字段或依赖。
- **数据迁移 / 配置变更**：无schema迁移；实际A/B/C/D题库的required/category须人工核对，未修改真实定义、回填、重算或部署。

## [2026-11-09] 确认新版问卷整体完成条件

- **Changed**：记录用户确认的四份问卷规则：A 必须完成，B/C/D 至少完成一份，允许多填；替代旧 PRD 的整套组合要求，单份完成规则沿用既有实现。
- **兼容性影响 / 数据迁移 / 配置变更**：本次仅记录需求，模型、接口、门禁及前端文案尚未调整；未操作真实题库或部署。

## [2026-11-09] 整理问卷剩余问题入口

- **Changed**：缺口文档顶部列出第二阶段提交后的六项剩余与数据核验事项，原始审查表标为历史；BACKLOG 同步 e9dc072 状态，避免把已完成作答校验重复列为待修。
- **兼容性影响 / 数据迁移 / 配置变更**：仅文档，无产品行为或数据变更。

## [2026-11-09] 后端问卷答案规则与完成度共用评估

- **Added**：纯规则评估模块，补齐单选数量、题型对应形式、多选 optionGroup、单向 mutex、可见分支与隐藏组校验；异常不收敛返回配置错误。
- **Fixed**：false/0 等选项错误类型不再被当作空草稿；非法新批次拒绝且保留旧记录。完成判断不再另算可见性，非法答案不计对应卷完成，其他合法问卷独立统计。
- **Changed**：经用户指定的一轮 Sol 子代理只读审阅，未发现新增待修问题；结构索引按请求/统计批次复用，投票门禁复用预读答案，去掉重复答案查询；GraphQL 成功 Boolean、答案字段和 INVALID_PAPER_ANSWER 契约保持，新增配置异常 error_kind。
- **兼容性影响**：正常前端合法输出保持可提交，合法部分作答可保存；此前仅受前端约束的非法请求现在拒绝。旧孤立组、空配置门禁兜底保留；required 产品规则和 legacy 门禁不变。历史非法答案可能改变重算后的完成率，但不改变本轮题目回答计票算法。
- **数据迁移 / 配置变更**：无；未增加表/缓存/依赖/独立接口，未回填、清理、重算、发布或部署。见[设计](superpowers/specs/2026-11-09-questionnaire-answer-rules-design.md)及[实施记录](superpowers/plans/2026-11-09-questionnaire-answer-rules.md)。

## [2026-11-09] 规划问卷答案校验与完成判断

- **Added**：基于现有提交形状、题型和关联规则编写第二阶段设计与四步实施计划，明确合法未完成可保存、非法不落库、规则计算复用、历史读取兼容和性能取样范围。
- **兼容性影响**：本次仅文档，产品代码和公开接口未修改；具体实现尚未开始。
- **数据迁移 / 配置变更**：无；未查询真实题库、部署、回填或重算。

## [2026-11-09] 问卷定义统一读取后端

- **Changed**：共享结构请求与类型，填写端改用应用内存复用；结果图表、文本详情和高级搜索按后端定义及 code 查询，支持加载失败重试、零回答显示；首页标题与说明读取后台内容。
- **Added**：管理台题目/选项 code 编辑、缺失提示；创建/更新/整树导入校验 ASCII 数字长度与同表重复，非法导入在替换旧树前拒绝。
- **Fixed**：结果查询补取完成率字段、空回答/趋势不再直接访问首条；修正接口结构示例及过时编码/趋势说明。
- **兼容性影响**：ID 作答关联、code 统计/DSL/链接保持；空 code 兼容，非空非法/重复 code 新写入分别返回 422/409。特殊图表和趋势代理绑定保留，未改门禁或统计算法。
- **数据迁移 / 配置变更**：无；不新增依赖或数据库约束，未回填、导入真实题库、重算、发布或部署。详见[设计](superpowers/specs/2026-11-09-questionnaire-backend-source-design.md)与[实施计划](superpowers/plans/2026-11-09-questionnaire-backend-source.md)。

## [2026-11-09] 登记问卷后端化迁移缺口

- **Added**：记录结果端静态题库引用、现有统计接口、id/code 与管理台断口，以及门禁、监控和跨届模型差异；第一阶段聚焦定义来源统一与编码维护，方案待确认。
- **Added**：按用户确认的角色模块加载方式编写设计和五步实施计划，明确结构内存复用、结果消费者接线、管理台编码校验、验证与回滚边界；尚未实现，具体校验细节供审阅。
- **兼容性影响**：仅审查记录，无产品代码或接口行为变化。
- **数据迁移 / 配置变更**：无；未查询线上题库、回填、重算或部署。

## [2026-11-08] 收敛现役文档入口与归档历史过程

- **Changed**：8 份已完成或被后续方案取代的实施计划、3 份明确失效的旧设计移入 archive，修正移动后的相对链接和现役索引；B-037 的展示差异与历史对比等实际剩余仍由 BACKLOG 跟踪。
- **Changed**：新增简短的当前后端结构／数据来源导航，明确设计记录与执行计划用途；不再从历史讨论或空 checkbox 重新派生工作。
- **Changed**：主 CHANGELOG 只保留近期条目，2026Q3 的 44 条记录按完整条目移入季度归档，历史正文保留。
- **兼容性影响**：仅文档路径和阅读入口变化，无代码、接口、依赖、测试门禁或工作流变化。
- **数据迁移 / 配置变更**：无；未部署、迁移、回填、重算或核验线上状态。

## [2026-11-08] 历史 BACKLOG 与文档状态核对

- **Changed**：按后端 44bd972、前端 edeaeea 核对，9 个已实现／过期条目退出开放队列并保留原始归档；修正“候选／问卷前端待做”“无生产通道”“爬虫无测试”“attempt 未展示”等失实状态。
- **Changed**：区分实际源码差异、外部／运营事项和按需建议；撤销 connect 必补、结果站旧 test／日期缺口、固定测试门禁等自动排期前提，保留历史对比接线和 monitor 提示等真实残留。
- **Changed**：同步索引、相关迁移计划／设计的当前状态、计票后补及 CI/CD 说明；证据、未核验范围和边界见 [核对记录](migration/backlog-audit-2026-11-08.md)。
- **兼容性影响**：仅文档，没有修改接口、功能、测试门禁或工作流；不据旧 checkbox 重跑迁移和部署。
- **数据迁移 / 配置变更**：无；未核验线上数据、Nacos、依赖告警或部署，不执行回填、重算、发布或依赖升级。

## [2026-11-08] 统一 autocomplete 搜索入口（第二阶段）

- **Changed**：唯一公开入口收敛到 `POST /api/v1/autocomplete/search`，采用分类／关键词／年度输入及完整 candidate IDs 输出；候选服务归入 `service.py`，DAO 年度参数只在查询时传入。
- **Removed**：旧 suggestions 请求响应模型、限量 ILIKE 查询、空 `search_cps()`、临时 `/autocomplete/candidates/search` 路由及重复服务文件；旧行为测试随对应功能移除，保留真实候选与缓存测试。
- **Changed**：配套前端调用统一路由，公共输入框更名为 `CandidateSearchInput.vue`；拼音算法、两层 Redis 缓存和筛选排序行为不变。
- **兼容性影响**：明确替换原 `/search` 的 suggestions 契约，临时候选路径不保留兼容别名；仓库内未发现旧建议业务调用方。前后端须使用同一阶段的配套版本，回滚亦同。B-062 旧 CP 空实现随功能移除，不代表新增 CP 组合搜索。
- **数据迁移 / 配置变更**：无数据库迁移、依赖或配置变化；沿用现有 autocomplete 缓存失效，新语料／结果 namespace 不变。未推送或部署。

## [2026-11-08] 拼音候选搜索迁至 Python 后端

- **Added**：`pypinyin==0.55.0` 与项目内纯匹配器，支持原文、全拼、声母简拼、多音字、混输和原有模糊音；新增 `POST /api/v1/autocomplete/candidates/search`，按分类与年度返回全部匹配 candidate IDs。
- **Added**：Redis 派生语料及查询结果各缓存 60 秒，复用现有 autocomplete 写入失效、手动清理及故障直算逻辑；不增加数据库字段或 JS 运行时。
- **Changed**：配套前端角色、音乐与 CP 成员选择使用新接口；保留个人筛选与排序，增加等待／失败提示并忽略过期响应，移除前端 Pinin。设计、实施计划和 API 契约已同步。
- **兼容性影响**：旧 `/autocomplete/search` 不变；需先发布后端，再发布配套前端；回滚先前端后后端。当前只在两个 `feat/pinyin-backend-search` 分支本地实现，未部署。
- **数据迁移 / 配置变更**：无数据迁移或新增配置；后端安装新增 Python 依赖。Redis 沿用既有配置。

## [2026-10-29] 生产上线前加固：关闭 API 文档 + 移除测试登录旁路 + deploy-prod 流水线

- **Added**：`Settings.expose_api_docs`（`EXPOSE_API_DOCS`，默认 `false`）。`src/main.py` 按开关传 `docs_url`/`redoc_url`/`openapi_url`，并给 `AppGraphQLRouter` 传 `graphql_ide`——关闭时 `/docs`、`/redoc`、`/openapi.json`、浏览器打开 `/graphql` 均 404，`POST /graphql` 不受影响。回归用例 `tests/unit/test_expose_api_docs.py`（8 例）。
- **Removed**：测试登录旁路整体删除（P-4）：`src/common/verification/test_bypass.py`、`sms_code.py`/`email_code.py` 两个 `consume` 短路、`Settings` 两个字段、`tests/unit/test_test_login_bypass.py`。测试/生产 Nacos 同步删键；`grep -r TEST_LOGIN_BYPASS src` 为空。设计稿与操作文档标记为已移除，`scripts/e2e/scraper_frontend.js` 改为需真实验证码。
- **Added**：`.github/workflows/deploy-test.yml` 新增 `deploy_prod` 手动触发开关与 `deploy-prod` job（`needs: [build-backend, deploy-test]`，复用同一 digest 部署到生产机 `/opt/thvote/prod`）；compose 未变，依赖（redis/nacos）由生产目录的 `docker-compose.deps.yml` 单独维护。
- **Fixed**：`TRUSTED_PROXY_IPS` / `ADMIN_ALLOWED_IPS` 改为 `NoDecode` + 宽容解析，接受 `""`、JSON 数组、逗号分隔三种写法。此前把这两个键按文档写成空串会让 `Settings()` 在 import 期抛 `SettingsError`、进程起不来（生产首次部署实测踩中）。用例 `tests/unit/test_config_ip_lists.py`。
- **兼容性影响**：生产环境 graphQL 文档/调试界面不可用属预期；调用方若依赖 `/openapi.json` 生成客户端，需在测试环境用 `EXPOSE_API_DOCS=true`。
- **数据迁移 / 配置变更**：生产 Nacos 新建 namespace `thvote-prod` + dataId `thvote_be`；`ADMIN_ALLOWED_IPS`/`TRUSTED_PROXY_IPS` 留空、`EXPOSE_API_DOCS=false`。未导入用户数据、未改前端仓库。

## [2026-10-22] 详情问卷保留筛选条件与组合目标

- **Fixed**：角色/音乐/组合详情问卷将原约束与目标对象通过 AND 合并，保留 OR 分组；三个本届榜单的指令模式详情链接也携带原约束。沿用已有压缩 URL 参数并兼容旧链接。
- **Added**：现有高级搜索 DSL 支持 `cp=("A","B"[,"C"])`，完整无序组合匹配、保留重复成员，基于组合票而非角色共同投票。
- **兼容性影响**：GraphQL/REST 字段不变，query 语法加法扩展；先发布后端再发布前端。
- **数据迁移 / 配置变更**：无；未发布、部署或操作真实数据。见 [详情筛选说明](api/result-detail-filters.md)。

## [2026-10-22] 修正部门有效票与问卷填写统计

- **Fixed**：角色/音乐/组合 `global.totalVotes` 按最新、未作废的部门提交计票，不再累加票位；单票组合不入榜但其提交仍计有效票。候选票数、本命及平均/中位得票不变。
- **Fixed**：问卷完成率按真实问卷 key、当届最新答案批次、实际可见题组和实质作答计算；复用门禁规则且保持门禁行为。主榜及高级搜索共用人群统计，结果前端从既有结构接口读取问卷标题，提示显示实际完成率。
- **兼容性影响**：响应字段不变，修正 totalVotes 和 completion.name 口径；旧结果须安排人工重算后更新。图表形式不变，不新增反作弊规则。
- **数据迁移 / 配置变更**：无；未发布、未重算真实结果。见 [统计口径说明](api/result-statistics.md)。

## [2026-10-22] 结果快照时间范围与趋势横轴

- **Added**：计票与结果一起保存投票起止、统计截止、结果生成时间；新增可空 GraphQL `queryResultTimeline(voteYear)`，旧缓存返回 null。
- **Fixed**：趋势桶保留不足一小时的末桶；高级搜索按主榜快照时间分桶，避免配置修改后日期错位。结果前端六处趋势页使用同份时间元信息，移除旧固定日期与延伸至 2099 年的横轴。
- **兼容性影响**：接口加法式变更；新前端需后端先发布。旧快照排名可读，趋势待人工重新计票生成时间信息后显示；反作弊完成后人工计票的流程不变。
- **数据迁移 / 配置变更**：无数据库迁移、无新增配置；未部署、未重算线上结果。见 [接口与发布说明](api/result-timeline.md)。

## [2026-10-20] Scraper 测试补齐 + DLsite 解析修复（B-063）

> 前端作品提名页的“自动获取信息”此前只有 URL 路由/限流测试；本轮补全
> 站点路由与关键解析器单测，并用 Playwright 从真实前端页面验证。

### Added
- **`tests/unit/test_scraper_sites.py`**（22 例）：Steam/THBWiki/Bilibili/DLsite/Dizzylab/Melon 的成功解析；Pixiv/YouTube/Twitter 缺凭据 fail-closed；AcFun/Nico/贴吧/微博 结构缺失时返回结构化 `parsererr`；`process.get_data` 对未知 URL 与解析异常的处理。
- **URL 路由全量用例**：Bilibili（BV/AV/CV/移动端）、Twitter/X、Pixiv 图/小说、Nico 动画/静画、YouTube、微博、贴吧、PatchyVideo、Steam、DLsite、Melonbooks、Dizzylab、AcFun 视频/文章，共 28 个链接形态。
- **`scripts/e2e/scraper_frontend.js` + `docs/testing/scraper-e2e.md`**：Playwright 从前端登录/提名页发起的真实 E2E 脚本与运行手册。

### Fixed
- **DLsite 解析**：`title_el[0].text_content()` 是 BeautifulSoup API，lxml 元素没有该方法，真实页面会直接 `parsererr`；改为 `"".join(itertext())`。
- **Bilibili 无账号抓取**：不再只发随机 `buvid3`。`get_cookies()` 先读 env 覆盖，再查 12h 缓存，最后调用 `/x/frontend/finger/spi` 获取访客 `buvid3/buvid4` + 当前 `b_nut`；无需 `SESSDATA`，Redis 故障也不阻断。**注**：测试机出口 IP 仍被 B 站风控返回 HTML，本机同代码实测 code=0；该机需代理或 SESSDATA 才能真实抓取。

### Tests
- Scraper 相关 51 例全过；`apps/scraper` 行覆盖 **22.1% → 55%**（Steam/THBWiki/DLsite/Dizzylab/Melon 均 69%+）。
- Playwright 前端 E2E：手机号 `19900000001` + 固定码 `888888` 登录，提名页实测 THBWiki/Steam 自动填充成功，Bilibili 当前失败与非法域名均按预期报错。

## [2026-10-20] 老 Mongo 用户导入：bcrypt 兼容 + 旧 id 映射（migration 0020）

> 为把 `thvote_users/voters.bson`（121,957 条）导入测试库，恢复 0018 删掉的
> bcrypt+salt 校验，并新增旧 `_id` 到新 UUID 账号的桥表。旧选票不导（D3-A）。

### Added
- **migration 0020/0021**：`user.legacy_salt`、`legacy_user_mapping(legacy_object_id, user_id, role, batch_id, imported_at)`；0021 把 `role` 放宽到 VARCHAR(32)（`conflict_existing` 长 17，0020 的 16 不够）。
- **`src/db_model/legacy_user_mapping.py`**：映射模型（role ∈ primary/duplicate/conflict_existing）。
- **`scripts/import_legacy_voters.py`**：流式解析、按 `voter_logs` 最后活动去重、测试账号/坏邮箱过滤、分批写入、preflight/commit 双模式。
- **`scripts/rollback_legacy_user_import.py`**：按 batch 回滚，带投票/日志引用保护。
- **`scripts/backup_user_tables.py`**：无 `pg_dump` 依赖的 CSV 轻量备份。
- 测试：`test_legacy_password.py`、`test_legacy_voter_import.py`、`test_legacy_login_compat.py`。

### Changed
- **`src/common/security/password.py`**：新增 `verify_legacy_password` / `verify_any_password`；`AuthProvider` 暴露同名方法。
- **`src/apps/user/service.py`**：登录、改密、注销改用 `verify_any_password`；bcrypt 登录成功后升级 Argon2id 并清空 `legacy_salt`。
- **`pyproject.toml`**：加回 `bcrypt>=4.0.0`；`sqlalchemy` 改为 `sqlalchemy[asyncio]`，显式拉 `greenlet`（SQLAlchemy 2.1 起不再自动安装，Python 3.14 CI 的 alembic 因此失败）。

### 兼容性
- Argon2i 老哈希无需改动即可验证并自动升级；bcrypt 老哈希保留原密码。
- 新注册账号行为不变（始终 Argon2id，`legacy_salt` 为 NULL）。
- 对外接口 shape 不变。

### Tests
- 新增 16 个单元用例 + 5 个登录兼容集成用例；相关 user/auth 回归 38 passed。
- 真实 dump 只读 preflight 计数：winners 80,053 / users 80,050 / mappings 121,951 / conflicts 3。

历史记录：[2026Q3](CHANGELOG-archive-2026Q3.md)；[2026H1](CHANGELOG-archive-2026H1.md)。
