# 生产环境必配清单（高层总览）

> 更新日期：2026-12-01。
> 定位：一页看全生产上线必须配置与核对的全部项目，按**存放位置**分层，避免漏配或放错位置。
> 配套操作步骤见 [切流与回退手册](cutover-runbook.md) 与 [Nacos 配置指南](../nacos-config-center.md)。

---

## 一、宿主机密钥文件 / Docker Secrets（绝不入 git、不入 `.env`、不入 Nacos）

| 项目 | 位置 / 环境变量 | 要求与说明 |
| --- | --- | --- |
| **统一 PII 加密主密钥（DEK）** | `/run/secrets/pii_dek`（`PII_DEK_PATH`） | 32 字节随机值 Base64；宿主文件权限 `0400`、属主匹配容器 UID 1000。同时保护 `user`、`user_identity` 与 `activity_log`（`0024`）的全部加密 PII；缺失时服务**拒绝启动**。多节点/备机房必须共享同一把 DEK（核对启动日志 `PII DEK loaded: fp=...` 指纹一致）。 |
| **数据库密码** | `POSTGRES_PASSWORD` / `POSTGRES_PASSWORD_FILE` | 高强度随机口令，指向生产库 `prod_db`（不得复用测试库口令）。 |
| **JWT 签名密钥** | `JWT_SECRET_KEY` / `JWT_SECRET_KEY_FILE` | ≥ 32 字节随机值（HS256 时不足 32 字符启动打 `SECURITY WARNING`）；切勿与测试环境共用。 |
| **管理端密钥** | `ADMIN_SECRET` | ≥ 32 字节随机值（严禁沿用测试弱值）；与 `ADMIN_ALLOWED_IPS` 配合保护 `/api/v1/admin/*`。 |

---

## 二、容器 `.env` 与基础设施隔离（部署机 Compose / 运维侧）

| 项目 | 要求与说明 |
| --- | --- |
| **运行环境** | `APP_ENVIRONMENT=production`（默认），测试部署写入 `test`，生产部署写入 `production`，Compose 透传到容器；该启动环境标记不由 Nacos 覆盖。 |
| **后端监听端口隔离** | 宿主机 `18000` 仅绑定 `127.0.0.1` 或受控内网，公网流量只能经宿主 HTTPS 网关（TLS + HSTS）反代进入，禁止绕过 Nginx 明文直连 `:18000`。 |
| **Redis 加固** | 启用 `requirepass` / ACL，不对外暴露端口，仅 `thvote-net` 内网可达。 |
| **Nacos / R-Nacos 加固** | 保持鉴权开启、关闭无鉴权控制台；优先 TLS/内网隔离；**确认历史外泄过的测试 Nacos 口令已轮换**。 |
| **网关真实 IP 传递** | Nginx / Cloudflare 覆盖写入可信 `X-Real-IP` / `X-Forwarded-For`，并与下方 `TRUSTED_PROXY_IPS` 精确一致（否则限流把所有用户归入同一 IP 桶）。 |

---

## 三、Nacos 业务与安全配置（`thvote_be` / `DEFAULT_GROUP`）

> 提醒：改动 Nacos 配置后，受 `lru_cache` 单例限制（见 [Nacos 热更新限制](../../architecture/nacos-hot-reload-limits.md)），**必须重启后端容器**才能完整生效。

### 1. 投票窗口与资格
| 键名 | 生产要求 | 说明 |
| --- | --- | --- |
| `VOTE_YEAR` | 当前正式届次（如 `12`） | 与前端届次常量保持一致 |
| `VOTE_START_ISO` / `VOTE_END_ISO` | 真实正式开票与截止时间（带时区） | 与前端倒计时同步 |
| `VOTE_ELIGIBLE_PROVIDERS` | 按本届产品规则（如 `["phone"]` 或 `["email","phone"]`） | 控制可签发 `vote_token` 的已验证身份类型 |
| `REREGISTER_COOLDOWN_SECONDS` | 默认 `86400`（24 小时） | 删号后同身份（盲索引）重注册冷却秒数；`0` 关闭 |

### 2. 人机验证（默认开启，缺凭据拒绝启动）
| 键名 | 生产要求 | 说明 |
| --- | --- | --- |
| `ALIYUN_CAPTCHA_ENABLED` | **`true`**（默认） | 生产关闭时拒绝启动；显式声明非生产环境才可设为 `false` |
| `ALIYUN_CAPTCHA_FAIL_MODE` | **`closed`**（默认） | 阿里云异常时拒绝发码；生产不允许 `open`，不安全的配置重载也会被拒绝 |
| `ALIYUN_CAPTCHA_ACCESS_KEY_ID` / `SECRET` | 正式阿里云公用账号 RAM AK | **开启状态下缺失任意一项将直接阻止容器启动**（见 [验证码接入手册](../captcha-onboarding.md)） |
| `ALIYUN_CAPTCHA_SCENE_ID_SEND_CODE` | 正式发码场景 ID | 同上，缺失拒绝启动 |

### 3. 短信与邮件发码
| 键名 | 生产要求 | 说明 |
| --- | --- | --- |
| `SEND_CODE_DAILY_CONTACT_LIMIT` | 默认 10 | 单个规范化手机号或邮箱在北京时间自然日内可发送的次数，正整数；重发冷却固定为 120 秒。 |
| `ALIYUN_PNVS_INTERVAL` | 默认 120 秒 | 阿里云短信服务重发间隔；应用侧仍统一执行 120 秒冷却。 |
| `SMS_DAILY_SEND_WARNING_THRESHOLD` | 按预算设定，默认 50000 | 北京时间自然日内全站短信发送尝试量告警阈值；达到阈值记录一次 WARNING，不停止发送；0 关闭告警。 |
| `EMAIL_DAILY_SEND_WARNING_THRESHOLD` | 按预算设定，默认 50000 | 同上，独立统计邮件发送量。 |
| `ALIYUN_PNVS_*` | 正式短信签名、模板、RAM AK | 详见 [登录配置清单](../login-config-checklist.md) |
| `ALIYUN_DM_*` | 正式发信域名、SMTP 账号与口令 | 同上 |

发送量告警事件为 `verification_send_daily_threshold`，包含渠道、日期、累计尝试量和阈值，不含联系方式。
运维按供应商实际计费单价和日预算换算各渠道的发送量阈值，并将该日志事件纳入值班通知；应用不因全站预算告警暂停认证。

### 4. 访问面与防刷护栏
| 键名 | 生产要求 | 说明 |
| --- | --- | --- |
| `EXPOSE_API_DOCS` | **`false`**（默认） | 关闭 `/docs`、`/redoc`、`/openapi.json` 与 GraphiQL IDE |
| `ADMIN_ALLOWED_IPS` | **非空**运维出口 IP / CIDR 列表 | 为空则启动打 `SECURITY WARNING` 并放行任意 IP（仍需密钥） |
| `TRUSTED_PROXY_IPS` | 网关/反代真实来源 IP / CIDR | 不配则限流和审计 IP 退化为反代容器 IP |
| `CORS_ALLOWED_ORIGINS` | 显式正式前端域名数组（不含 `*`） | 含 `*` 时启动打 `SECURITY WARNING` |
| `REQUIRE_BROWSER_ORIGIN` | `true` | 对变更类接口要求带浏览器 `Origin`/`Referer` 头，拦裸脚本 |

### 5. 二创提名、结果与 SSO（按启用情况）
| 键名 | 生产要求 | 说明 |
| --- | --- | --- |
| `NOMINATION_START_ISO` / `END_ISO` | 正式提名时间窗口 | 未配则提名返回 503 |
| `WORK_ELIGIBLE_START_ISO` / `END_ISO` | 允许提名的作品发布时间范围 | 按本届规则配置 |
| `DOJIN_DOMAIN_ALLOWLIST` | 允许的站点域名白名单 | 留空会放行任意可解析域名 |
| `GENDER_QUESTION_CODE` / 选项 code | 与云端正式问卷 V3 code 对齐 | 核对无旧届次硬编码覆盖 |
| `QQ_APP_*` / `THBWIKI_CLIENT_*` / `SSO_CALLBACK_BASE_URL` | 如启用 SSO 绑定则配齐 | 同步核对供应商后台登记的回调地址 |

---

## 四、上线前 5 步快速验收清单

- [ ] **数据库迁移**：已执行 `alembic upgrade head`，`alembic current` 处于最新单 head（当前为 **`0024`**，`activity_log` PII 列已放宽为 `TEXT`）。
- [ ] **启动日志零高危告警**：查看后端容器启动日志，确认已打印 `PII DEK loaded: fp=...`，且**没有任何 `SECURITY WARNING`**。
- [ ] **敏感入口已关闭**：公网访问 `/docs`、`/openapi.json`、`/admin-ui-legacy/` 均返回 `404`。
- [ ] **管理面与限流有效**：非白名单 IP 调 `/api/v1/admin/*` 返回 `403`；用两条不同外网验证发码限流记录的是真实客户端 IP（而非反代 IP）。
- [ ] **历史与备份确认**：已核对生产库 PITR 可恢复时间窗口，且测试机历史泄露的旧 Nacos 口令已轮换。
