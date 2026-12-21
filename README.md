# FDE · Feishu-Driven Engineering

**面向研发团队的单机全容器化 AI 协同工程平台：飞书群内提报缺陷 → AI 隔离容器生成修复 → 独立无网络容器测试与加密签名 → 自动提交唯一 GitLab Draft MR → 人工审核合入 → Jenkins 受控审批发布，全链路留痕可审计。**

> 📘 **详细图文配置手册**（逐个输入框作用 + GitLab/Jenkins/飞书/大模型参数获取路径 + 实机标注截图）：请参阅 [docs/OPERATION_MANUAL.md](docs/OPERATION_MANUAL.md)

---

## 核心特性

- **单机全 Docker 一键部署**：不需要多台服务器，不需要在宿主机安装 Python、Go 或 PostgreSQL；一行命令完成源码构建、密钥初始化、空白 PostgreSQL 建库迁移并拉起全部容器。
- **飞书企业风全网页化管理后台**：内置离线零 CDN 的飞书风格管理台（`18095` 端口），包含独立登录页与在线改密、5 步上线引导清单、任务分栏/看板视图、彩色语法高亮 Git Diff、**GitLab OAuth 真实身份直连审核与合入 MR**、以及可视化飞书群/成员白名单与 SSH 公钥管理，彻底告别手写 JSON 配置。
- **企业级安全与角色隔离**：
  - 数据库按 `control / console / feishu / gateway / broker` 拆分 5 个最小权限角色；
  - 自动生成 3 把互不重复的 Ed25519 SSH 部署密钥（**Worker 只读**、**Supervisor 只读**、**Broker 草稿分支写入**）；
  - 候选代码必须在无网络、只读根目录的隔离容器通过测试并获得 Supervisor 签名，Broker 才会推送分支并创建 Draft MR；正式合入与测试环境发布始终保留人工门禁。
- **灵活对接现有基础设施**：支持直接对接公司已有的 GitLab 与 Jenkins，也支持通过 `--profile platform` 在全新空白机器上连带 GitLab 与 Jenkins 一键拉起。

---

## 系统架构

```mermaid
flowchart LR
  U[飞书群成员 @机器人] <--> FB[fde-feishu-bridge<br/>Go 飞书长连接容器]
  FB -->|HMAC 签名转发| FI[fde-feishu-intake<br/>去重与身份鉴权]
  FI --> DB[(PostgreSQL 17<br/>P3 事实库与审计账本)]
  WEB[Web 产品总控台 :18095<br/>P3 管理后台 :18090] <--> DB
  GW[fde-resident-gateway] <--> DB
  W[fde-resident-worker<br/>AI 修复调度] <--> GW
  W --> SUP[fde-resident-supervisor<br/>无网络隔离测试与签名]
  SUP --> BRK[fde-resident-broker<br/>唯一 Draft MR 发布]
  BRK --> GL[GitLab 仓库与 MR]
  GL -->|人工审核合入| JK[Jenkins 构建与发布审批]
  P7[fde-p7-knowledge :18107<br/>权限级产品知识问答] <--> GL
```

---

## 环境要求

- **操作系统**：Linux（推荐 Ubuntu 22.04 / 24.04）或 Windows（Docker Desktop）
- **依赖软件**：Docker Engine 24+ 与 Docker Compose v2
- **推荐资源**：
  - 对接已有 GitLab / Jenkins：4 核 CPU / 8 GB 内存 / 30 GB 硬盘
  - 连带内置 GitLab / Jenkins（`--profile platform`）：8 核 CPU / 16 GB 内存 / 60 GB 硬盘

---

## 快速开始（场景 A：对接公司已有的 GitLab 与 Jenkins）

### 第 1 步：获取代码并配置对外访问地址

```bash
git clone https://github.com/PWLamazing/fde-platform.git
cd fde-platform
cp .env.example .env
```

编辑 `.env`，将 `<YOUR_SERVER_IP>` 替换为当前服务器的真实 IP（例如 `192.168.1.100`）：

```env
FDE_BIND_HOST=0.0.0.0
FDE_CONSOLE_PUBLIC_ORIGIN=http://<YOUR_SERVER_IP>:18095
FDE_P3_PUBLIC_ORIGIN=http://<YOUR_SERVER_IP>:18090
FDE_GITLAB_PUBLIC_URL=http://<YOUR_GITLAB_HOST>:8081
```

### 第 2 步：一键构建、建库并启动全部容器

- **Linux**：
  ```bash
  chmod +x scripts/install.sh
  ./scripts/install.sh --start --with-feishu
  ```
- **Windows (PowerShell 7)**：
  ```powershell
  pwsh -File .\scripts\install.ps1 -WithFeishu
  ```

> 脚本会自动执行：`fde-setup`（生成加密密钥与 3 把隔离 SSH 密钥）→ 启动 `fde-db` → `fde-schema`（创建隔离数据库角色与全部表结构）→ 启动全部核心容器并等待 `healthy`。
> 如服务器开启了防火墙（如 Ubuntu `ufw`），请放行 `18095` 和 `18090` 端口。

### 第 3 步：获取管理员初始密码并登录 Web 总控台

```bash
docker compose exec fde-product-console cat /etc/fde/setup/admin-password
```

在浏览器打开 **`http://<YOUR_SERVER_IP>:18095/`**：
- **用户名**：`admin`
- **密码**：上面命令输出的初始管理员密码

### 第 4 步：在网页后台填写差异化环境参数

进入 Web 总控台 **「7. 系统全局与环境配置中心」**，填写当前环境参数并保存：

1. **GitLab 连接与 OAuth 审核身份**：
   - 填写已有 GitLab 的外部地址、内部通信地址与具备只读权限的 API Token；
   - 在已有 GitLab 中创建一个 OAuth Application，回调地址填写 `http://<YOUR_SERVER_IP>:18095/api/product/gitlab/oauth/callback`（勾选 `api`、`read_user`，支持在任务与 Diff 页以本人真实 GitLab 身份直接评论/批准/合入 MR），将 Client ID 与 Secret 填入网页。
2. **Jenkins 连接**：填写已有 Jenkins 地址、审批人账号与 API Token。
3. **飞书机器人**：填写飞书应用 `App ID`、`App Secret`、白名单群 ID（`oc_...`）与白名单用户 ID（`ou_...`），并在飞书运行配置中开启收件。
4. **大模型接口**：填写 HTTPS 的 API Base URL、模型名与 API Key。

点击 **“保存系统全局配置”** 后，后台会自动校验并将配置按最小权限投影写入各容器独立配置卷：
- 飞书桥接容器 `fde-feishu-bridge` 会在 **3 秒内自动热生效**；
- 执行以下命令让其余后端容器加载最新配置：
  ```bash
  docker compose restart fde-api fde-feishu-intake fde-v2-worker fde-resident-gateway fde-resident-worker fde-resident-supervisor fde-resident-broker fde-p7-knowledge
  ```

### 第 5 步：配置 GitLab 部署公钥并登记业务项目

1. 在 Web 总控台配置页右侧，直接复制自动生成的 **3 把角色隔离 SSH 公钥**，到 GitLab 目标项目的「设置 → 仓库 → 部署密钥」分别登记：
   - `worker_git_identity`：**只读**
   - `supervisor_git_identity`：**只读**
   - `broker_git_identity`：**允许写入**（仅对开启自动提 Draft MR 的项目登记）
2. 进入 Web 总控台 **「4. 新项目可视化接入向导」**，填入目标 GitLab 项目的 ID、仓库路径、保护分支、测试命令、负责人和审核人完成登记，并完成飞书群/用户与 GitLab 账号绑定。

---

## 进阶部署方式

### 场景 B：全新空白机器连带 GitLab 与 Jenkins 一键拉起

如果目标机器还没有 GitLab 和 Jenkins，启动时追加 `--with-platform`（Windows 为 `-WithPlatform`）：

```bash
./scripts/install.sh --start --with-feishu --with-platform
```

启动后将同时开放内置 GitLab（默认 `:18081`）与 Jenkins（默认 `:18088`）。

### 场景 C：使用预构建 Docker 镜像（免本地编译，秒级启动）

本仓库内置 [.github/workflows/release-images.yml](.github/workflows/release-images.yml)，推送版本标签（如 `git tag v1.0.0 && git push origin v1.0.0`）时会自动构建并发布镜像到 GitHub Container Registry（GHCR）：
- `ghcr.io/pwlamazing/fde-runtime:v1.0.0`
- `ghcr.io/pwlamazing/fde-v2-sandbox:v1.0.0`
- `ghcr.io/pwlamazing/fde-feishu-bridge:v1.0.0`

在目标服务器的 `.env` 中填入上述镜像地址，然后带 `--no-build` 启动即可跳过源码编译：

```bash
./scripts/install.sh --start --with-feishu --no-build
```

### 场景 D：纯内网离线部署

在有外网的机器上构建或拉取基础镜像后打包导出：

```bash
docker compose --profile feishu --profile sandbox build
docker save -o fde-offline-images.tar \
  fde-runtime:local \
  fde-v2-sandbox:local \
  fde-feishu-bridge:local \
  postgres:17.7-bookworm
```

将 `fde-offline-images.tar` 与仓库一起拷到内网机器：

```bash
docker load -i fde-offline-images.tar
./scripts/install.sh --start --with-feishu --no-build
```

---

## 目录结构

```text
.
├── README.md                          # 部署与使用手册
├── LICENSE                            # Apache-2.0 许可证
├── .env.example                       # 零凭据环境变量模板
├── docker-compose.yml                 # 全容器一体化编排文件
├── docker/
│   ├── Dockerfile.runtime             # FDE 全部 Python 服务一体化镜像（含 Node.js 语法门禁）
│   ├── Dockerfile.sandbox             # 零密钥无网隔离测试沙盒镜像（Python 3.12 + Node 20）
│   └── Dockerfile.feishu-bridge       # Go 版飞书长连接桥接镜像
├── docs/
│   ├── OPERATION_MANUAL.md            # 详细图文配置与操作手册
│   └── PRODUCTION_READINESS_AUDIT.md  # 代码整理记录与正式生产上线就绪度清单
├── scripts/
│   ├── install.sh                     # Linux 一键安装/预检脚本
│   ├── install.ps1                    # Windows 一键安装/预检脚本
│   ├── backup-db.sh                   # PostgreSQL 定时压缩备份脚本（含 SHA256 与 14 份轮转）
│   ├── restore-db.sh                  # 数据库校验恢复脚本
│   └── check-health.sh                # 全栈服务、就绪探针与沙盒镜像一键巡检脚本
├── services/
│   ├── control-plane/                 # P3/v2 控制平面、Web 产品总控台、Worker 与 Resident 服务
│   ├── knowledge/                     # P7 权限级产品知识问答引擎
│   └── feishu-bridge/                 # Go 飞书长连接转发器源码
└── .github/workflows/
    ├── ci.yml                         # 每次 Push/PR 自动运行 Python/JS/Go/Compose CI 校验
    └── release-images.yml             # GitHub Actions 自动构建并发布 Docker 镜像
```

---

## 日常运维速查

```bash
# 一键全栈健康与就绪度巡检（容器 + /readyz + Worker 队列 + 无网沙盒镜像）
./scripts/check-health.sh

# 定时备份 PostgreSQL（建议配 crontab 每日凌晨执行，并同步 backups/ 到异地存储）
./scripts/backup-db.sh

# 从备份恢复数据库（自动校验 SHA256 并重刷权限）
./scripts/restore-db.sh backups/fde_control-YYYYMMDD-HHMMSS.sql.gz

# 查看所有容器健康状态
docker compose --profile feishu ps

# 查看某个服务日志（例如 Web 总控台、v2 Worker 或飞书桥接）
docker compose logs -f fde-product-console fde-v2-worker
docker compose --profile feishu logs -f fde-feishu-bridge

# 停止全部服务（保留数据库、配置与密钥卷，下次 up -d 无损恢复）
docker compose --profile feishu down

# 彻底重置清空所有数据卷（危险操作：会清除数据库和已生成的密钥）
docker compose --profile feishu --profile platform down -v
```
