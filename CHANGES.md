# 变更记录

## 0.1.9 — 邮件详情空状态居中

**问题**：右侧详情面板的「选择一封邮件」那块内容**整体贴左**，右边空出一大片（1600 宽下内容中心 x≈803，面板中心 x≈1103，偏左 300px）。

**根因**：初始 HTML 里 `#detail` 自己就带着 `class="empty-state"`，而 `.detail-card>#detail{display:flex;align-items:stretch;…}`
（为了邮件正文 iframe 撑满而加的）**把它自己的 `display:grid;place-items:center` 覆盖掉了** →
`.empty-card` 作为 flex 子项在左端按 `max-width:340px` 定宽，于是永远贴左。

**改法**：
- `#detail` 不再带 `empty-state` 类，空状态改成它内部的子元素（结构跟 `resetDetail()` 生成的一致，
  之前刷新页面和点关闭后的两种结构终于统一了）
- 新增 `.detail-card>#detail>.empty-state{flex:1 1 auto;width:100%}`，让空状态铺满详情区，
  自身 `place-items:center` 才能真正居中（顺带垂直方向也居中了）

**验证**：1600 宽下 `.empty-card` 中心 x=1103 = 面板中心 x=1103（原来 803）；390 宽下
中心 x=190 = 面板中心 x=190；打开/关闭详情、Esc、取消的行为回归测试全部通过。

## 0.1.8 — 邮件详情可以关掉了

**问题**：点开一封邮件后，列表那行会变蓝、底部出现批量操作条，但**没有任何办法关掉详情**
——点批量条的「取消」只清勾选，蓝色高亮（`selected`）还在，详情也不消失，看起来像卡住了。

**改法**：
- 「邮件详情」标题右侧新增 **✕ 关闭** 按钮（未打开邮件时 `hidden` 隐藏），点它回空状态
- `resetDetail()` 现在会**一并清掉列表里的 `.sel` 蓝色高亮**并刷新「已选 N」
- 批量条「取消」的语义改成**全清**：勾选取消 + 正在看的详情也关掉（符合用户预期）
- 加 **Esc 关详情**（在输入框/文本域里打字时不生效，避开误关）

**验证**（390×844 与 1440×900 都跑过）：打开→`✕关闭`→详情回空状态、`.sel` 归零、批量条收起；
再打开→勾选→点「取消」→同样全清；Esc 同样生效。

## 0.1.7 — 手机端顶栏改用汉堡菜单（桌面不动）

**问题**：≤1120px 时 `.nav` 变成横向滚动条，手机上 5 个按钮被压到 62~68px，
标签全被省略号截成「01 收」「02 智」「03 撰」——等于没有导航。

**改法**：只在 `@media(max-width:720px)` 里动手，桌面（≥720px）CSS 一个字没改。

- `.sidebar` 变一行：左侧品牌、右侧新增的 `.nav-toggle`（汉堡按钮，桌面 `display:none`）
- `.nav` 变成绝对定位的浮层抽屉（品牌栏下方、左右各留 10px、圆角 + 阴影），
  `body.nav-open` 时展开，自带淡入动画；打开时 `body{overflow:hidden}` 锁背景滚动
- 抽屉里有半透明遮罩（`body.nav-open::before`），点遮罩任意处 / 点菜单项 / 按 Esc 都收起；
  汉堡图标切换成 ✕；窗口拉宽超过 720px 自动收起
- 菜单项改成整行 `width:100%`、`padding:12px 14px`，标签不再省略号

**验证**：390×844 下关闭态顶栏 65px（只有品牌 + 汉堡），打开态抽屉 370×279、
5 项各 49px 高、文字完整；点「智能分类」正确切页并自动收抽屉；1440×900 下
汉堡按钮 `display:none`、侧栏仍是原来的 190px 竖排导航。

## 0.1.6 — 修复 Outlook token 刷新把整个 Web 拖死（Failed to fetch）

**现象**：网页能打开，但 `/api/status`、`/api/accounts` 一直不返回，浏览器报 `Failed to fetch`；
而 `/api/mails`、`/api/todos` 仍是 3~6ms 正常返回。

**根因**：`GraphTokenManager.get_token()` 在**持有全局 RLock** 的情况下调用
`msal.acquire_token_silent()`，而 MSAL 默认**不给网络请求设超时**。当 accesstoken 过期、
到 `login.microsoftonline.com` 的 TCP 连接被黑洞（国内常见，实测重传 13 次、挂了几十分钟）时，
这把锁被长期占用 → 所有读 Outlook 状态的接口全部排队卡死。

**修复**：

1. `get_token()` 给 MSAL 传 `timeout=12`（一路传给底层 requests），网络不通时最多等 12 秒；
   异常统一转成 `TokenError`，不再往上抛裸网络异常。
2. 刷新失败后进入 **90 秒冷却**：冷却期内直接返回上次的错误文案，不再每个请求都去撞墙。
3. `has_token()` / `status()` 改成**非阻塞取锁**（最多等 0.5 秒），抢不到就返回上次缓存结果
   —— Web 查授权状态永远不会被刷新请求拖住。
4. 前端 `api()` 加 **25 秒 AbortController 超时**，超时提示「请求超时（25 秒没响应）」，
   不再是浏览器原生的 `Failed to fetch`。
5. `status()` 多返回 `last_error`，方便在页面上看出「授权在、但刷新失败」和「授权没了」的区别。

**验证**：`/api/status`、`/api/accounts` 从「无限挂起」变成 3~7ms 返回；
Outlook 连接测试 1.5 秒成功（`jiayi6274@outlook.com`）；并发 3 轮 status+accounts 均在 6ms 内。

## 0.1.5 — 打磨：返回结构一致、AI 结果夹取、非 root 运行、Web 批量操作与 CI

这一版没有改架构，全部是“能用但还差点意思”的地方。共 4 组：

### 一致性 / 正确性

1. **`get_mail` 的 `recipients` 类型不一致**：缓存命中返回数组，缓存未命中走 provider 时
   `Mail.to_dict()` 把它拼成逗号串。现在两边都是数组，调用方不用写两套兼容。
2. **AI 整理结果不夹取**：模型给出 `priority: 99` / `-3` 或自创分类（“法律”）时，
   看板会多出奇怪的分组、排序也会乱。新增 `triage.normalize_item()`：
   分类不在 8 个白名单内→`其他`，优先级夹到 1-5，`action_items` 统一成字符串数组。
3. **`counts()` 不返回 0 封账号**：账号配好但还没同步时，Web“缓存统计”直接缺一块。
   现在传账号列表时会补 0。

### 安全 / 健壮

4. **容器以 root 运行** → 现在镜像自建 `app`(uid 10001)，`docker/entrypoint.sh` 以 root
   启动只做一件事（把 `/data` 属主改成 app），然后 `setpriv` 降权执行主进程。
   实测 `docker top` 里 PID 1 的 USER 是 `10001`，`/data` 属主同步变更。
5. **附件落盘无上限** → 新增 `MAX_ATTACHMENT_MB`（默认 50）。超过只返回元信息 + 原因，
   不写盘、也不把 base64 塞给模型。
6. **令牌留在 URL** → 带 `?token=` 进入时，令牌存 localStorage 后立刻 `history.replaceState`
   把地址栏抹干净（不再进浏览器历史 / 访问日志）。
7. **错误在 MCP 协议层不算错**：`safe()` 以前把异常变成 `{"ok": false}` 但仍算调用成功，
   模型得自己读字段才知道失败。改成抛 `ToolError`，客户端收到 `isError=true`。
   （`ai_triage_apply` 的“模型输出不是合法 JSON”仍作为正常结果返回 `ok:false`，
   那是业务校验而不是工具崩了。）

### Web 工作台

8. **文件夹筛选**：账号选定后从 `/api/folders` 拉真实文件夹（可读名），列表按文件夹过滤。
9. **批量操作**：每封左侧勾选 + 全选，可批量标记已读 / 未读 / 移动到指定文件夹 / 删除，
   后端新端点 `POST /api/batch`（逐封执行，单封失败不影响其他，返回 成功/失败 计数）。
10. **附件下载**：点附件名直接下载到本机（`GET /api/attachment`，支持 Authorization 头与
    `?token=`）；旁边的「存到服务器」才落到容器数据卷。
11. 列表项现在会显示所属文件夹，多账号/多文件夹时不再分不清。

### 工程

12. **GitHub Actions CI**（`.github/workflows/ci.yml`）：从仓库自带 `wheels/` 离线装依赖，
    跑 `compileall` + 49 个单元测试。不联网、不碰真实邮箱。
13. `get_attachment` 落盘前 `mkdir -p`，数据卷被手动清过也能自愈。

### 已验证

- 49/49 单元测试通过；镜像重建后容器以 uid 10001 运行；`/data` 属主 `app:app`
- 真实邮箱：`/api/batch` 标记已读 2/2 成功；`?folder=其他文件夹/邮件归档` 过滤命中；
  附件接口：带 token → 400（附件不存在，符合预期）、无 token → 401；
  未知批量操作 → 400；MCP 侧 `delete_mail` 无 confirm、附件名错误均返回 `isError`

---

## 0.1.4 — 全量体检：缓存对账、文件夹名一致化、Outlook 侧接口对齐、可重跑的单元测试

这一版没有新功能，全部是「自己检查自己」挖出来的真问题。起点是两条现象：
Web 上显示 87 封而服务器只有 85 封；`test_connection` 不传 `account` 直接报字段缺失。

### 修复

1. **缓存只增不减：服务器上删掉的信永远留在本地（阻塞级）**
   - 现象：`test_connection` 报 `inbox_count: 85`，Web 缓存统计却是 87。
   - 根因：增量同步只拉 `UID > 上次位点` 的新邮件，**不会发现别处删掉的信**，
     `mails` 表里那些行永远停在 `deleted=0`。
   - 修法：同步时复用已有的 `read_states()`（本来就是一次 `UID SEARCH ALL` + 批量 `FLAGS`），
     拿到服务器当前全量 UID 集合后调新增的 `db.prune_missing()` 做对账；
     只处理 `synced_at <= 本轮同步开始时间` 的行，避免误删本轮刚写入的记录。
   - 安全阀：`read_states()` 以前在 `SEARCH` 失败时返回 `{}`，那会被对账理解成
     「服务器一封都没有」→ 把缓存全删光。现在改成抛 `ProviderError`，上层跳过对账。
   - `sync` 返回值新增 `pruned` 字段。

2. **中文文件夹：缓存里存原始名、配置里用可读名，两边对不上**
   - 现象：`其他文件夹/邮件归档` 在配置里是中文，但库里存的是 `&UXZO1mWHTvZZOQ-/...`；
     结果按文件夹搜索搜不到，针对该文件夹的 `prune_missing` 永远匹配 0 行（对账形同虚设）。
   - 修法：`sync` 只在连 IMAP 时用原始名，写缓存统一用可读名（`label`）；
     新增 `db.normalize_folder_labels()`，启动时把历史数据里的原始名改写成可读名，
     并同步重建 `mail_id` / FTS 索引 / triage 关联（id 里编码着文件夹，不改会变成两条记录）。
   - 解码/编码/加引号三个函数抽到 `app/imap_name.py`，缓存层也能用，不用为一个解码
     去 import 整个 provider（会拖出 imaplib / bs4）。

3. **`imap_utf7_decode()` 处理不了名字里的 `&`**
   - `A&B` 编码后是 `A&&B`，解码回来还是 `A&&B`；根因是编码用了 RFC 不认的 `&&`，
     解码用正则 `&([^-]*)-` 又会把 `&-`（RFC 规定的「字面 &」）和后面的编码段搅在一起。
   - 修法：编码按 RFC 输出 `&-`；解码改成逐字符扫描，遇到 `&-` 整体消费。
     `广告&促销` 这类名字现在能正确往返。

4. **Outlook 侧接口与 service 不一致（潜在阻塞）**
   - `GraphProvider.sync()` 没有 `folder` 参数，而 `service.sync()` 统一按 `folder=` 调用 →
     一旦启用 Outlook，同步直接 `TypeError`；且它硬编码 `inbox` 路径，多文件夹形同无效。
   - 修法：补 `folder` 参数并真正用于 `/me/mailFolders/{id}/messages`；统一缓存里的文件夹名。
   - `GraphProvider.move/delete` 原来只回 `moved_to`，service 拿不到 `new_folder` 就把本地记录
     标成已删除（邮件在本地凭空消失到下次同步）。现在返回 `new_folder` + `new_ref`（Graph 新 id），
     本地缓存直接搬迁。

5. **`test_connection` 必须传 `account`**
   - 改成 `account=""` 可省略，留空则逐个账号测、合并返回；指定账号时行为不变（兼容 Web 页）。

6. **AI 整理结果不校验 `mail_id`**
   - 模型编造的 id 会被直接写进 `triage` 表，看板出现无标题幽灵条目。
   - 修法：`db.save_triage()` 先查 `mails` 表，只写真实存在的 id；返回值改为
     `{"saved": n, "skipped": [...]}`，`ai_triage_apply` 一并透出 `skipped`。

7. **看板会显示已删除邮件的整理结果**
   - `triage_board()` 的 `LEFT JOIN ... WHERE m.deleted = 0 OR m.deleted IS NULL`
     把「找不到邮件」的孤儿行也放进来了。改成 `JOIN` + `deleted = 0`。

8. **杂项**
   - Web/MCP 的令牌比较改用 `hmac.compare_digest`（原来是 `!=`，存在时序侧信道）。
   - QQ 附件接口在取不到原文时，从「附件不存在」改为明确的「找不到这封邮件（可能已被移动或删除）」。
   - `QQ_ENABLED` / `OUTLOOK_ENABLED` 不写也能用：填了账号+授权码（或 `AZURE_CLIENT_ID`）就自动启用，
     避免「配置都填了但账号列表是空的」这种低级坑。
   - `sync` 单个账号抛非 `ProviderError` 时不再带崩整轮（结果里带 `类型: 消息`）。

### 新增

- `tests/test_core.py`：43 个离线单元测试，不联网、不碰真实邮箱。
  覆盖 mail_id 往返（中文/空格）、modified UTF-7 往返（含 `&`）、`quote_mailbox`、
  地址解析（Python 3.12 空串坑）、COPYUID 解析、缓存对账、文件夹名归一化、
  triage 校验/看板、只读与 confirm 闸门、Outlook 接口契约、配置自动启用。
  跑法：`python -m unittest discover -s tests`

### 已验证（真实 QQ 邮箱，测试机 `wjyy-proxy`）

- 42/42 单测通过；离线镜像重建、容器重建后稳态运行
- `test_connection` 不传参数 → `{"ok":true,"accounts":{"qq":{..."inbox_count":85}}}`
- `sync_mail` → `synced:0, pruned:3`，缓存与服务器对齐为 **85 封收件箱 + 1 封归档 = 86**
- 归档文件夹现在能按中文名搜到（修复前 0 条）
- 20 个工具逐个实调：读类全通；写类只验闸门（`delete_mail` 无 `confirm` 被拒、`mark_read` 幂等）
- `ai_triage_apply` 回写 + 看板刷新正常；非法 JSON / 编造 id 都被拦下

---

## 0.1.3 — 写路径全面跑通：发信/标记/移动/删除，外加文件夹级同步

上一版只验证了「读」。这一版把写路径（发信、回复、标记已读、移动、删除）逐个在真实 QQ 邮箱上跑通，
过程中又挖出 6 个 bug。写权限（`READ_ONLY=false`）从这一版开始实测可用。

### 修复

1. **`send_mail` 永远失败（阻塞级）**
   - 现象：返回 `QQ SMTP 发信失败: {}`，看不出任何原因。
   - 根因：`getaddresses()` 自 Python 3.12 起走严格解析（CVE-2023-27043 修复），
     传入空字符串会导致整个字段被判定非法：`getaddresses(["a@b.com", "", ""])` 返回 `[('', '')]`，
     收件人变成空列表，`send_message(to_addrs=[])` 抛 `SMTPRecipientsRefused({})`——错误信息就是一对空花括号。
   - 修法：新增 `parse_addresses()`，先丢弃空值再解析；`_to_mail` 解析收件人、`reply` 解析发件人同改。
   - 另：`_send_raw` 现在对「无收件人 / 认证失败 / 收件人被拒 / 其他 SMTP 错误」分别给出可读信息。

2. **文件夹名中文乱码 + 命令直接崩**
   - `list_folders` 返回的是 modified UTF-7 原始名，用户看到的是 `&UXZO1mWHTvZZOQ-`。
   - 新增 `imap_utf7_decode()`（显示用）与 `imap_utf7_encode()`（回传给服务器用）。
     imaplib 只接受 ASCII 参数，直接传中文名会抛
     `UnicodeEncodeError: 'ascii' codec can't encode characters`。
   - 新增 `resolve_folder()`：可读名 / 原始名都接受，统一解析成服务器认的原始名。

3. **带空格的文件夹名直接被服务器拒**
   - `Deleted Messages` 这类名字必须加引号：imaplib 的 `select/copy/store` 都不会替你加，
     实测报 `[CLIENTBUG] UID parameters. Check syntax`。
   - 新增 `quote_mailbox()`，select/copy/move 全部经过它。

4. **`expunge()` 会删掉别人的邮件（安全级）**
   - 原实现 `client.expunge()` 会把该文件夹里**所有**带 `\Deleted` 的邮件永久清除，
     包括用户在网页版/手机上标了删除还没清的那些。
   - 改为 `UID EXPUNGE <uid>`（UIDPLUS），只清自己那一封；
     服务器不支持 UIDPLUS 时退回「只打标记 + 明确提示」，绝不裸 expunge。

5. **移动后引用失效，再操作就 NONEXISTENT**
   - IMAP 规定 MOVE 后 UID 会变。原代码移完不更新本地引用，后续标记/移回全部报
     `[NONEXISTENT] Mails not exist`。
   - 改成：服务器支持 `MOVE` 时用原子 MOVE（不再产生 `\Deleted` 中间态）；
     新 UID 优先从 `COPYUID` 响应解析，拿不到（QQ 的 MOVE 就不给）就同步源/目标文件夹、
     再按 `Message-ID` 重定位，返回 `new_mail_id` 供后续调用。

6. **只能同步收件箱**
   - 新增 `SYNC_FOLDERS`（默认 `INBOX`；`*` = 所有可选文件夹；也可写可读中文名），
     `sync_state` 改成按 `账号:文件夹` 分开记录，已读状态也按文件夹各自修正。

### 验证（真实 QQ 邮箱：INBOX 87 封 + 归档）

- 发信 → 同步能收到（`synced:1`）→ 搜到 → 删除进回收站 → 缓存同步移除
- `mark_read(true/false)` 双向生效，`read_state_fixed` 能纠正本地漂移
- 跨文件夹移动：INBOX →「其他文件夹/邮件归档」→ 用返回的 `new_mail_id` 标记已读（证明新 UID 有效）
  → 移回 INBOX → 删除，全链路通过
- 移动用中文文件夹名可用（走 `resolve_folder` + UTF-7 编码）
- 删除只影响目标那一封，未触碰其他 `\Deleted` 标记
- 最终状态：INBOX 87 封（全已读）+ 归档 1 封（服务器端本就是未读），缓存与服务器一致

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
