# THVote 后端 API 契约（前端开发用）

> 版本：1.0
> 创建日期：2026-07-20
> Base URL：`/api/v1`
> Content-Type：`application/json`
> 字符编码：UTF-8
> 错误格式：`{ "detail": "<message>" }`
> 分页：`page` 从 1 开始，`pageSize` 默认 50

---

## 目录

1. [公共接口](#一公共接口)
2. [用户与认证](#二用户与认证)
3. [投票提交](#三投票提交)
4. [投票对象](#四投票对象vote-objects)
5. [投票结果](#五投票结果)
6. [问卷](#六问卷)
7. [自动补全](#七自动补全)
8. [爬虫](#八爬虫)
9. [Admin 管理后台](#九admin-管理后台)
10. [改动标记](#十改动标记)

---

## 一、公共接口

### `GET /health`

```
Response 200:
{
  "status": "ok" | "degraded",
  "db_status": "ok" | "unavailable",
  "vote_year": 2025
}
```

---

## 二、用户与认证

### 2.1 发送验证码

#### `POST /user/send-email-code`

```
Request:  { "email": "user@example.com" }
Response 200: { "ok": true }
```

#### `POST /user/send-sms-code`

```
Request:  { "phone": "+8613800000000" }
Response 200: { "ok": true }
```

REST 与 GraphQL 的发码、验证码登录、联系方式绑定使用同一身份归一化规则：
邮箱去除首尾空白并转为小写；手机号仅支持中国大陆 11 位移动号码，兼容可选 `+86` 前缀及其后的空白，内部统一为 11 位号码。
历史带 `+86` 的身份仍可登录、查询和检查注销冷却；两种表示分属不同历史账号时拒绝自动合并，交由管理员核对。
不改变邮箱别名和投票资格策略（仍允许经验证的邮箱或手机参投）。邮箱验证码的成功消费和错误次数处理使用 Redis 原子操作。

手机、邮箱均为单联系方式 120 秒重发间隔及北京时间自然日默认最多 10 次发送（`SEND_CODE_DAILY_CONTACT_LIMIT` 可配置）。
额度在通过人机验证和冷却检查、准备调用发送服务时扣除；供应商发送失败也计入，冷却或日额度拒绝不额外扣减。
超过额度返回既有 `REQUEST_TOO_FREQUENT`（REST 429）。

### 2.2 登录

三种登录方式，响应结构相同：

```
Response 200:
{
  "userToken": "eyJ...",
  "voteToken": "eyJ..." | null,   // 仅在投票窗口内且用户已验证手机/邮箱时返回
  "voter": { ... }                  // VoterFE 对象
}
```

#### `POST /user/login-email-password`

```
Request: { "email": "...", "password": "..." }
```

#### `POST /user/login-email`

```
Request: { "email": "...", "code": "123456" }
```

#### `POST /user/login-phone`

```
Request: { "phone": "...", "code": "123456" }
```

### 2.3 信息更新

以下接口均需 userToken 鉴权，响应 `{ "ok": true }`。

| 接口 | Request |
|---|---|
| `POST /user/update-email` | `{ "email": "...", "code": "..." }` |
| `POST /user/update-phone` | `{ "phone": "...", "code": "..." }` |
| `POST /user/update-nickname` | `{ "nickname": "..." }` |
| `POST /user/update-password` | `{ "oldPassword": "...", "newPassword": "..." }` |
| `POST /user/remove-voter` | `{}` |
| `POST /user/token-status` | `{ "token": "..." }` |

### 2.4 获取当前用户

#### `GET /user/me`

Header: `Authorization: Bearer <userToken>`

```
Response 200: VoterFE 对象
{
  "id": "...",
  "nickname": "...",
  "email": "...",
  "phoneNumber": "...",
  "phoneVerified": true,
  "emailVerified": false,
  "pfp": null,
  "registerDate": "2025-07-01T00:00:00Z",
  ...
}
```

### 2.5 SSO 登录

| 接口 | 说明 |
|---|---|
| `GET /user/sso/qq/authorize` | QQ 登录跳转 |
| `GET /user/sso/qq/callback?code=...&state=...` | QQ 回调 |
| `POST /user/sso/qq/bind` | QQ 绑定 `{ "code": "..." }` |
| `GET /user/sso/thbwiki/authorize` | THBWiki 登录跳转 |
| `GET /user/sso/thbwiki/callback?code=...&state=...` | THBWiki 回调 |
| `POST /user/sso/thbwiki/bind` | THBWiki 绑定 `{ "code": "..." }` |

---

## 三、投票提交

### 3.1 写入投票

每个接口需要 voteToken 鉴权。request 中包含投票项和 meta 元数据。

角色、音乐和 CP 仍兼容当届 candidateId 与历史候选 ID。
重复项、CP 成员规则及主动方归属统一按当届 canonical candidateId 校验，与计票一致；合法提交的原始 ID 表示不变。

```
Response 200: { "ok": true }
```

#### `POST /character/`

```typescript
interface CharacterSubmitRequest {
  characters: VoteSlot[];
  meta: SubmitMeta;
}

interface VoteSlot {
  id: number;            // candidateId ← 来自 /vote-objects/characters
  first: boolean;        // 是否本命
  reason: string | null;
}
```

#### `POST /music/`

```typescript
interface MusicSubmitRequest {
  music: VoteSlot[];
  meta: SubmitMeta;
}
// VoteSlot 同上，id = candidateId ← 来自 /vote-objects/music
```

#### `POST /cp/`

```typescript
interface CPSubmitRequest {
  cps: CPSlot[];
  meta: SubmitMeta;
}

interface CPSlot {
  id_a: string;
  id_b: string;
  id_c: string | null;
  active: string | null;
  first: boolean;
  reason: string | null;
}
```

#### `POST /paper/`

```typescript
interface PaperSubmitRequest {
  papers_json: string;   // JSON 字符串
  meta: SubmitMeta;
}
```

#### `POST /dojin/`

```typescript
interface DojinSubmitRequest {
  dojins: DojinSlot[];
  meta: SubmitMeta;
}

interface DojinSlot {
  dojin_type: string;
  url: string;
  title: string;
  author: string;
  reason: string;
  image_url: string | null;
}
```

二创提名的 `POST /dojin/` 与 GraphQL `submitDojin` 接收本人本届**完整的有序名单**，每次提交 1～5 项。例：已有 A、B，提交 A、C 后当前名单为 A、C。A 及其审核结论保留，B 撤下但保留审核历史，C 待审。修改作品链接、标题、作者、理由、种类或封面均视为新审核版本。仅重排不会触发复审，重复提交相同名单也不会增加在审或公开条目。

逐项返回 `accepted`（新增或修改后送审的数量）、`skipped`（重复作品或已有未改动条目）、`rejected`（校验失败的条目及原因）；数组索引从 0 开始。REST 保留 `ok: true` 并附上上述结果。域名、作品发布时间及独立提名窗口检查适用于两个入口。相同 UDID 或相同 URL 的作品在名单内只保留一项。某一项校验失败时尽可能保留该显示位置原有作品；如所有项均被拒，原名单完整保留。不同作品可以同名。

### 3.2 公共 Metadata

```typescript
interface SubmitMeta {
  voteToken?: string;       // 也可放在 Header
  voteId?: string;          // 服务端忽略：写入时一律取 voteToken 的 user_id（2026-09-13 起）
  attempt: number | null;
  createdAt: string;        // ISO 8601
  userIp: string;
  additionalFingreprint?: string | null;
}
```

**提交权限（REST 与 GraphQL）**。每次选民提交都校验当届投票凭据、当前投票窗口和运营暂停状态。这覆盖角色、音乐、组合、作品提名以及两版问卷。临时停写返回 `VOTE_SUBMISSIONS_PAUSED`，超出有效窗口返回 `VOTE_WINDOW_CLOSED`（REST 均为 403）。窗口配置无效时拒绝写入（`VOTE_WINDOW_INVALID`，503）。缺少届次的旧凭据或届次不匹配时返回 `INVALID_TOKEN`（401），用户重新登录后可领取本届凭据。提名原有的业务限制继续生效。

**并发与取证元数据**。REST、GraphQL 及 V2 问卷共用账号级提交锁，释放锁时原子校验持有者。关键写入还在 PostgreSQL 事务中锁定账号行，串行检查账号状态、问卷门禁、最新内容及批次编号；二创提名外部作品查询不持有数据库行锁。REST 与 GraphQL 原票取证字段统一限制内容和长度：UA 取实际请求头，环境信息仅保留时区、屏幕和语言，设备标识及填写耗时经过范围校验。异常可选取证信息忽略，不影响选票资格；客户端上报信息仅用于事后审查。

**重复提交**。最新有效选票或问卷未发生业务内容变化时，返回成功而不新增原票/答卷批次。真实修改继续追加历史，无额外的日改票次数限制。作废记录不作为有效幂等依据；二创提名只有在当前票位、审核相关内容均未变化时才合并重复历史。

**账号绑定**。正式投票窗口内，已有账号通过 `updateEmail`、`updatePhone` 或对应 REST 入口补绑、换绑均返回 `VOTE_CONTACT_LOCKED`（403）。临时停写期间同样适用。首次验证码登录可照常创建账号。自助注销释放身份后，沿用现有重新注册冷却期。主榜重算、公开参与人数与提名数排除注销账号，旧榜单按原发布周期刷新。

### 3.3 读取已提交的投票

需要 **voteToken** 鉴权（2026-09-13 起）：请求体带 `vote_token`，服务端解出 user_id 后只返回该用户自己的提交。缺失或无效 token 一律 `401`（`detail` = `VOTE_TOKEN_REQUIRED` 或校验错误码）。旧字段 `vote_id` 仍可传但被忽略，兼容期结束后移除。

| 接口 | Request | Response |
|---|---|---|
| `POST /get-character/` | `{ "vote_token": "..." }` | `CharacterSubmitRequest` 或空 |
| `POST /get-music/` | `{ "vote_token": "..." }` | `MusicSubmitRequest` 或空 |
| `POST /get-cp/` | `{ "vote_token": "..." }` | `CPSubmitRequest` 或空 |
| `POST /get-paper/` | `{ "vote_token": "..." }` | `PaperSubmitRequest` 或空 |
| `POST /get-dojin/` | `{ "vote_token": "..." }` | `DojinSubmitRequest` 或空 |

`getSubmitDojinVote` 与 REST `get-dojin` 均按槽位顺序返回本人的当届名单，空名单返回 `dojins: []`。

### 3.4 投票状态

| 接口 | 说明 |
|---|---|
| `POST /voting-status/` `{ "vote_token": "..." }` | 需 voteToken 鉴权，返回**该用户自己**的 `{ characters, musics, cps, papers, dojin }`（均为 bool） |
| `POST /voting-statistics/` `{}` | 返回总投票人数统计 |
| `GET /nominations/approved` | 已审核通过的同人提名列表 |

---

## 四、投票对象（Vote Objects）

> 🚧 2026-09-16（迁移 0019）：资源类 URL 从「前端静态表按 `name` 匹配」迁到后端，
> 与 voteable 1:1 绑定。item 新增 `imageUrl` / `aliases`（音乐再加 `musicUrl` / `include`），
> 前端直接使用，不再本地匹配资源。`_source` 数据见后端 `scripts/voteable_resources.json`。

### 4.1 获取角色列表

```
GET /vote-objects/characters?vote_year={year}
```

| Query | 类型 | 必填 | 说明 |
|---|---|---|---|
| `vote_year` | int | 否 | 默认 `settings.vote_year` |

```typescript
// Response 200:
interface VoteObjectsCharacterResponse {
  voteYear: number;
  groups: CharacterGroup[];
  filterMeta: FilterMeta;        // 前端筛选下拉用
  aliasMap: Record<string, number>;
}

interface CharacterGroup {
  group: string;                 // work 名（首登作品），空 = 未分类
  items: CharacterItem[];
}

interface CharacterItem {
  candidateId: number;           // 🔑 投票时作为 VoteSlot.id 提交
  name: string;
  nameJp: string;
  type: string;                  // old / new / book / CD / others
  firstAppearance: string | null; // YYYYMMDD
  appearanceOrder: number | null; // 0034：同作品同日的出场序号，0 有效
  workIds: number[];
  workTypes: string[];
  imageUrl: string | null;       // 🆕 0019：立绘；null → 前端占位图
  representativeColor: string | null; // 0028：角色本体代表色 #RRGGBB；null → 默认色
  aliases: string[];             // 🆕 0019：别名（前端搜索语料）
}

interface FilterMeta {
  kinds: { type: string; label: string }[];
  works: { workId: number; name: string; type: string; imageUrl: string | null }[];
}
```

#### 角色出场顺序与迁移

`appearanceOrder` 属于跨届角色本体，取值为 0 至 2147483647 的整数或 null。
资料维护时，每部作品从 1 连续编号，单人作品填 1，跨作品的“其他”组留空。为兼容已有清单，接口仍接受 0。
接口按角色名称、候选 ID 查询，再按首登作品分组。角色和 CP 选择器以
`firstAppearance` 为第一排序条件；同日不同作品保持接口分组次序。
同一作品同一天内，已设置序号的角色按所选方向排列，序号相同时按数字
`candidateId` 升序。未设置的角色排在本组已设置的角色之后，彼此保持接口顺序。
没有作品的角色不比较序号。名称排序、已选票位和年度计票用的
`candidate_character.sort_order` 均独立于该字段。

迁移 `0034_character_appearance_order` 接 `0033_election_disposition_audit`，
为 `voteable_character` 增加可空的 `appearance_order INTEGER` 和非负约束。
无默认值，不做回填，序号由后续资料维护决定。先升级数据库，再启用新版后端。
旧前端忽略新字段，新前端遇到旧接口或全空序号时保持原顺序。
回退时先恢复旧后端，可保留新列；如需降级数据库，先导出角色清单备份，
降级会删除该列及已维护的值。

### 获取完整作品目录

`GET /vote-objects/works` 返回所有作品本体（含未进入当前届次候选的作品），按 ID 排序：

```typescript
interface WorkItem {
  workId: number;
  name: string;
  type: string;
  imageUrl: string | null;       // 作品封面，未配置为 null
}
// Response 200: WorkItem[]
```

角色、音乐列表的 `filterMeta.works` 也包含此字段。候选项自己的
`imageUrl` 仍来自角色/音乐本体，保持原语义。

### 4.2 获取音乐列表

```
GET /vote-objects/music?vote_year={year}
```

```typescript
interface VoteObjectsMusicResponse {
  voteYear: number;
  groups: MusicGroup[];
  filterMeta: FilterMeta;
  aliasMap: Record<string, number>;
}

interface MusicGroup {
  group: string;                 // work 名（专辑），空 = 未分类
  items: MusicItem[];
}

interface MusicItem {
  candidateId: number;
  name: string;
  nameJp: string;
  type: string;                  // game / book / CD / others
  firstAppearance: string | null;
  workIds: number[];
  workTypes: string[];
  imageUrl: string | null;       // 🆕 0019：封面
  musicUrl: string | null;       // 🆕 0019：试听（短音频）
  include: string[];             // 🆕 0019：收录专辑列表
  aliases: string[];
}
```

### 4.3 获取单个详情

```
GET /vote-objects/{category}/{candidateId}
```

| Path | 类型 | 值 |
|---|---|---|
| `category` | enum | `"character"` 或 `"music"` |
| `candidateId` | int | 列表里的 `candidateId` |

返回该 item 全部字段 + `voteYear`（`imageUrl/aliases`，角色含 `representativeColor/appearanceOrder`，音乐含 `musicUrl/include`）。不存在 → `404 NOT_FOUND`。

### 4.4 资源配置（管理端）

见 §9.5「Voteable 管理」的 `PUT /admin/voteables/{id}/resources`。

---

## 五、投票结果

所有接口使用 POST，request body 中带查询参数。

### 5.1 `POST /result/ranking/`

```typescript
// Request:
{ "category": "character" | "music" | "cp", "vote_year"?: number, "names"?: string[] }

// Response:
{
  "rankings": [{
    "rank": [{ "rank": 1, "vote_count": 100, "favorite_vote_count": 30, ... }],
    "display_rank": 1,
    "name": "博麗靈夢",
    "voteableId": 5,         // 🆕
    "favorite_vote_count_weighted": 190,
    "type": "主角",
    "origin": "東方紅魔鄉",
    "name_jp": "博麗 霊夢",
    ...
  }],
  "global": { "total_unique_items": 150, "total_votes": 10000, ... }
}
```

### 5.2 `POST /result/trends/`

```typescript
// Request: { "category": "...", "name": "...", "vote_year"?: number }
// Response: { "trend": [...], "trend_first": [...] }
```

### 5.3 `POST /result/global-stats/`

```typescript
// Request: { "vote_year"?: number }
// Response: { "num_vote": 5000, "num_char": 4500, "num_music": 4000, "num_male": 3000, ... }
```

### 5.4 `POST /result/single/`

```typescript
// Request: { "category": "...", "name": "...", "vote_year"?: number }
// Response: 单个 ranking 条目（同 ranking 数组元素）
```

### 5.5 `POST /result/reasons/`

```typescript
// Request: { "category": "...", "name": "...", "vote_year"?: number }
// Response: { "reasons": ["因为...", "因为..."] }
```

### 5.6 `POST /result/covote/`

```typescript
// Request: { "category": "...", "vote_year"?: number }
// Response: { "items": [{ "a": "A", "b": "B", "cv": 0.85, ... }] }
```

### 5.7 `POST /result/completion-rates/`

```typescript
// Request: { "vote_year"?: number }
// Response: { "character": 0.9, "music": 0.8, "cp": 0.5, "questionnaire": 0.7 }
```

### 5.8 `POST /result/questionnaire/`

```typescript
// Request: { "question_id": "...", "vote_year"?: number }
// Response: { "answers_cat": [...], "answers_str": [...], "total": 500 }
```

### 5.9 `POST /result/questionnaire-trend/`

同 questionnaire，语义为历年趋势。

---

## 六、问卷

### `GET /questionnaire/structure`

无年度参数，返回后台当前维护的定义。以下 ID/code 为格式示例，不代表线上题库：

```json
{
  "questionnaires": [{
    "id": 1, "key": "main_required", "title": "基础问卷",
    "introduction": "说明", "category": "main", "required": true, "order": 1,
    "questionGroups": [{
      "id": 10, "order": 1, "hiddenByDefault": false,
      "questions": [{
        "id": 100, "code": "11011", "order": 1, "type": "Single",
        "content": "题干", "introduction": "", "maxInputLen": 1000,
        "options": [{
          "id": 200, "code": "1101101", "order": 1, "content": "选项",
          "relatedQuestionIds": [], "mutexOptionIds": [], "optionGroup": 0
        }]
      }]
    }]
  }]
}
```

- id 为内部关联键；作答、related/mutex 保存真实 id。code 是可空字符串，结果查询/DSL 使用它，不按 id 截取层级或补造 code。
- 问卷结构后端缓存 1800 秒，管理写入触发失效。填写与结果应用各自运行期间内存复用；刷新重新请求，不用 sessionStorage 旧题库兜底。个人答案草稿继续单独存 localStorage。
- 管理题目/选项接口支持 code；省略字段的局部更新保留原值，null/空白清空；非空题目须 5 位 ASCII 数字、选项须 7 位。格式错误返回 `422 INVALID_QUESTIONNAIRE_CODE`，同表非空编码重复返回 `409 QUESTIONNAIRE_CODE_CONFLICT`。整树导入先检查编码再替换原树；仅应用层检查，无新增数据库约束。
- 缺 code 的题目仍可填写，结果和管理页提示其统计配置缺失；高级搜索不提供无法生成编码条件的题目/选项。无自动编号、回填或重算。
- `queryQuestionnaire` 返回计数/文本，不附题干与选项文案。结果端以结构的 code 映射关联，已计票但某题无数据时补零；整届未计票保留 RESULT_NOT_COMPUTED 错误。
- 修改 code 或题目含义后须人工核对旧结果与链接；结构编辑不自动更新计票快照。结构不分届次，未新增历史定义版本。

### V2 答案提交与完成判断

`submitPaperV2(voteToken: String!, answers: JSON!, deviceId: String = null, clientEnv: String = null, fillDurationMs: Int = null): Boolean!` 兼容只传 voteToken 和 answers 的旧调用。设备、环境 JSON 字符串和本次填写毫秒数可省略，仅用于[安全事件记录](../security/telemetry-and-risk-control-audit.md#33-v2-问卷接口)，不参与答案比对。

成功返回仍为 Boolean，表示合法快照已保存，不表示整套已完成；answers 仍是全量题组行数组。请求可包含其他未完成问卷、可见未答题和空隐藏组；没有增加单独预校验接口或完成字段。

- 后端一次加载定义、建立真实 ID 索引，检查 ID/归属、选项列表及文本类型、重复行/选项和长度，然后评估题型、分支及互斥。
- Single 允许零/一项，Multiple 已选项必须属于同一 optionGroup；选择题不能携带非空文本，Input 不能携带选项。零选项/空文本表示未答，不等于非法。
- 当前题必须属于实际可见分支；隐藏题组只接受空状态。related 仅由同一问卷内当前可见且分支匹配的作答触发，隐藏组不能自触发。多来源命中同组时，当前题在命中集合内可保留；无触发则采用默认题或隐藏。
- 显式 mutex 按声明方向检查，不能同时提交互斥选项。后端不替用户删选项或换题后再保存。
- 用户作答非法沿用 GraphQL `errors[].extensions.error_kind=INVALID_PAPER_ANSWER`，human_readable_message 提供题组及原因，error_message 提供内部原因码；不会写入新行或 attempt，旧批次保持。
- 关联无法在有界轮数内稳定时返回 `QUESTIONNAIRE_CONFIGURATION_ERROR`，提示联系管理员，不能作为完成或成功保存。没有追加完整管理端题库治理或修改前端规则。
- 合法部分答案可保存；完成判定按同一评估中可见且合法已答的组计算。整体投票条件为至少存在一份必填、全部required完成，并至少完成一份category=extra且非required的选填问卷；缺少配置不视为完成。raw_paper 不再授予投票资格。
- 角色/音乐/组合提交由 `SubmitService._require_questionnaire` 对已保存答案执行闸门；前端按当前草稿的完成预判不表示已经保存。提名服务未调用同一闸门，不能宣称所有提交入口均受此服务端条件限制。
- 问卷未完成时，角色/音乐/组合 REST 返回 HTTP 422，`detail=QUESTIONNAIRE_NOT_COMPLETED`；GraphQL 返回同名 `errors[].extensions.error_kind` 及中文补填提示，均在写票前拒绝。前端现有提交错误提示展示 human_readable_message。
- 已知题组的错误分支/互斥/题型答案不计对应问卷完成；其他合法问卷独立计算。历史孤立组继续忽略；没有题目或题组的问卷不计完成。raw_paper 直接放行与空配置行数兜底已按[整体闸门计划](../superpowers/plans/2026-11-09-questionnaire-completion-gate.md)本地移除；不清库或自动重算快照，也不一并删除身份和 legacy 路由。

---

## 七、自动补全

### `POST /autocomplete/search`（唯一候选搜索入口；本地实现，未部署）

2026-11-08 第二阶段统一接口：原 `{query, limit} → {suggestions}` 名称建议契约被替换为下面的候选搜索契约。第一阶段临时的 `/autocomplete/candidates/search` 路径已移除，无别名路由。仓库内未发现旧建议接口业务调用方；配套前端必须与后端使用同一阶段的路径及契约。

完整路径为 `/api/v1/autocomplete/search`；投票前端通过现有 API_PREFIX 转发。

```json
// Request（vote_year 可省略，默认服务配置年度）
{ "category": "character", "query": " MLS ", "vote_year": 12 }
// Response（ID 仅为格式示例）
{ "category": "character", "query": "mls", "vote_year": 12, "candidate_ids": [123] }
```

- `category` 限 `character` / `music`；CP 成员按 character 搜索，不推荐 CP 组合。
- query 原始长度最多 64 个 Unicode 码点，去首尾空白并转小写；vote_year 为正整数。非法输入返回 422。
- 搜索当年候选的名称、各别名和主作品／专辑名；各字段独立匹配，不跨字段拼接，不含 name_jp 或音乐 include。
- 支持原文、全拼、声母简拼、多音字、混输、末音节前缀及既有模糊音规则；详细规则见 [设计](../superpowers/specs/2026-11-08-pinyin-candidate-search-design.md)。
- 返回全部匹配的 **candidate ID**，升序去重，无 limit；空查询返回当年该分类全部 ID，未知年度返回空数组。
- 前端将整数 ID 转字符串，与当前候选求交；个人已选项排除、CP 可重复成员、作品／类别筛选及日期排序留在前端。空查询不发请求；等待与失败有提示，过期响应不会覆盖新查询。
- 派生拼音语料和查询结果（含空数组）各缓存 60 秒；Redis 失败直接读数据库计算，数据库失败正常报错。现有写入失效及 `scope=autocomplete` 同时清理两类缓存。绕过正常失效时，两层 TTL 叠加最多约 120 秒旧结果。
- 无数据库 schema 或数据迁移。发布需配套前后端；从第一阶段切换时两端须同步到本阶段，回滚也须使用同一阶段的配套版本。

---

## 八、爬虫

### `POST /scraper/scrape`

```typescript
// Request: { "url": "https://...", "force"?: false }
// Response: { "data": { "udid": "...", "title": "...", "ptime": "..." } }
// 缓存命中时返回 { "cached": true, "data": {...} }
```

---

## 九、Admin 管理后台

> 以下接口需要 admin 鉴权。

### 9.1 系统

| 接口 | 说明 |
|---|---|
| `GET /health` | 健康检查（公开） |
| `POST /admin/reload-config` | 热重载配置 |
| `GET /admin/discover/{service_name}` | Nacos 服务发现 |
| `GET /admin/stats` | 管理仪表盘统计 |

### 9.2 问卷管理

| 接口 | 说明 |
|---|---|
| `GET /admin/questionnaires` | 问卷列表 |
| `GET /admin/questionnaires/{qid}` | 问卷详情 |
| `POST /admin/questionnaires` | 新建问卷 |
| `PUT /admin/questionnaires/{qid}` | 编辑问卷 |
| `DELETE /admin/questionnaires/{qid}` | 删除问卷 |
| `POST /admin/question-groups` | 新建题组 |
| `PUT /admin/question-groups/{gid}` | 编辑题组 |
| `DELETE /admin/question-groups/{gid}` | 删除题组 |
| `POST /admin/questions` | 新建题目 |
| `PUT /admin/questions/{qid}` | 编辑题目 |
| `DELETE /admin/questions/{qid}` | 删除题目 |
| `POST /admin/options` | 新建选项 |
| `PUT /admin/options/{oid}` | 编辑选项 |
| `DELETE /admin/options/{oid}` | 删除选项 |
| `POST /admin/questionnaire/import` | 批量导入问卷 |

### 9.3 用户管理

| 接口 | Request / Response |
|---|---|
| `GET /admin/users` | Query: `email?`, `phone?`, `page`, `pageSize` → `{ items: User[], total }` |
| `GET /admin/users/{user_id}` | → 用户详情 + 投票提交状态 |
| `PATCH /admin/users/{user_id}/ban` | → `{ "ok": true }` |
| `PATCH /admin/users/{user_id}/unban` | → `{ "ok": true }` |

### 9.4 Candidate 管理（2026-11-10 本地实现，未部署）

候选仅维护某届次与已有角色/音乐的引用和排序；创建、更新角色/音乐基本事实请使用 voteable 业务导入。业务归档 JSON 不含 ID，不能直接作为候选清单导入。

候选管理中的「同票排序」对应 `sort_order`，用于总票数和本命数均相同时的排列。
选择器的「出场序号」在「投票对象资源」维护，对应角色本体的 `appearance_order`。

#### `GET /admin/candidates`

参数：`category=character|music`、`vote_year`（省略使用当前配置）、`q`、`page`、`page_size`。实际使用 snake_case。

响应 `{items,total}`，每条包含 `id`（候选记录 ID）、`vote_year`、`voteable_id`（投票对象 ID）、`sort_order`，以及关联对象的 `name/name_jp/type/origin/first_appearance/album`。两类 ID 不可互换。

#### `POST /admin/candidates/import`

```json
{"vote_year":12,"category":"character","format":"json","content":"[{\"voteable_id\":1,\"sort_order\":10}]","dry_run":true}
```

`format` 为 auto/json/csv；CSV 表头 `voteable_id,sort_order`。支持 UTF-8 BOM。`voteable_id` 必填，须为当前数据库该类别中存在的正整数 ID；`sort_order` 可省略，须为 PostgreSQL Integer 范围内的整数。省略/null/空白排序时，已有候选保留原值，新候选为 null。

响应保留 `ok/valid_count/imported/valid/rejected`，增加 `create_count/update_count/unchanged_count/applied`。`valid` 每行含 `line/voteable_id/name/work_name/sort_order/action`，action 为 create/update/unchanged；错误行含 line/reason，line 为数据记录序号（从 1 开始，不含 CSV 表头）。

只关联已有对象，不创建 voteable；按 `(vote_year,voteable_id)` 新增/更新，不删除清单外候选。文件内重复 ID、非法整数、缺失对象等任何错误均使整批不写入。`dry_run=true` 不写；确认请求重新校验。`imported` 为实际新增或更新数量，不含不变项；合法全不变确认仍可 `applied=true`。

管理台支持文件或粘贴、示例、可读预览；修改输入或目标后清除旧预览。只有成功写入时失效现有候选/自动补全缓存。

#### `PUT /admin/candidates/{id}`

输入 `{ "category":"character", "fields": {"voteable_id":"99","sort_order":"3"} }`。字段接口 `GET /admin/candidates/fields?category=character` 仍可使用。编辑排序留空/null清除；导入排序留空则保留，两者用途不同。

候选不存在返回 404，同届引用冲突返回 409，对象不存在或整数非法返回 422。成功返回 `{ "ok":true }`。没有新增 relink 端点。

#### `DELETE /admin/candidates/{id}`

参数 `category`；只删候选关系，不删投票对象，成功返回 `{ "ok":true }`。候选合并入口已从管理台移除；旧 merges/merge-into/unmerge API 暂保留，后续统一退出。

### 9.5 Voteable 管理 🆕（0019 起含资源配置）

#### `GET /admin/voteables`

```
Query: category=character|music（必填）, q?, page?, page_size?
```

```typescript
// Response 200:
{
  "items": [{
    "id": 48,
    "name": "博丽灵梦",
    "nameJp": "博麗　霊夢",
    "type": "old",
    "firstAppearance": "19970815",
    "appearanceOrder": null, // 仅角色
    "oldId": null,
    "workId": 1, "workName": "东方灵异传", "workType": "old",
    "imageUrl": "https://asset.lilywhite.cc/...@100px.png",  // 🆕 0019
    "aliases": ["博麗霊夢", "红白"],                          // 🆕 回填
    // category=music 时额外返回：
    "musicUrl": "https://asset.lilywhite.cc/...@10s.mp3",
    "include": ["幺乐团的历史"]
  }],
  "total": 244
}
```

> 鉴权：`/admin/*` 路由级 `require_admin`，`X-Admin-Secret` 必填且受 `ADMIN_ALLOWED_IPS` 白名单约束（fail-closed）。

#### `POST /admin/voteables/import`

批量维护角色或音乐基本资料，支持 JSON 对象数组与带表头的 CSV。
请求包含 `category=character|music`、`format=json|csv`、文本 `content`、
`dry_run`（默认 true）与可选 `vote_year`。只维护基础资料时不传届次或传 null。
管理台「投票对象资源」的批量导入入口固定使用 null，支持选择 JSON/CSV 或粘贴，
预览新增、差异、未变化、待新增关联作品及冲突，冲突未清除前禁止确认。

除名称、日文名、分类、首次登场日期、别名和旧 ID 外，导入支持：

| 字段 | 适用对象 | 含义 |
|---|---|---|
| `image_url` | 角色、音乐 | 图片或封面 URL |
| `appearance_order` | 角色 | 作品内出场序号，可传非负整数或十进制整数字符串；超出 0 至 2147483647、布尔值或小数返回 400 和行号 |
| `representative_color` | 角色 | 代表色，格式为 #RRGGBB |
| `music_url` | 音乐 | 试听 URL |
| `include` | 音乐 | 收录专辑名称列表，整体替换 |

`aliases` / `include` 接受 JSON 数组；CSV 单元格可使用 JSON 数组文本，
也可使用分号分隔名称。显式 `[]` 清空列表。
沿用批量导入规则：省略字段、null、空白字符串均不更新原值，URL 按提供值保存。
角色导入忽略 `music_url` / `include`，音乐导入忽略 `appearance_order` / `representative_color`。
旧版角色清单没有 `appearance_order` 也可直接导入。只更新出场序号时不需要指定届次或 `sort_order`。

`work` 为首次登场作品名称，查找同名作品后写入其 ID；不存在时按
`work_type` 创建（默认 others），不会更新已有作品分类。
匹配顺序为 `voteable_id`、`old_id`、名称，未匹配才新建；指定不存在的
`voteable_id` 返回冲突。预览响应中的 `create` / `update[].diff` 包含资源字段；
`dry_run=true` 不写库，实际写入后沿用现有候选读取及自动补全缓存失效逻辑。

#### `GET /admin/export/catalog`

`category=work|character|music` 为必填参数，沿用管理员鉴权。
下载完整基础清单，不受搜索、分页或届次影响；空库返回 `[]`。
响应为 UTF-8、中文可读的 JSON 对象数组，附 `Content-Disposition: attachment`。

| category | 文件名 | 字段 |
|---|---|---|
| work | works.json | name、type、image_url，含没有关联对象的作品 |
| character | characters.json | name、name_jp、type、first_appearance、aliases、old_id、image_url、work、work_type、representative_color、appearance_order |
| music | music.json | name、name_jp、type、first_appearance、aliases、old_id、image_url、work、work_type、music_url、include |

每个对象为一条记录，按名称及内部 ID 排序；列表保留为数组，空值为 null。
`work` 为首次登场作品名称，`work_type` 为作品分类；没有作品归属时两者为 null。
资源保留 URL，不下载文件本体；不包含自增 ID、created_at 或 candidate 数据。
真实云端标准资料快照及全量恢复验证见[基础资料目录](../catalog/README.md)。

管理台作品页、投票对象资源页提供“导出全部… JSON”按钮。
角色/音乐清单适配 `POST /admin/voteables/import` 的 content：选择对应 category、
format=json、vote_year=null 即可预览后导入；内部 ID 可以变化。
既有目标记录的 null/空白字段仍沿用“不更新”规则，不保证清空原值。
作品清单使用 name/type/image_url 字段，可通过 `POST /admin/works/import` 预览并批量导回。

#### 作品封面维护

`GET /admin/works` 的列表项新增 `imageUrl`（URL 或 null）。`POST /admin/works`
及 `POST /admin/works/{id}` 接受可选 `image_url`；更新请求省略时保留原值，
传显式 null/空字符串清除封面。作品管理页面支持查看和编辑封面地址。

#### `POST /admin/works/import`

作品批量维护入口，复用管理员鉴权。作品页“批量导入”支持选择文件或粘贴文本，
导入前预览新增、分类和封面更新、跳过及错误；修改内容后需重新预览。

```json
{
  "format": "auto",
  "content": "[{\"name\":\"东方红魔乡\",\"type\":\"new\"}]",
  "dry_run": true
}
```

- format 可为 auto（默认）、json、csv；JSON 须为对象数组，CSV 须包含 name/type 表头。
- name/type 均为必填字符串，去除首尾空白；name 不超过255字符，type 为 old/new/CD/book/others。
- 可选 `image_url`：HTTP(S) URL（最长 2048 字符，无认证信息）；省略保留原值，显式 null 或空字符串清空。
- 按完整名称匹配：不存在则新增，同名作品仅在分类或封面有变化时更新现有行，保留 ID 和关联。
- 文件内重复名称、空名称、非法分类或文件格式错误均记录错误；任何错误都使整批不写入。
- dry_run 默认 true，不写库；false 且无错误时一次提交，只在有实际新增/更新后刷新既有读取缓存。
- 未列出的作品保留，不支持通过改文件名称批量改名；改名继续使用已有编辑入口。
- JSON [] 或仅有完整 CSV 表头表示空清单，不删除任何记录。额外字段忽略。

```json
{
  "create": [{"name": "东方红魔乡", "type": "new", "image_url": null}],
  "update": [{"name": "某作品", "previous_type": "others", "type": "book", "previous_image_url": null, "image_url": null}],
  "unchanged": [{"name": "另一作品", "type": "CD", "image_url": null}],
  "errors": [],
  "applied": false
}
```

响应为检查/执行报告，行错误时也返回 HTTP 200，applied=false；调用方须检查 errors/applied。
errors 项为 `{row, reason}`，row 是从1开始的记录序号，文件级错误为0。
只在无错误且实际请求 dry_run=false 时 applied=true。
恢复业务资料时先导入 works.json，再导入角色和音乐清单；内部 ID 可重新分配。

#### `POST /admin/voteables/{id}`

```typescript
// Request: 改 work 归属
{ "category": "character" | "music", "work_id": 1 | null }
// work_id=null 清空；work 不存在 → 409；voteable 不存在 → 404
// Response 200: { "ok": true }
```

#### `PUT /admin/voteables/{id}/resources` 🆕

部分更新：**只改请求里显式出现的字段**；空串 → 清空为 `NULL` / `[]`；
URL 仅允许 `http(s)` 且 ≤ 2048；character 忽略 `music_url` / `include`。角色可提供 `representative_color`（#RRGGBB，自动转大写；null 或空串清空；非法值返回 422 INVALID_REPRESENTATIVE_COLOR），音乐忽略该字段。角色目录导入/导出也支持 `representative_color`；批量导入沿用空列不覆盖原值的约定。

单条编辑中，角色的 `appearance_order` 仅接受 JSON 整数（0 至 2147483647）或 null。
省略保留原值，显式 null 清空，非法值返回 422。管理台「投票对象资源」中的出场序号留空时发送 null。

```typescript
// Request:
{
  "category": "character" | "music",
  "image_url"?: "https://..." | "",       // 角色立绘 / 曲目封面
  "representative_color"?: "#B83D42" | null, // character 专属
  "appearance_order"?: number | null,       // character 专属
  "music_url"?: "https://..." | "",       // music 专属：试听
  "include"?: ["专辑A", "专辑B"],          // music 专属：收录专辑（整体替换）
  "aliases"?: ["别名1", "别名2"]           // 整体替换（管理台编辑全量列表）
}
// Response 200: { "ok": true }
// 非法 URL → 422 INVALID_URL:{field}；不存在 → 404 NOT_FOUND
```

### 9.6 计票

#### `POST /admin/compute-results`

查询参数 `vote_year` 默认当前届。非当前届没有独立的时间窗口，返回 422 `VOTE_YEAR_WINDOW_UNAVAILABLE`；
角色或音乐任一部门没有有效候选时返回 500 `WHITELIST_EMPTY`，不发布新快照。成功响应增加 `computed_disposition_revision`，表示计算开始时读取的本届处置版本。

#### `GET /admin/ranking/preview`

```
Query: category?, vote_year?
→ 排名列表（前 N 条预览）
```

#### `POST /admin/finalize-ranking`

查询参数：`vote_year`（默认当前届）、`overwrite`（默认 false）。成功返回
`{"vote_year": 12, "saved": 150}`。该届已存在归档时默认 409 `RANKING_ALREADY_FINALIZED`；
更正须显式 `overwrite=true`，使用整届同一份快照。缺少完整计票快照（含快照版本及处置版本）或角色／音乐任一部门无归档行（含零票候选）时返回 503 `RESULT_NOT_COMPUTED`。处置版本已变化返回 409 `RESULT_SNAPSHOT_STALE`，即使 `overwrite=true` 也须先重算。

### 9.7 安全监控

| 接口 | 说明 |
|---|---|
| `GET /admin/monitor/overview` | 概览统计 |
| `GET /admin/monitor/groups` | 行为聚类 |
| `GET /admin/monitor/groups/{kind}/{key}/members` | 聚类成员 |
| `GET /admin/monitor/suspects` | 可疑用户列表 |
| `GET /admin/monitor/votes` | 投票记录 |
| `GET /admin/monitor/account/{vote_id}` | 用户详情 |
| `PATCH /admin/monitor/account/{vote_id}/review` | 保存按届复核，不改变统计资格 |
| `PATCH /admin/monitor/account/{vote_id}/exclusion` | 设置或恢复本届统计资格 |
| `GET /admin/monitor/audit-logs` | 只读处置审计流水 |
| `GET /admin/monitor/snapshot-status` | 查询指定届次的处置与快照同步状态 |

阶段 2 只增加字段和查询维度，[监控口径与隐私边界](../security/telemetry-and-risk-control-audit.md#44-管理端复核口径)如下：

- `overview` 新增 `questionnaire_participants` 和 `questionnaire_events`（accepted、idempotent_noop、rejected、failed 四项次数）。原有 `category_totals` 和 `submissions_by_day` 保持四类原票口径。
- `groups?kind=ip_prefix` 及成员查询支持 IPv4 /24、IPv6 /64。路径中的 CIDR 按完整字符串 URL 编码，例如 `/admin/monitor/groups/ip_prefix/192.0.2.0%2F24/members`。
- 账号详情新增 `register_date`、`register_ip_prefix`、`register_device_id`、`register_to_vote_ip_match`、`register_to_questionnaire_ip_match`（匹配结果可为 null）。`security_events` 按时间倒序，查询参数 `event_page` 从 1 起，`event_page_size` 默认 30、最大 100，响应带分页参数、`event_total`、`rejected_count`、`failed_count`。事件包括类型、来源、结果、原因码、网段、与注册 IP 的关系、设备、UA 类别、耗时、业务类别及批次。`questionnaire_batches` 返回最近 20 批，`questionnaire_batch_total` 返回全部批次数。
- 可疑用户列表按当届原票和安全事件聚合。按风险分数降序、同分按账号 ID 升序分页，`truncated` 字段保留兼容。内容雷同检测尚未启用。

#### 按届处置与审计

以下接口均使用已有管理员鉴权。客户端不能指定操作者，现阶段流水统一为 `shared / legacy-admin`。

- 账号详情可传 `vote_year`，默认当前届。响应增加 `vote_year` 和 `exclusion`（`excluded`、`reason_code`、`note`、`updated_at`、`actor_id`）。`review` 也只返回该届记录。复核请求体为 `{vote_year?, status?, note?}`，省略届次时使用当前届。排除请求体为 `{vote_year?, excluded: boolean, reason_code?: string, note?: string}`，理由码最长 64 字符，账号不存在返回 404。两个写接口均返回 `{ok, detail}`。
- `audit-logs` 支持按 `vote_year`、`target_type`、`target_id`、`action`、`user_id` 组合过滤，`page` 从 1 起、`page_size` 默认 50、最高 200，返回 `{items,total,page,page_size}`。全局封禁届次为 null。用户、复核、排除、问卷以账号为目标 ID，答卷批次见状态的 attempt；原票和提名以行号为目标 ID，可用 user_id 跨对象查询。每项包含时间、请求标识、操作主体、动作、届次、目标、变更前后状态、原因码和备注。
- `snapshot-status?vote_year=12` 默认当前届，返回 `{vote_year,status,current_revision,published_revision,last_disposition_at}`。`status` 为 `synced` / `stale` / `unknown`；发布版本及最近处置时间可空。`overview.snapshot` 也返回当前届状态，独立于概览计数缓存实时读取。
- 处置不会自动重算或改写正式归档。已发布的 timeline 缺少处置版本或版本不一致时，高级搜索未缓存查询返回 `ADVANCED_SEARCH_BUSY`。详见[统计资格和快照约束](../security/telemetry-and-risk-control-audit.md#53-计票与快照版本)。

### 9.8 其他 Admin 功能

| 接口 | 说明 |
|---|---|
| `GET /admin/nominations` | 同人提名审核列表；`scope=current/history/legacy`，默认 current、pending；返回 `current_vote_year` 及每项的届次、槽位、提名理由和审核状态 |
| `PATCH /admin/nominations/{id}/approve` | 通过提名 |
| `PATCH /admin/nominations/{id}/reject` | 拒绝提名 |

管理端默认审核本届仍占槽位的作品。历史范围包含撤下记录和往届记录；待核对范围包含无法归届的旧记录，二者只读。对已经撤下、跨届或未归届的记录调用审核接口返回 404。公开列表按本届已通过的有效槽位统计提名人数，未解析出 UDID 的作品按链接分别汇总。
| `GET /admin/activity-logs` | 活动日志 |
| `GET /admin/export/votes` | 导出投票 CSV |
| `POST /admin/sync/start` | 触发 MongoDB 同步 |
| `GET /admin/sync/status` | 同步状态 |
| `GET /admin/sync/history` | 同步历史 |
| `POST /admin/sync/cancel` | 取消同步 |
| `POST /admin/sync/retry/{run_id}` | 重试同步 |
| `GET /admin/cache/stats` | 🆕 各 scope 当前缓存键数量（管理台「缓存」卡片） |
| `POST /admin/cache/flush` | 🆕 手动失效缓存，body `{"scope": "all"\|"vote_objects"\|"questionnaire"\|"autocomplete"\|"nominations"}`；返回 `{ok, scope, deleted, total}`；未知 scope → 422 |

### 9.9 缓存策略 🆕

全局公共读接口在 Redis 缓存，写入即失效 + TTL 兜底：

| 数据 | 键 | TTL | 写入失效触发 |
|---|---|---|---|
| 角色列表/详情 | `vote_objects:{year}:characters:v4` / `vote_objects:detail:character:{id}:v3` | 600s | work CRUD、voteable 导入/改归属/改资源（含出场序号）、候选导入/改/删/合并 |
| 音乐列表/详情 | `vote_objects:{year}:music:v2` / `vote_objects:detail:music:{id}` | 600s | 同上 |
| 问卷结构 | `questionnaire:structure:{year}` | 1800s | 问卷/题组/问题/选项 CRUD、整树导入 |
| 拼音候选语料／结果 | `autocomplete:pinyin:v1:{year}:{category}:corpus` / `...:q:{sha256(query)}` | 各 60s | 与自动补全共用失效前缀 |
| 已通过提名 | `nominations:approved:{year}:{page}:{size}` | 60s | 提名 approve/reject、选民更改或撤下已批准作品 |

- 失效用 `SCAN` 前缀删除（非 `KEYS`）；管理台可用 `POST /admin/cache/flush` 手动强刷。
- **不缓存**：带 `vote_token`/用户身份的读接口（`/submit/get-*`、`/voting-status/`、`/user/me` 等）。
- 结果页榜单是计票产物（`result:*`，由 `POST /admin/compute-results` 重建），不纳入手动刷缓存。

---

## 十、改动标记

| 标记 | 含义 |
|---|---|
| 🆕 | 本次新增接口 |
| 🚧 | 本次改动接口（request/response 有变化） |
| 无标记 | 本次不改动 |

| 接口 | 标记 | 改动内容 |
|---|---|---|
| `GET /vote-objects/characters` | 🚧 | response 新增 `aliasMap`、`candidateId`、字段 camelCase |
| `GET /vote-objects/music` | 🚧 | 同上 |
| `GET /vote-objects/{category}/{id}` | 🚧 | 字段 camelCase；0019 增 `imageUrl`/`aliases`（音乐含 `musicUrl`/`include`） |
| `PUT /admin/voteables/{id}/resources` | 🆕 0019 | 资源类字段编辑 |
| `GET /admin/cache/stats`、`POST /admin/cache/flush` | 🆕 | 缓存计数/手动失效 |
| `POST /admin/candidates/import` | 已实现（本地） | 引用既有对象、整批校验、可读预览；见 §9.4 |
| `GET /admin/candidates` | 已实现（本地） | 补齐 voteable_id、sort_order；snake_case |
| `PUT /admin/candidates/{id}` | 已实现（本地） | 编辑对象引用和排序，无独立 relink API |
| `GET /admin/voteables` | 🆕 | |
| `POST /admin/voteables/{id}` | 🆕 | |
| `GET /admin/candidates/fields` | 保留 | 推导候选引用和排序字段 |
| `GET /admin/candidates/merges` | 🚧 废弃 | |
| `POST /admin/candidates/{id}/merge-into/{target}` | 🚧 废弃 | |
| `POST /admin/candidates/{id}/unmerge` | 🚧 废弃 | |
| 其余所有接口 | 不改 | |
