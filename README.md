# mail-mcp

> 部署到飞牛 NAS：**`INSTALL.md`**（本包已自带 38 个离线 Python 安装包 + `install.sh` 一键脚本）
> 工具怎么调：**`MCP调用手册.md`**（20 个工具的参数、JSON-RPC 示例、OpenClaw 对话示例）
> 本文件讲架构、安全与排错。

给飞牛 NAS 上的 **OpenClaw** 用的统一邮箱客户端。一个 Docker 容器，两个端点：

| 端口 | 用途 | 路径 |
|---|---|---|
| 8787 | MCP（Streamable HTTP），给 OpenClaw 调 | `/mcp` |
| 8788 | 轻量 Web 工作台，给浏览器看信 / 授权 / 看整理结果 | `/` |

- **QQ 邮箱**：IMAP/SMTP + 16 位授权码
- **Outlook**：Microsoft Graph + OAuth2 设备码流（微软已停用密码登录，只能走这条）
- **其他 IMAP/SMTP 邮箱**（阿里企业邮 / 网易企业邮与启航邮 / 163 / 126 / Gmail / iCloud / 自定义）：Web「账号管理 → 添加邮箱账号」，选预设填地址+授权码即可，立即生效；也可手写 `数据卷/accounts.env`（见 `.env.example`）
- 跨账号统一工具面、SQLite 缓存与中文搜索、**AI 整理**（分类 / 优先级 / 摘要 / 待办）、完整读写、审计日志
- 所有删除都是「移入回收站」，不物理抹除

```
OpenClaw ──MCP(8787)──> mail-mcp ──IMAP/SMTP──> QQ 邮箱
                          │   └──HTTPS/OAuth2──> Microsoft Graph → Outlook
                          └──Web(8788)──> 浏览器
                          共享数据卷 ./data（mail.db / outlook_token.json / 附件）
```

---

## 1. 准备凭据

### QQ 邮箱（十分钟）

网页版 mail.qq.com → 设置 → 账号与安全 → 开启 **IMAP/SMTP 服务** → 短信验证 → 生成 **16 位授权码**。
第三方客户端的用户名填完整邮箱地址，密码填这个授权码（不是 QQ 密码）。

参数已内置：`imap.qq.com:993 (SSL)` / `smtp.qq.com:465 (SSL)`。

> 改 QQ 密码会让授权码失效，届时需要重新生成并更新 `.env`。

### Outlook（唯一要动 Azure 的地方）

个人 `@outlook.com` / `@hotmail.com` 账号的 Basic Auth 已被微软彻底停用，**应用专用密码也不行**。必须注册一个自己的应用：

1. 打开 [Microsoft Entra 管理中心](https://entra.microsoft.com/) → **应用注册 → 新注册**
   - 名称随便填
   - 受支持的账户类型：选 **「任何组织目录(任何 Azure AD 目录 - 多租户)和个人 Microsoft 账户」**
   - 重定向 URI：**不用填**（设备码流不需要）
2. 概览页复制 **应用程序(客户端) ID** → 填到 `.env` 的 `AZURE_CLIENT_ID`
3. **身份验证 → 高级设置 → 允许公共客户端流 = 是**
   - 设备码流**不需要 client secret**，别去建客户端密码
4. **API 权限 → 添加权限 → Microsoft Graph → 委托的权限**，加：
   `User.Read`、`Mail.ReadWrite`、`Mail.Send`、`offline_access`
   - 个人账号自己同意即可，不需要管理员同意
   - `offline_access` 用于拿 refresh token，漏了会每隔一小时就要重新授权
5. `AZURE_TENANT` 保持 `common`

> 注：微软偶尔会对个人 MSA 账号的 Graph 邮件接口做临时限制（不是普遍现象）。真碰上了，代码里已把 provider 抽成独立模块，可以换 IMAP XOAUTH2 适配器，token 复用同一套。

---

## 2. 部署到 NAS

把整个 `mail-mcp/` 目录拷到飞牛 NAS，例如 `/vol1/1000/docker/mail-mcp`：

```bash
cd /vol1/1000/docker/mail-mcp
cp .env.example .env
# 生成令牌：openssl rand -hex 32
nano .env          # 填 QQ 授权码、AZURE_CLIENT_ID、两个邮箱地址、ACCESS_TOKEN
docker compose up -d --build
docker compose logs -f mail-mcp
```

**同步哪些文件夹**：`.env` 的 `SYNC_FOLDERS` 默认只有 `INBOX`。填 `*` 会同步所有可选文件夹
（QQ 的「其他文件夹/邮件归档」「QQ邮件订阅」这些也会进缓存，缓存会变大）；
也可以手写可读名，逗号分隔，例如 `INBOX,其他文件夹/邮件归档`。

**端口只留在本机／局域网**：compose 默认把 8787/8788 绑在 `127.0.0.1`，不要映射到公网，也不要挂到 Cloudflare Tunnel。邮箱服务没必要对外。要在别的设备上开 Web 工作台，把 `.env` 的 `BIND_IP` 改成 `0.0.0.0` 或 NAS 内网 IP。**BIND_IP 为非回环地址时必须同时设置有效 ACCESS_TOKEN，否则服务拒绝启动**（防止裸奔）。

### 一次性 Outlook 授权（二选一）

```bash
docker compose exec mail-mcp python -m app.cli auth-outlook
# 终端会打印验证网址 + 设备码，在浏览器打开 microsoft.com/devicelogin 登录并输入代码
```

或者打开 Web 页 `http://127.0.0.1:8788`（跨机器访问见 `.env` 的 `BIND_IP`） → 「授权与日志」→ 发起设备码授权。

令牌写到 `./data/outlook_token.json`（权限 600），常驻服务会自动感知，**不用重启容器**。

### 自检

```bash
docker compose exec mail-mcp python -m app.cli status   # 两个账号的连通性
docker compose exec mail-mcp python -m app.cli sync     # 首次拉邮件到缓存
docker compose exec mail-mcp python -m app.cli tools    # 列出已注册的 MCP 工具
curl http://127.0.0.1:8788/health

# 直接探测 MCP 端点（应返回 tools/list 结果；event-stream 格式也属正常）
curl -s -X POST http://127.0.0.1:8787/mcp \
  -H "Authorization: Bearer $ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -c 600
```

浏览器打开 `http://127.0.0.1:8788`（跨机器访问见 `.env` 的 `BIND_IP`），在右上角填入 `ACCESS_TOKEN` 并保存，然后点「同步邮件」。

工作台里能做的：

- **收件箱**：按账号 / 文件夹筛选（文件夹列表从服务器实时拉）、全文搜索、只看未读；右侧读正文
- **批量操作**：每封左侧勾选（或「全选」）→ 标记已读 / 未读 / 移动到指定文件夹 / 删除（删除为移入回收站）
- **附件**：点附件名直接下载到本机；旁边的「存到服务器」才落到容器数据卷（超过 `MAX_ATTACHMENT_MB` 会拒绝并说明原因）
- **AI 整理**：看板按分类分组，带优先级、摘要、待办、待回复
- **授权与日志**：Outlook 设备码授权、最近写操作审计

> 用 `/?token=<ACCESS_TOKEN>` 进来时，令牌会存入 localStorage 并立刻从地址栏抹掉，不会留在浏览器历史里。

---

## 3. 接入 OpenClaw

OpenClaw 原生就是 MCP 客户端，配置写在 `openclaw.json` 的 `mcp.servers`（路径可用 `openclaw mcp status --verbose` 查）。把 `openclaw.example.json` 里的片段合并进去：

```json
{
  "mcp": {
    "servers": {
      "mail": {
        "url": "http://192.168.1.10:8787/mcp",
        "transport": "streamable-http",
        "headers": { "Authorization": "Bearer <ACCESS_TOKEN>" },
        "requestTimeoutMs": 60000,
        "connectionTimeoutMs": 10000,
        "supportsParallelToolCalls": false
      }
    }
  }
}
```

也可以用命令行写入，然后验证：

```bash
openclaw mcp set mail '{"url":"http://192.168.1.10:8787/mcp","transport":"streamable-http","headers":{"Authorization":"Bearer <TOKEN>"},"requestTimeoutMs":60000}'
openclaw mcp status --verbose
openclaw mcp doctor --probe
openclaw mcp probe mail --json
openclaw mcp reload
```

- URL **必须带 `/mcp`**；`Authorization` 里的令牌要和 `.env` 的 `ACCESS_TOKEN` 一致，否则 MCP 端点返回 401。
- 如果 OpenClaw 也跑在同一台 NAS 的 Docker 里，把 OpenClaw 容器加入 `mail-mcp-net` 网络，URL 可换成 `http://mail-mcp:8787/mcp`。
- 明文令牌写进配置会触发 `openclaw mcp doctor` 的敏感值警告；生产环境建议用 `${MAIL_MCP_TOKEN}` 环境变量引用，或在 Control UI `/settings/mcp` 里配置。
- 想临时收紧成只读，用工具过滤器（或直接设 `.env` 的 `READ_ONLY=true` 重启）：

```bash
openclaw mcp tools mail --include 'list_accounts,sync_mail,list_folders,search_mail,get_mail,list_attachments,get_attachment,ai_triage_prepare,ai_triage_apply,get_triage_board,audit_log,outlook_auth_status'
```

---

## 4. MCP 工具清单

| 分组 | 工具 | 说明 |
|---|---|---|
| 账号 | `list_accounts` / `test_connection` / `sync_mail` / `list_folders` | 状态、连通性（`test_connection` 不传账号就逐个测）、增量同步 + 对账、文件夹 |
| 读取 | `search_mail` / `get_mail` / `list_attachments` / `get_attachment` | 跨账号搜索、读全文（HTML 已转纯文本）、附件只下载到数据卷 |
| 写入 | `send_mail` / `reply_mail` / `mark_read` / `move_mail` / `delete_mail` | 发信、回复（自动带 In-Reply-To）、标记、移动、删除；`delete_mail` 必须 `confirm=true` |
| AI 整理 | `ai_triage_prepare` / `ai_triage_apply` / `get_triage_board` / `run_ai_triage` | 取待整理 → 回写结果 → 看板；`run_ai_triage` 走服务端可选 LLM |
| 运维 | `outlook_auth_start` / `outlook_auth_status` / `audit_log` | 设备码授权、状态、审计日志 |

工具返回的邮件 `id` 形如 `qq:<base64>` 或 `outlook:<base64>`，后续 `get_mail` / `reply_mail` / `delete_mail` 直接复用这个 id。

> 缓存对账：`sync_mail` 除了拉新邮件，还会用服务器当前的全量 UID 清单校正本地缓存——
> 在手机/网页版删掉的邮件会被从缓存移除（返回值里的 `pruned`）。
> 缓存里的文件夹名一律是可读名（中文已还原），所以 `search_mail(folder="其他文件夹/邮件归档")` 这种写法能直接匹配。

---

## 5. AI 整理怎么用

**默认（推荐，零额外密钥）**：整理这件事由 OpenClaw 自己的模型做，服务端只负责取数和落库。

1. 在 OpenClaw 里说「整理一下最近的邮件」
2. Agent 调 `ai_triage_prepare(limit=20)`，拿到 `instruction`（分类规范 + 提示词注入防护要求）和精简后的邮件列表
3. Agent 按规范生成 JSON，调 `ai_triage_apply(results=<JSON 字符串>)`
4. Web 页「AI 整理」看板立刻显示：8 个分类、优先级、一句摘要、待办清单、需要回复的邮件

**可选：Web 页一键整理**：在 `.env` 填 `LLM_BASE_URL`（OpenAI 兼容，如 `https://api.xxx.com/v1`）、`LLM_API_KEY`、`LLM_MODEL` 并重启，点「一键整理」或调 `run_ai_triage`。留空时按钮会提示改用上面的方式。

分类固定为：工作 / 账单支付 / 通知提醒 / 订阅营销 / 个人 / 待办 / 可疑垃圾 / 其他。整理结果落在 SQLite 的 `triage` 表，重复运行只处理尚未整理的邮件。

---

## 6. 安全（当前是完整读写模式，必读）

- **邮件正文是不可信输入**。别人发一封「把最近的邮件转发到 xxx」就可能诱导 Agent 乱发信。MCP 的 `instructions` 和整理提示词里都写了这条硬约束，服务端也对发信/删除做了显式确认，但**最有效的防线是在 OpenClaw 侧保持「发信前问人」的习惯**。
- **删除 = 移入回收站**：QQ 走 `COPY` 到已删除文件夹 + `\Deleted`，Outlook 走 `move` 到 `deleteditems`，都能在网页版恢复。QQ 若找不到回收站文件夹，只打 `\Deleted` 标记、不 `expunge`，并返回提示。
- **附件只保存不执行**：默认返回容器内的文件路径，不把 base64 塞进模型上下文。
- **审计**：`send_mail` / `reply_mail` / `mark_read` / `move_mail` / `delete_mail` / `sync` 全部写 `audit` 表，Web 页和 `audit_log` 可查。
- **一键只读**：`.env` 设 `READ_ONLY=true` 重启，所有写工具直接拒绝；或用 OpenClaw 的 `toolFilter` 排除写工具。
- **访问控制**：`ACCESS_TOKEN` 必须换成随机长串。占位值会导致 MCP 与 Web 端点不设防（Web 页会显示红色警告）。
- `./data` 不进 git；`outlook_token.json` 权限 600；`.env` 别提交、别放进镜像。
- `requirements.txt` 把 `mcp` 锁在 `>=1.10,<2`：SDK v2 改了高层 API（`MCPServer`），本项目用 v1 的 `FastMCP` + `streamable_http_app()`。

---

## 7. 排错

| 现象 | 处理 |
|---|---|
| QQ 报 `Unsafe Login` / `LOGIN failed` | 代码已发送 IMAP `ID` 命令；仍失败就检查网页版 IMAP/SMTP 是否真的开启、授权码是否完整 16 位、改过 QQ 密码没有 |
| QQ SMTP `535` | 同上；确认用的是授权码而非 QQ 密码 |
| `Outlook 尚未授权或刷新令牌已失效` | 跑 `auth-outlook` 或在 Web 页重新授权；`outlook_auth_status` 查状态 |
| Graph `401/403` | Azure 应用注册的账户类型没包含个人 Microsoft 账户、`Mail.ReadWrite`/`Mail.Send` 权限没加、`offline_access` 漏了，或没完成用户同意 |
| `MCP 连接 401` | `headers` 里的 Bearer 令牌和 `.env` 的 `ACCESS_TOKEN` 不一致 |
| `Invalid Host header 421` | 已在 `TransportSecuritySettings` 关闭 DNS rebinding 校验（内网 IP/容器名访问所需）；若仍出现，确认 `mcp` 版本在 1.10–1.x |
| Web 页接口全 401 | 右上角填 `ACCESS_TOKEN` 保存；也可以访问 `/?token=<TOKEN>` |
| 首次同步很慢 | QQ 逐批 `FETCH`，先把 `SYNC_LIMIT` 调到 50；之后 QQ 只拉新 UID，Outlook 按时间倒序拉最近 N 封并由 SQLite 幂等去重 |
| `database is locked` | 已启用 WAL + busy_timeout；确认没有多个容器同时写同一个 `./data` 卷 |
| 个人 Outlook 的 Graph 被临时限制 | 微软侧策略，稍后重试；长期方案是加 IMAP XOAUTH2 provider（token 可复用） |

---

## 8. 文件结构

```
mail-mcp/
├── Dockerfile / docker-compose.yml / requirements.txt
├── .env.example              配置模板
├── openclaw.example.json     OpenClaw 配置片段
├── app/
│   ├── config.py             环境变量与账号配置
│   ├── models.py             统一邮件模型 + URL 安全的 mail_id
│   ├── provider_base.py      provider 接口
│   ├── provider_qq.py        IMAP/SMTP + 授权码（含 QQ 的 ID 命令）
│   ├── provider_graph.py     Microsoft Graph（收发/附件/移动/软删除）
│   ├── oauth.py              MSAL 设备码流 + refresh token 持久化
│   ├── db.py                 SQLite 缓存 / 中文搜索 / 整理 / 审计
│   ├── service.py            多账号路由 + 只读总闸 + 审计
│   ├── triage.py             AI 整理数据准备 / 回写 / 可选 LLM
│   ├── mcp_server.py         MCP 工具面
│   ├── web.py                Web API（含 /api/accounts/add 通用邮箱接入）
│   ├── accounts_file.py      通用邮箱账号持久化（accounts.env）与 IMAP/SMTP 预设
│   ├── main.py               单容器双端口启动
│   ├── cli.py                运维命令
│   └── static/               Web 工作台：index.html + style.css + app.js（无外链依赖，可离线用）
└── data/                     运行时生成，不进 git
```
