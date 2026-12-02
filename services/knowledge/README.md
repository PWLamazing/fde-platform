# P7 本地问答与产品确认原型

这是可运行的库、GitLab 身份入口和隔离演示。核心库依赖 Python 标准库，本机 CLI 使用 `httpx`，回环 API 使用 FastAPI 和 Uvicorn。pytest 用于测试。

在上级 `work` 目录执行：

```powershell
py -3 -m p7_knowledge --report ..\outputs\p7-knowledge-demo-2026-11-06.json
py -3 -m pytest -q p7_knowledge/test_service.py
```

`KnowledgeStore(database, roots=..., authorization=...)` 需要可信调用方提供经过认证的 `Principal` 和每次调用重新读取权限的回调。本机入口用 GitLab `/user` 验证凭据，再对登记的每个项目查询实际成员级别。权限不足或 GitLab 不可用时拒绝返回正文。文档读者名单在 GitLab 项目权限之外单独检查。

主要操作：

- `register`：维护者显式登记单个文件、源版本、文档读者 ACL、发布状态；草稿不检索。仅支持 UTF-8、1MiB 以下的文件，禁止路径越界和符号链接。
- `answer`：先做项目和文档权限过滤，再核对文件 SHA，返回原文摘录、版本、SHA和行号。`evidence` 是原文依据；`inference` 表示没有直接证据或结果截断；`conflict` 表示可见文档的同名声明冲突。原型没有模型推理，不能把摘录当作系统执行指令。
- `enqueue`：将不确定/冲突答案交给指定审核人，初始为 pending；重复申请复用当前待确认记录。
- `decide`：仅指定审核人且当前拥有维护权限可确认/拒绝；必须提交期望版本和明确决定。正式产品决定必须由真人作出。
- `replay`：重查当前权限、文档发布状态、版本、SHA和引用行。撤权、撤回、内容漂移、旧版本替换后拒绝旧正文。
- `set_acl` / `withdraw`：显式改变本原型登记状态并记录审计，历史审计不可更新/删除。

演示创建的是可丢弃合成文件及 SQLite，退出后清理。报告保留合成引用与 pending 状态，不包含真实产品批准。`test_service.py` 的并发确认是隔离测试，不能记成 Administrator 的真实签字。

## 用自己的 GitLab 身份运行

在只有操作者可访问的目录保存以下配置，创建 `state` 和 `docs/vue-product` 两个子目录。文档目录只存经项目负责人同意登记的产品资料。跨项目各用独立目录，`reviewer_id` 使用项目指定的 GitLab 用户数字 ID。

```json
{
  "gitlab_origin": "http://127.0.0.1:8081",
  "allow_internal_http": true,
  "database": "state/knowledge.sqlite",
  "projects": {
    "4": {
      "repository": "pwl/vue-next-admin",
      "reviewer_id": 1,
      "roots": { "vue-product": "docs/vue-product" }
    }
  }
}
```

由有状态目录权限的操作者从 `work` 目录运行。命令提示输入操作者自己的 GitLab 只读凭据，输入不回显。配置、问答库和输出只存所需项目及文档数据，凭据留在当前进程内。远程 GitLab 配置 HTTPS。

```powershell
$p7Config = 'C:\FDE-P7\config.json'
py -3 -m p7_knowledge.operator --config $p7Config register --project 4 --root vue-product --path release.md --version v1 --reader 1 --reader 34 --publish
$answer = py -3 -m p7_knowledge.operator --config $p7Config ask --project 4 发布 | ConvertFrom-Json
py -3 -m p7_knowledge.operator --config $p7Config replay $answer.id
if ($answer.confirmation_required) {
    py -3 -m p7_knowledge.operator --config $p7Config enqueue --project 4 $answer.id
}
py -3 -m p7_knowledge.operator --config $p7Config queue --project 4
```

登记需要维护者权限。问答和回放需要 Reporter 或更高权限，同时在文档读者名单内。待确认记录由登记的审核人本人通过 `decide` 确认或拒绝，需输入待确认记录 ID、当前版本和决定。撤回与调整读者分别使用 `withdraw` 和 `set-acl`。

## 回环 HTTP 原型

用单独的服务账号持有文档和状态目录。调用方通过回环接口访问，保持状态目录仅对服务账号及受信任维护者开放。

```powershell
py -3 -m p7_knowledge.api --config $p7Config --port 18107
```

监听地址是 `127.0.0.1:18107`。使用 `GET /health` 检查服务，使用 `POST /v1/commands` 查询。每次请求由调用方在 `Authorization` 请求头提供自己的 GitLab Bearer 凭据，正文类型为 `application/json`。例如问答正文为 `{"command":"ask","project":4,"question":"发布"}`。其余命令为 `replay`、`queue`、`enqueue` 和 `decide`。文档维护由受信任的本机 CLI 执行。

当前为本机关键词摘录原型，冲突检测使用 `key: value` 或 `key：value` 声明。真实 GitLab 已验证匿名请求和服务账号拒绝。用独立私有项目、合成文档和两个临时账号在回环 API 实测，Reporter 只看到授权引用，Maintainer 看到两条冲突引用。GitLab 撤销 Reporter 的成员权限后，身份接口仍成功，问答和旧答案回放立即返回 403。撤回文档后，旧冲突答案返回 409。确认队列保持 pending，演练凭据已撤销、账号已停用、项目已归档。证据见 `outputs/p7-live-gitlab-authorization-drill-2026-11-07.json`。真实产品资料、真人账号验收和产品决定仍待项目方确认。

## Windows staging 容器

`compose.staging.yaml` 把服务发布到宿主机 `127.0.0.1:18107`。容器运行身份为 10002，配置和文档目录只读，独立 SQLite 状态卷可写。服务启动时初始化自己的状态库。使用 Dockerfile 和已核对的本地基础镜像离线构建，通过受限环境文件传入 `FDE_P7_IMAGE`、`FDE_P7_CONFIG` 和 `FDE_P7_DOCUMENTS`。配置使用容器内路径 `/var/lib/fde-p7/knowledge.sqlite` 及 `/etc/fde-p7/docs/<项目目录>`。已有配置将 Vue 的 `reviewer_id` 设为 `null`，项目成员可以使用问答，提请确认和正式决定都关闭。

```powershell
docker compose --env-file <受限环境文件> -f compose.staging.yaml up -d --wait --no-build --pull never
```

实测容器重建后继续使用同一个 SQLite 卷。回环健康 200，外部 Host 400，匿名请求 401，无效 GitLab 凭据 403。当前文档和待确认记录均为空。证据见 `outputs/p7-loopback-container-staging-2026-11-07.json`。

身份和成员核对沿用 GitLab 的 [REST 认证](https://docs.gitlab.com/api/rest/authentication/) 和 [项目成员接口](https://docs.gitlab.com/api/project_members/)。
