# FDE 平台代码整理与正式产品上线就绪度审计报告

> 审计日期：2026-12-21  
> 适用分支：`fde-release` (`main`)

---

## 一、本次已执行的代码库清理与去冗余记录

通过全量 9 大服务入口（`main`、`product_server`、`product_runtime`、`feishu_service`、`resident_gateway`、`container_worker`、`container_supervisor`、`container_broker`、`v2_worker`）传递依赖可达性分析与全局引用检索，已安全清理以下无用/冗余资产：

1. **删除 16 个零引用历史原型模块**（早期 P5/P6 静态发布原型代码，控制面模块从 61 个精简至 45 个）：
   - `services/control-plane/app/delivery_evidence.py`
   - `services/control-plane/app/delivery_policy.py`
   - `services/control-plane/app/generated_runtime.py`
   - `services/control-plane/app/generic_artifact.py`
   - `services/control-plane/app/generic_delivery.py`
   - `services/control-plane/app/merged_review.py`
   - `services/control-plane/app/release_artifact.py`
   - `services/control-plane/app/release_gate.py`
   - `services/control-plane/app/release_transaction.py`
   - `services/control-plane/app/review_evidence.py`
   - `services/control-plane/app/runtime_archive.py`
   - `services/control-plane/app/static_release.py`
   - `services/control-plane/app/static_release_operator.py`
   - `services/control-plane/app/static_release_readiness.py`
   - `services/control-plane/app/static_staging_bootstrap.py`
2. **删除 1 个无引用探针脚本**：`services/control-plane/resident_stream_probe.py`（并从 `docker/Dockerfile.runtime` 移除多余的 `COPY` 指令）。
3. **清理 7 个误提交的 Go 单元测试临时产物**：`services/feishu-bridge/core/test_ws_*.json`，并加入 `.gitignore` 防止复发。
4. **清除代码库中的个人隐私 ID 与内网测试 IP**：
   - `product_console.py`：`SystemSettingsModel` 去除硬编码个人 `feishu_app_id`、`feishu_allowed_chats`、`feishu_allowed_users`、`192.168.22.179` 与第三方中转地址；旧版调试接口中的 `pwl@192.168.31.129` 与 `192.168.31.1` 全部改为环境变量驱动。
   - `console.html`：替换全部 `pwl` 与 `192.168.22.179` 输入框占位示例为通用示例。
5. **说明保留项（非冗余，切勿误删）**：
   - `services/control-plane/app/static/{index.html,app.js,app.css}`：仍由 `fde-api` (`app/main.py`) 服务挂载，用于 v1 API 兼容。
   - `services/control-plane/bin/docker-cli`：离线/内网构建 `Dockerfile.runtime` 时供无网沙盒调度使用。

---

## 二、本次已直接补齐的正式上线必备能力

| 类别 | 发现的缺口 | 已补充实现 |
| :--- | :--- | :--- |
| **数据库升级修复** | `product_runtime.py` 的增量升级列表漏了 `015_v2_durable_worker_queue.sql`，老库升级时执行 `product_grants.sql` 会直接报错 | 已将 `015_v2_durable_worker_queue.sql` 加入增量升级列表，确保新装与升级均 100% 幂等 |
| **可复现镜像构建** | `Dockerfile.runtime` 缺 `nodejs`，且仓库缺 `fde-v2-sandbox` 镜像定义，新机器从 Git 构建会缺失前端真 JS 校验 | 更新 `docker/Dockerfile.runtime` 内置 `nodejs`；新增 `docker/Dockerfile.sandbox`、更新 `docker-compose.yml`、`.env.example`、`scripts/install.sh`、`scripts/install.ps1` 与 `.github/workflows/release-images.yml` |
| **安全加固** | 登录接口无暴力破解限流；缺少 `Referrer-Policy` / `Permissions-Policy` 安全头 | `product_server.py` 新增滑动窗口防爆破限流（5 分钟连续失败 8 次触发 429 冷却）；补齐安全响应头 |
| **账号生命周期闭环** | 独立 QA/PM/Operator 账号只能停用，不支持永久删除 | 新增 `console_auth.delete_console_user`、`DELETE /api/product/users/{user_id}` 及总控台删除确认交互 |
| **可观测性与就绪探针** | 仅有不查数据库的 `/health`，K8s/Nginx 无法探测数据库就绪状态 | 新增 `/healthz` 与 `/readyz` 数据库实连通就绪探针；新增 `scripts/check-health.sh` 一键全栈巡检 |
| **数据留存与灾备脚本** | 缺少数据库定时备份/恢复工具；`v2_worker_jobs` 历史表会无限增长 | 新增 `scripts/backup-db.sh`（gzip + SHA256 + 14 份滚动保留）与 `scripts/restore-db.sh`；`v2_worker` 每 6 小时自动清理 30 天前历史作业 |
| **自动化 CI 测试** | `.github/workflows` 只有镜像发布流水线，缺少每次提交的自动验证 | 新增 `.github/workflows/ci.yml`（Python 编译 + 单元测试 + JS `node --check` + 零原生弹窗检查 + Go 测试 + Compose 校验）与 `services/control-plane/tests/test_v2_quality_guards.py` |

---

## 三、正式商业/企业生产上线前仍需外部基础设施配合的清单

以下属于**运维基础设施与企业合规层**事项，需结合实际生产机房/云环境配置：

1. **HTTPS / TLS 反向代理（强推荐）**
   - FDE 控制台默认通过 HTTP 暴露（内网测试用）；正式上线需在前面挂载 **Nginx / Caddy / 云 LB** 终止 TLS 1.2/1.3 证书，并将 `.env` 中的 `FDE_CONSOLE_PUBLIC_ORIGIN` 改为 `https://fde.your-company.com`（代码已自动检测 `https` 并为 Session Cookie 启用 `Secure` 属性）。
   - 若前端走反代，请将 `FDE_BIND_HOST=127.0.0.1`，禁止把 18095/18090 端口直接暴露公网。
2. **定时异地备份（Cron + 对象存储）**
   - 在宿主机配置 `crontab` 每日凌晨调用 `./scripts/backup-db.sh`，并将 `backups/*.sql.gz` 与 `.sha256` 同步至异地 OSS/S3/NAS，同时备份 Docker 命名卷 `setup` 与 `db-secrets`（丢失签名密钥会导致既有加密配置无法解密）。
3. **日志轮转与集中监控告警**
   - 在 Docker daemon 或 `docker-compose.yml` 中配置 `json-file` 日志轮转（`max-size: 50m`, `max-file: 5`），避免长期运行撑爆磁盘；接入 Prometheus / 飞书告警监控 `/readyz` 与 `fde-v2-worker` 队列积压。
4. **LLM 成本与并发配额治理（中长期演进）**
   - 当前已记录全链路步骤耗时；后续如需多团队规模化使用，可在数据库增加每次模型调用的 `prompt_tokens` / `completion_tokens` 计量与按业务项目配额上限。
5. **企业 SSO / 细粒度 RBAC（按需扩展）**
   - 当前已支持「管理员 + GitLab OAuth 成员 + 独立 QA/PM/Operator 账号（按业务项目隔离）」三层权限；若企业要求接入飞书 SSO / OIDC / LDAP 统一登录，可在 `product_server.py` 扩展 OIDC 回调入口。
6. **大文件模块拆分（中长期可维护性）**
   - `requirement_engine.py`（~6800 行）与 `console.js`（~5400 行）当前功能内聚但单文件偏大；产品稳定后建议按领域拆分为 `engine_planner.py` / `engine_coder.py` / `engine_merge.py` / `engine_audit.py` 及前端模块化 ES Modules，以提升多人协作开发效率。
