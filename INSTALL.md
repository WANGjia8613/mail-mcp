# 飞牛 NAS 安装手册

> 本压缩包是**完整离线交付包**：源码、20 个 MCP 工具、调用手册、38 个 Python 安装包（`wheels/`）、一键脚本全都在里面。
> NAS 上只需要 Docker 能拉到 `python:3.12-slim` 基础镜像；连 PyPI 都不用连。

---

## 包里有什么

```
mail-mcp/
├── 先看我.txt / INSTALL.md / MCP调用手册.md / README.md   ← 文档
├── install.sh                                            ← NAS 一键部署
├── Dockerfile / docker-compose.yml                        ← 在线构建
├── Dockerfile.offline / docker-compose.offline.yml         ← 离线构建（默认走这条）
├── docker-compose.image.yml                              ← 镜像导入方式
├── scripts/
│   ├── fetch-wheels.sh      重新下载离线依赖包
│   ├── verify-offline-wheels.sh  离线依赖自检（不联网 dry-run）
│   ├── export-image.sh      把应用打成镜像 tar.gz
│   └── import-image.sh      NAS 上导入镜像并启动
├── wheels/                  38 个 .whl（Linux / CPython 3.12，约 13 MB）
├── .env.example             配置模板（不含任何真实凭据）
├── openclaw.example.json    OpenClaw 配置片段
├── requirements.txt         依赖清单
├── tests/test_core.py       49 个离线单元测试（不联网、不碰真实邮箱）
└── app/                     全部源码 + 单文件 Web 工作台
```

---

## 第 0 步：准备凭据（在电脑上做）

1. **QQ 授权码**：mail.qq.com → 设置 → 账号与安全 → 开启 `IMAP/SMTP` → 短信验证 → 生成 16 位授权码。第三方客户端用户名是完整邮箱地址，密码是这个授权码。
2. **Azure 应用（Outlook 必需）**：微软已停用个人 Outlook 的密码/应用专用密码登录，只能 OAuth2。
   - Entra 管理中心 → 应用注册 → 新注册
   - 账户类型选 **「任何组织目录(任何 Azure AD 目录 - 多租户)和个人 Microsoft 账户」**
   - 复制 **Application (client) ID**
   - 身份验证 → 高级设置 → **允许公共客户端流 = 是**（不用建 client secret、不用填重定向 URI）
   - API 权限 → Microsoft Graph → 委托权限：`User.Read`、`Mail.ReadWrite`、`Mail.Send`、`offline_access`

---

## 第 1 步：飞牛 NAS 准备

1. **设置 → SSH → 启用**；应用中心确认已安装 **Docker**
2. 在文件管理里选好放 Docker 项目的目录，右键 → **详细信息 → 复制原始路径**（常见 `/vol1/1000/docker`，以你复制的为准）
3. 把解压出来的整个 `mail-mcp/` 目录传到该路径下：

   在本机 Git Bash 里（Windows 自带 scp）：

   ```bash
   cd <解压出来的目录的上一级>
   scp -r ./mail-mcp <用户名>@<NAS内网IP>:/vol1/1000/docker/
   ```

   > 没有 scp：把 `mail-mcp` 压成 zip，用飞牛文件管理上传后右键解压。
   > 注意：飞牛 Docker 面板里的 Compose 只能贴一段 yml，**传不了 Dockerfile 和 app/ 源码**，所以这套必须走 SSH + 完整目录。

4. SSH 上去并进目录：

   ```bash
   ssh <用户名>@<NAS内网IP>
   sudo -i
   cd /vol1/1000/docker/mail-mcp
   ls        # 能看到 Dockerfile.offline、wheels/、app/、install.sh 就对了
   ```

---

## 第 2 步：填配置

```bash
cp .env.example .env
openssl rand -hex 32       # 生成 ACCESS_TOKEN，或交给 install.sh 自动生成
vi .env
```

| 项 | 填什么 |
|---|---|
| `ACCESS_TOKEN` | 随机串（**别留占位值**，否则端点不设防）；`install.sh` 会自动生成 |
| `QQ_ADDRESS` / `QQ_AUTH_CODE` | 完整 QQ 邮箱地址 + 16 位授权码 |
| `OUTLOOK_ADDRESS` / `AZURE_CLIENT_ID` | 个人 Outlook 地址 + 第 0 步复制的 Client ID |
| `READ_ONLY` | 保持 `false`（完整读写）；想临时只读改 `true` |
| `QQ_ENABLED` / `OUTLOOK_ENABLED` | 都是 `true`；只想先试 QQ 就把 Outlook 设 `false` |
| `LLM_*` | 可留空（AI 整理默认借 OpenClaw 自己的模型） |

---

## 第 3 步：启动（三种方式，选一种）

### 方式 A：默认，推荐（包里已自带 wheels）

```bash
sudo bash install.sh
```

想先验证离线依赖有没有缺环，可先跑 `bash scripts/verify-offline-wheels.sh`（不联网、只用 `wheels/` 解析一次）。

脚本会自动：检查 Docker → 生成 `.env` 和随机令牌 → **检测到 `wheels/` 就用 `Dockerfile.offline` 构建**（不连 PyPI）→ 启动 → 等健康检查通过 → 打印后续命令。

首次构建约 1–3 分钟（要拉一次 `python:3.12-slim`）。SSH 怕断线可以后台跑：

```bash
sudo nohup bash install.sh > install.log 2>&1 &
tail -f install.log
```

### 方式 B：完全离线（NAS 连 Docker Hub 都拉不动）

在**另一台能联网且有 Docker 的电脑**上（把整个项目目录拷过去）：

```bash
bash scripts/export-image.sh       # 生成 mail-mcp-image.tar.gz
```

把这个 tar.gz 连同 `docker-compose.image.yml`、`.env`、`scripts/import-image.sh` 拷到 NAS 的项目目录，然后：

```bash
sudo bash scripts/import-image.sh  # docker load + 启动，全程不联网、不构建
```

### 方式 C：在线重建（想更新依赖时）

```bash
bash scripts/fetch-wheels.sh       # 在能联网的 Docker 主机上重新下载 wheels
sudo docker compose -f docker-compose.offline.yml up -d --build
# 或完全不用 wheels：
sudo docker compose -f docker-compose.yml up -d --build
```

---

## 第 4 步：授权 Outlook + 首次拉信

```bash
# 方式 A/C 用：
docker compose -f docker-compose.offline.yml exec mail-mcp python -m app.cli auth-outlook
# 方式 B 用：
docker compose -f docker-compose.image.yml exec mail-mcp python -m app.cli auth-outlook
```

终端会打印验证网址和设备码 → 浏览器打开 `microsoft.com/devicelogin` 登录并输入代码。令牌写到 `./data/outlook_token.json`，服务自动感知，不用重启。

> 也可以在 Web 页 `http://<NAS_IP>:8788` →「授权与日志」→ 发起设备码授权。

```bash
docker compose -f docker-compose.offline.yml exec mail-mcp python -m app.cli status  # 两个账号都 ok
docker compose -f docker-compose.offline.yml exec mail-mcp python -m app.cli sync    # 首次同步
docker compose -f docker-compose.offline.yml exec mail-mcp python -m app.cli tools   # 列出 20 个工具
curl -s http://127.0.0.1:8788/health
```

浏览器打开 `http://<NAS_IP>:8788`，右上角填 `ACCESS_TOKEN` 保存，就能看信、发信、看 AI 整理看板和操作日志。

---

## 第 5 步：接进 OpenClaw

先判断 OpenClaw 在哪：

```bash
docker ps --format '{{.Names}}\t{{.Image}}' | grep -i claw
```

**A. 装在宿主**：查配置路径，把 `openclaw.example.json` 里的 `mcp.servers.mail` **合并**进 `openclaw.json`（不要覆盖整个 `mcp` 块）：

```bash
openclaw mcp status --verbose | head -20           # 看 path，一般 ~/.openclaw/openclaw.json
openclaw mcp set mail '{"url":"http://<NAS内网IP>:8787/mcp","transport":"streamable-http","headers":{"Authorization":"Bearer <ACCESS_TOKEN>"},"requestTimeoutMs":60000}'
openclaw mcp doctor --probe
openclaw mcp probe mail --json
openclaw mcp reload
```

**B. 也在 Docker 容器里**：接进同一网络，URL 用容器名：

```bash
docker network connect mail-mcp-net <openclaw容器名>
# 配置 url 改成 http://mail-mcp:8787/mcp
docker exec -it <openclaw容器名> openclaw mcp set mail '{"url":"http://mail-mcp:8787/mcp","transport":"streamable-http","headers":{"Authorization":"Bearer <TOKEN>"},"requestTimeoutMs":60000}'
```

在 OpenClaw 对话里试「列出我的邮箱账号」，能返回两个账号就通了。详细工具参数见 `MCP调用手册.md`。

---

## 验证清单

- [ ] `curl http://<NAS_IP>:8788/health` 返回 `{"ok":true,...}`
- [ ] Web 页右上角填令牌后能看到两个账号和缓存统计
- [ ] `cli status` 里 QQ 与 Outlook 都是 `ok: true`
- [ ] `cli sync` 后 Web 页有邮件
- [ ] `openclaw mcp probe mail --json` 能列出 20 个工具
- [ ] `python -m unittest discover -s tests` 全部通过（离线自检，当前 49 个）
- [ ] `docker top mail-mcp` 里进程用户是 `10001`（不是 root）
- [ ] Web 页勾选几封 → 「标记已读」返回成功计数；选文件夹能筛出对应邮件
- [ ] `cli sync` 返回里的 `pruned` 是 0 或小数字（不为 0 说明缓存里原本有多余记录，已被对账清掉）
- [ ] OpenClaw 对话「找一下最近的邮件」有结果

---

## 日常运维

```bash
docker compose -f docker-compose.offline.yml ps                 # 状态
docker compose -f docker-compose.offline.yml logs --tail=100  # 日志
docker compose -f docker-compose.offline.yml restart          # 改完 .env 后重启
docker compose -f docker-compose.offline.yml down             # 停止（data/ 保留）
bash scripts/fetch-wheels.sh && sudo bash install.sh          # 升级依赖
```

`restart: unless-stopped` 已配置，NAS 重启会自动拉起。

---

## 三个最常见的坑

1. **URL 忘带 `/mcp`** 或 Bearer 令牌两边不一致 → MCP 端点 401。
2. **端口 8787/8788 被占用** → 改 `docker-compose*.yml` 的 `ports` 左值，同时改 OpenClaw 的 URL。
3. **把端口映射到公网 / Cloudflare Tunnel** → 千万不要。邮箱服务配合完整读写权限，只留局域网。

更多错误（QQ Unsafe Login、Graph 403、Database locked 等）见 `README.md` 第 7 节。

---

## 迁移到另一台飞牛 NAS（把这个压缩包带走）

**包里已自包含，直接带走即可**：全部源码、`wheels/` 38 个离线安装包、Dockerfile / Compose、三份文档、一键脚本，以及不含真实凭据的 `.env.example` 和 `openclaw.example.json`。

**新 NAS 上必须另外准备的东西**（包里没有，也不该有）：

| 项 | 说明 |
|---|---|
| Docker + compose 插件 | 飞牛应用中心装「Docker」，设置 → SSH 启用 |
| `python:3.12-slim` 基础镜像 | 包里只有 pip 依赖，**不含 Docker 基础镜像**；`install.sh` 首次构建仍需拉一次（约 50 MB） |
| 凭据 | QQ 授权码、Azure Client ID、随机 `ACCESS_TOKEN`，现场填进 `.env` |
| Outlook 设备码授权 | 在新 NAS 上跑一次 `auth-outlook` 并用你的微软账号登录，令牌落到新机器的 `data/outlook_token.json` |
| OpenClaw 本体 | 本包是「给 OpenClaw 用的 MCP 服务」，**不含 OpenClaw**；新 NAS 要先装好它，再合并 `openclaw.example.json` 片段 |
| 邮件缓存 | `data/` 不打包，首次 `sync` 自动重建 |

**CPU 架构**：`wheels/` 是 **x86_64** 的，目标飞牛必须同样是 Intel/AMD x86_64。若目标是 ARM 设备，离线 wheels 不通用，改用在线构建（`docker-compose.yml`），或在新机器上重跑 `scripts/fetch-wheels.sh` 生成对应架构的依赖。

**新 NAS 完全离线（连 Docker Hub 都拉不动）时**，在有网的机器上先多做一步，把镜像一起带走：

```bash
bash scripts/export-image.sh       # 生成 mail-mcp-image.tar.gz
# 把 tar.gz 一起拷到新 NAS 的 mail-mcp/ 目录
sudo bash scripts/import-image.sh  # docker load + 启动，全程不联网、不构建
```

**两台并存时别共用凭据文件**：不要复制 `.env` 和 `data/`。`outlook_token.json` 是账号刷新令牌，两台共用容易互相触发刷新导致失效；各填各的 `.env`、各授权一次最稳。

**新 NAS 最短流程**：

```bash
cd <你的Docker目录>/mail-mcp
cp .env.example .env && vi .env
sudo bash install.sh
docker compose -f docker-compose.offline.yml exec mail-mcp python -m app.cli auth-outlook
docker compose -f docker-compose.offline.yml exec mail-mcp python -m app.cli sync
# 最后在新 NAS 的 OpenClaw 里配置 mcp.servers.mail，URL 换成新 NAS 的内网 IP
```

