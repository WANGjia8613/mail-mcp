# 变更记录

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
