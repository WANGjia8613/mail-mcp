# 变更记录

## 0.1.2 — 修复已读状态永远为「未读」+ 改用 UID 做邮件外键

在真实 QQ 邮箱（87 封）上跑第一次同步时发现：服务器端全部 `\Seen`，本地缓存却是 87 封全未读。
顺着查下来是三个叠在一起的 bug。

### 修复

1. **`\Seen` 标志根本没被读到（现象级 bug）**
   - `client.fetch(uid, "(BODY.PEEK[] FLAGS)")`：imaplib 遇到 literal 会把响应拆成
     `(前缀, literal) + 尾块`。FLAGS 写在 `BODY[]` 后面时它落在尾块里，代码只看前缀的
     `item[0]`，于是永远匹配不到 `\Seen` → 所有邮件入库都是 `is_read=False`。
   - 改为 `(FLAGS BODY.PEEK[])`，把 FLAGS 放到 literal 之前。

2. **外键用的是序列号，不是 UID（正确性 bug）**
   - 原来 `client.search(None,"ALL")` + `client.fetch(...)` 走的是序列号，`raw_ref` 存的是
     第 N 封的序号。删信/挤压后序号会整体前移，同一个 ref 会指向**另一封邮件**——
     标记已读、移动、删除都可能操作错对象。
   - 全部改为 `UID SEARCH` / `UID FETCH` / `UID STORE` / `UID COPY`（`mark_read` / `move` / `delete` 一起改）。

3. **UID FETCH 响应解析错位置（上面那个 bug 的连带）**
   - `UID FETCH` 的响应形如 `12 (UID 2781 FLAGS (\Seen) BODY[] {123}`：开头是**序列号**，
     UID 在括号里。原代码 `re.match(rb"(\d+)", meta)` 取到的是序列号，等于白改。
   - 改为 `re.search(rb"UID (\d+)", meta)`，并保留取不到时的序列号兜底（宁可不漂也不能丢信）。

4. **已读状态不会随其他客户端变化（设计缺口）**
   - 增量同步只拉“比上次更新的邮件”。你在手机上读过的老邮件不会重新入库，
     本地就永远显示未读。
   - 新增 `provider.read_states()`：只 `UID FETCH` FLAGS（不拉正文，开销很小），
     同步时顺带批量修正本地已读状态，新增 `db.set_read_states()`。
     `sync` 返回值多一个 `read_state_fixed` 字段，报告这次修正了几条。

### 验证（真实邮箱 87 封）

- 首次同步后：`raw_ref` 落在 2781~2867（真 UID），未读 0（与服务器一致）
- 漂移测试：本地手动把 1 封改成未读 → 再同步 → `read_state_fixed: 1`，未读回到 0
- `get_mail` 用 UID 回服务器取原文正常（正文 8270 字符，`is_read: true`）
- `search_mail(unread_only=true)` → 0 条，与服务器一致
- 附件识别正常（3 封带附件被正确标出）

## 0.1.1 — 修复离线构建（两个阻塞 bug）+ 收紧默认端口

本轮只改交付质量，不动任何业务逻辑（`app/` 一行未改）。

### 修复

1. **离线构建必然失败（阻塞级）**
   - 现象：`docker compose -f docker-compose.offline.yml up -d --build` 在 pip 阶段报
     `Could not find a version that satisfies the requirement uvloop>=0.15.1 ... (from uvicorn[standard])`，
     整个镜像构建中断。
   - 原因：`requirements.txt` 里写的是 `uvicorn[standard]`，这个 extra 会额外拉
     `uvloop` / `httptools` / `watchfiles` / `websockets` / `pyyaml`，而 `wheels/` 里没有 `uvloop`。
     离线模式下 `--no-index` 找不到它，于是直接失败。
   - 修法：改成 `uvicorn>=0.30.0`（纯 asyncio 实现）。本项目是 Streamable HTTP + 普通 HTTP 服务，
     没有用 `uvloop`、`websockets`、`watchfiles` 的任何能力，`standard` extras 纯属多余。
   - 顺带清掉冗余依赖（`httptools` / `watchfiles` / `websockets` / `pyyaml` 都不再需要），
     `wheels/` 重新生成后为 **38 个 whl / 11 MB**（原来 43 个 / 13 MB）。

2. **离线镜像启动即崩：mcp 与 pydantic 版本脱节（阻塞级）**
   - 现象：离线镜像构建成功，容器起来就 `ImportError: cannot import name 'eval_type_backport'
     from 'pydantic._internal._typing_extra'`，无限重启。
   - 原因：`wheels/` 里固化的是 `mcp 1.10.1`，它内部会 import pydantic 的私有函数
     `eval_type_backport`；而同一个 wheels 里的 `pydantic 2.14.4` 已经把这个私有函数删了。
     在线构建那次因为拉到的是 `mcp 1.30.0`，所以没暴露出这个问题——**离线与在线装出的版本不一致**。
   - 修法：
     - `requirements.txt` 提高下限：`mcp>=1.30.0,<2.0.0`
     - 新增 `constraints.txt`：把「已验证可用」镜像里 `pip freeze` 的结果全部精确锁版本
     - `Dockerfile` / `Dockerfile.offline` / `fetch-wheels.sh` / `verify-offline-wheels.sh`
       全部带上 `-c constraints.txt`，保证在线构建、离线构建、wheels 三者完全一致

3. **默认端口对外暴露**
   - 原来 compose 三个文件都写 `"8787:8787"` / `"8788:8788"`，等于绑 `0.0.0.0`，
     和 README 里「只留局域网」的说法不一致。
   - 改成 `${BIND_IP:-127.0.0.1}:8787:8787`，默认只听回环（OpenClaw 就在本机）。
     要在手机/电脑上看 Web 工作台，把 `.env` 的 `BIND_IP` 改成 `0.0.0.0` 或内网 IP。

### 新增

- `constraints.txt`：精确版本锁（在线/离线一致性的唯一真相）。
- `scripts/verify-offline-wheels.sh`：不联网、只用 `wheels/` 解析一次 `requirements.txt`
  （`pip install --dry-run`）。以后再动依赖，先跑这个，别再等到 NAS 上构建才炸。

### 文档

- `README.md`：`<NAS-IP>` 示例统一改成 `127.0.0.1`，并补 `BIND_IP` 说明。
- `INSTALL.md`：whl 数量 42 → 39；补自检脚本入口。
- `.env.example`：新增 `BIND_IP`。

### 已验证

- Ubuntu 24.04 / x86_64 / Docker 29.1.3 上：
  - `scripts/verify-offline-wheels.sh` 通过（38 个 wheel 完全离线满足依赖）
  - `docker build -f Dockerfile.offline` 通过，镜像 265 MB（比在线版 277 MB 小）
  - `docker compose -f docker-compose.offline.yml up -d` 后容器稳态运行
  - `/health` → `{"ok":true,...}`；MCP `tools/list` → **20 个工具**
  - 无 `Authorization` 头访问 `/mcp` → **HTTP 401**（鉴权有效）
  - 端口实际绑定 `127.0.0.1:8787` / `127.0.0.1:8788`（默认不对外）
- 已知未解决：QQ 邮箱 IMAP 需在网页版单独开启服务并重新生成授权码，属配置侧，非代码问题。
