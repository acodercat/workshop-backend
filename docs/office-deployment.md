# Office 测试环境部署手册

测试环境 office-test：访问地址 **https://office-test.hkgai.net**，服务器 **159.138.155.17**。本文写它的后端、前端、worker 分别在哪、怎么更新、哪些规矩不能破。生产环境见 [office-prod-deployment.md](office-prod-deployment.md)，两套环境不共用任何数据。

命令照抄即可。「当前状态」一节带日期，只写现状，不记历史（历史看 git log）；动手前先按「核对现状」重新确认，部署后更新它。

## 拓扑

| 组件 | 位置 | 分支 | 端口 / 进程 | 日志 |
|---|---|---|---|---|
| 后端（服务器） | `159.138.155.17:/root/ai-computer/office-backend`（`ssh 159.138.155.17`，root） | `office` | uvicorn `app.public_main:app` `0.0.0.0:8015`，2 个 worker；后台进程 `python -m app.workers.run` | `logs/uvicorn.log`、`logs/background.log`、`logs/app.log`、`logs/error.log` |
| 前端（服务器） | `159.138.155.17:/root/ai-computer/office-frontend` | `office`（2026-12-10 起；此前的 `office-meetingos-layout` 改名为 `office`，原来的 `office` 改名为 `office-workshop`，不再维护） | `next start`，`127.0.0.1:3315` | `frontend.log` |
| nginx（服务器） | `/etc/nginx/sites-enabled/office-test` | — | `office-test.hkgai.net` 监听 8081 → `127.0.0.1:3315`；`/api/sessions/*/stream` 与 `/api/users/me/events` 关 `proxy_buffering`、`proxy_read_timeout 24h`；`client_max_body_size 50M`；`set_real_ip_from 100.125.0.0/16` + `real_ip_header X-Forwarded-For` + `real_ip_recursive on`，从右往左跳过负载均衡器取用户 IP，限流才按每个用户计（没有它，所有请求的来源都是负载均衡器）。改前的备份：`/root/office-test.nginx.bak-20261206` | — |
| WhatsApp 桥（服务器） | `159.138.155.17:/root/ai-computer/office-backend/deploy/whatsapp-bridge`，Docker 容器（WAHA，GOWS 引擎，镜像版本固定在 `compose.yaml` 里） | — | `127.0.0.1:3080`；数据目录 `sessions/` | `docker compose logs` |
| 对象存储（服务器） | RustFS 1.0.7，systemd 服务 `rustfs`；配置 `/etc/default/rustfs`，数据 `/data/rustfs0`（系统盘） | — | `:9000`；nginx `sites-enabled/office-test-s3` 把 `office-test-s3.hkgai.net`（8081）原样转给它 | `journalctl -u rustfs` |
| 发布的站点（服务器） | nginx `sites-enabled/office-test-sites` | — | `office-test-sites.hkgai.net`（8081）按路径读桶 `office-sites` | — |
| Worker | `HKGAI-sandbox`（10.33.7.182，用户 `hkgai`，密码登录，经 `ProxyJump HKGAI-H800`）`~/sandbox/agent-workers/office/` | `agent-worker`：`hkgai-office`；`axon`：`master` | `./scripts/restart_all.sh` 起 5 个 worker + sandbox-reaper | 见该目录 |
| 后端（本地开发） | `hkgai/backend-office` | `office` | `0.0.0.0:8015`，局域网同事也连它 | `logs/uvicorn.log` |
| 前端（本地开发） | `hkgai/frontend/office`（独立 clone） | `office` | `next dev` `:3366`；`.env.local` 指向 `http://localhost:8015` | — |

**共享数据**：本地后端、服务器后端、sandbox worker 用**同一个** Postgres 库 `hkgai_office`、同一个 Redis（db 3）和同一套 RustFS 桶。
- 后端 `.env` 的 `db_uri` 指向 `192.168.8.71:5432/hkgai_office`（本地与服务器相同，本地需要连着内网 / VPN）。
- Redis：服务器后端用 `127.0.0.1:6380/3`；本地后端用 `159.138.155.17:6380/3`；sandbox 经 `10.33.4.105` 访问同一套 Postgres / Redis。
- 账号密码只在各自的 `.env` 里。**不要打印 `.env` 的值**，查看时只看键名，或者把 `://user:pass@` 打码。

同一台服务器上还有别的部署，**一律不要碰**：`ai-computer/axon-backend`（:8005）、`ai-computer/axon-frontend`（:3301）、`ai-computer/open-backend`（:8007、:8008）、`ai-computer/hkgai-workshop-website`（:3000）、`/root/EPD-api`。`scripts/deploy.sh` 只认本目录的进程（`own_pids`），所以在 `office-backend` 里运行它不会动到别的部署；但手工 `kill`、`pkill` 会。

## 不能破的规矩

1. **一个库，多个后端。** 本地和服务器的后端读写同一个库，所以两边必须是同一个提交、同一个 alembic head。
   - 新迁移只跑一次，由新代码来跑。
   - 库升级以后，旧代码执行 `alembic upgrade head` 会报 `Can't locate revision ...`。所以只要本地新代码跑过迁移，服务器就要尽快部署同一个提交。
2. **`identity_credential_encryption_key` 三处一致**：本地后端、服务器后端、sandbox worker。这把钥匙一换，所有人都会被登出，worker 也读不了会议。
3. **推送前先 `git fetch`。** 同事也往前端 `office` 推代码，只做 fast-forward，不 force push。
4. **IM 网关和 WhatsApp 桥只在一处部署，就是服务器。** 平台只允许一个账号一条连接；桥的 `sessions/` 目录里是所有用户关联设备的密钥，丢了每个人都要重新扫码，要和数据库一起备份。本地要调试时先和用户确认，并且同一时间只留一处。
5. **部署要用户点头。** 推送、迁移、重启服务器都是对外的动作，每次都要先确认。重启 worker 会中断在跑的对话，即使用户说了「全部部署」，重启前也要单独问一句。
6. **部署前不跑测试。** 检查在开发和 review 时做；部署只做推送、部署和部署后的存活检查。

## 核对现状（每次部署前）

```bash
# 本地：要部署的提交已经推上去了
git -C hkgai/backend-office fetch -q && git -C hkgai/backend-office status -sb | head -1
git -C hkgai/frontend/office fetch -q && git -C hkgai/frontend/office status -sb | head -1

# 服务器：各自在哪个分支和提交，后端进程是否在
ssh 159.138.155.17 'cd /root/ai-computer/office-backend && git branch --show-current && git log -1 --oneline && PORT=8015 bash scripts/deploy.sh status;
  cd /root/ai-computer/office-frontend && git branch --show-current && git log -1 --oneline && PORT=3315 ./serve.sh status'

# 共享库在哪个迁移版本（本地查，用本地新代码）
cd hkgai/backend-office && uv run --no-sync alembic current
```

## 部署后端

先确认要部署的提交已推到 `office`。

```bash
ssh 159.138.155.17
cd /root/ai-computer/office-backend
git pull --ff-only
PORT=8015 WORKERS=2 bash scripts/deploy.sh deploy   # 停 web + 后台 → uv sync --locked → alembic upgrade head → 起 web + 后台
PORT=8015 bash scripts/deploy.sh status
```

- `PORT` / `WORKERS` 必须带上，脚本的默认值是 8005 / 6，那是另一个部署的端口。
- 迁移若已由本地新代码跑过，`alembic upgrade head` 什么都不做。
- 配置项改名时，先检查服务器的 `.env` 有没有覆盖旧名字，有的话一起改。只看键名：`grep -oE '^[a-z_]+=' .env`。
- **部署 `session_turn.cancel_reason` / `interim_reported_at` 那一版时（迁移 `b3e8f1a6c2d4`）**：先部署后端（跑迁移，加两个可为空的列），再更新 worker；新 worker 续租时要读写这两列，库里没有它们会续租失败，所有在跑的轮次都会丢。旧 worker 与新后端并存无妨。
- **部署「一轮只由 `agent.stopped` 结束」那一版时**：`agent.stopped` 带上 `status`（`COMPLETE` / `FAILED` / `CANCELLED`），`agent.error` 只是一张错误卡片，失败的一轮是卡片之后再来一个 `status=FAILED` 的结束。依次换 worker、后端、前端，前端最后、紧跟在后：新前端要求 `agent.stopped` 带 `status`，旧 worker 与旧后端发的不带；旧前端照旧在 `agent.error` 处收尾，与新的 worker、后端并存无妨。

验证：

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8015/api/v1/sessions   # 401 = 起来了（要登录）
tail -n 50 logs/uvicorn.log logs/background.log
.venv/bin/alembic current                                                     # 与本地 head 一致
```

## 部署前端

```bash
ssh 159.138.155.17
cd /root/ai-computer/office-frontend
git fetch
git checkout office   # 2026-12-10 起 office 即原来的 office-meetingos-layout
git pull --ff-only
npx -y npm@12.2.0 ci --registry=https://registry.npmmirror.com   # package-lock.json 变了才需要；会顺带跑 postinstall
# 服务器 Node 22 自带的 npm 10 读不了 npm 11+ 写的锁文件（报 Missing … from lock file），所以用 npm 12；
# 锁文件里的下载地址是 npmmirror，npm 12 默认拒绝配置之外的源，必须带 --registry。
# ci 会先清空 node_modules：装失败时线上进程还在、但已不能重启，要装好并 serve.sh deploy 后才算恢复。
rm -rf .next/types .next-staging/types   # 见下
PORT=3315 ./serve.sh deploy  # 构建到 .next-staging，再停、换、启
```

- **构建前删掉旧的 `.next/types`**：`tsconfig.json` 把 `.next/types` 也纳入类型检查，那是正在服务的旧构建生成的路由类型。代码里删掉过任何一个 API 路由，旧类型就还指着它，新构建报 `Cannot find module '…/route.js'` 而失败（旧服务不受影响）。这个目录只在构建时用，运行中的服务不读它，删掉安全，新构建会重新生成。
- 不要在服务运行时 `npm run build`：它原地重写 `.next`，正在服务的页面会报错。`deploy` 构建失败时旧服务原样不动；换上之后有问题，`PORT=3315 ./serve.sh rollback` 回到上一个构建（再跑一次撤销）。

- `.env.production` 里有 `BACKEND_API_URL=http://localhost:8015`。Next.js 只在启动时读 env，改了 env 就要 restart。
- `PORT=3315` 必须带上。`serve.sh` 默认是 3301，那是 axon-frontend 的端口。
- 验证：`curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3315/` 返回 200，`/api/sessions` 返回 401。另外用浏览器打开 `office-test.hkgai.net` 看一眼。

## 部署 WhatsApp 桥

WhatsApp 不由后端直接连，而是经过一个单独的服务：WAHA 容器（GOWS 引擎），我们叫它「桥」。它替每个用户保持着 WhatsApp 的连接和密钥，后端只是它的客户端。配置在仓库的 `deploy/whatsapp-bridge/`，英文说明在同目录的 `README.md`。

**只在服务器上部署一份。** 没有配桥的部署（比如本地）页面上不出现 WhatsApp，不影响别的功能。

### 首次部署

先部署后端，让服务器上有 `deploy/whatsapp-bridge/` 这个目录，然后：

```bash
ssh 159.138.155.17
cd /root/ai-computer/office-backend/deploy/whatsapp-bridge

# 生成一把 key：后端拿原文，桥只存它的 SHA-512。不要把 key 打印到屏幕或日志里。
umask 077
KEY=$(python3 -c "import secrets; print(secrets.token_hex(32))")
HASH=$(python3 -c "import hashlib,sys; print(hashlib.sha512(sys.argv[1].encode()).hexdigest())" "$KEY")
echo "WAHA_API_KEY=sha512:$HASH" > .env

# 把地址和 key 写进后端的 .env（先备份）
cd /root/ai-computer/office-backend
cp -p .env .env.bak-$(date +%Y%m%d)-whatsapp
printf 'im_whatsapp_bridge_url=http://127.0.0.1:3080\nim_whatsapp_bridge_api_key=%s\n' "$KEY" >> .env

# 起桥（第一次要拉镜像，约 750MB），再重启后端让它读到新配置
cd deploy/whatsapp-bridge && docker compose up -d
cd /root/ai-computer/office-backend && PORT=8015 WORKERS=2 bash scripts/deploy.sh deploy
```

前端不需要为它单独做什么：页面上有哪些平台是后端说了算。

### 验证

```bash
cd /root/ai-computer/office-backend
K=$(grep '^im_whatsapp_bridge_api_key=' .env | cut -d= -f2-)

ss -ltn | grep ':3080 '                                             # 只应监听 127.0.0.1:3080
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3080/api/sessions          # 401：不带 key 被拒
curl -s -H "X-Api-Key: $K" http://127.0.0.1:3080/api/server/version                  # 版本号，engine 是 GOWS
curl -s -H "X-Api-Key: $K" 'http://127.0.0.1:3080/api/sessions?all=true'             # 每个已关联的账号一个会话
```

要确认后端真的能经桥拿到二维码，用后端自己的代码试一次（建一个会话、取到码、再删掉，不留东西）：

```bash
PYTHONPATH=. .venv/bin/python - <<'PY'
import asyncio
from app.integrations.im.protocol import Platform
from app.services.im import platforms

async def main():
    connect = platforms.spec_for(Platform.WHATSAPP).connect
    challenge = await connect.begin()
    print("拿到二维码，长度", len(challenge.qr_content))
    await connect.abandon(challenge.handle)

asyncio.run(main())
PY
```

最后用真实账号在 `office-test.hkgai.net` 的「IM 机器人」页扫码，在 WhatsApp 里给自己发一条消息。

### 改配置或升级

- 改 `compose.yaml`（比如设备名）或升级镜像版本后：`git pull`，再在 `deploy/whatsapp-bridge` 里 `docker compose up -d`。容器会重建，中断十几秒；已关联的会话在 `sessions/` 里，不会丢，网关会自动把通道重新连上。
- **镜像版本是固定的**（`compose.yaml` 里的 `devlikeapro/waha:gows-<版本>`）。升级就是改这个版本号。WhatsApp 的协议会变，新版本等于换了一套实现，升级前先看 WAHA 的更新日志，升级后按上面的步骤验证一遍。
- 设备名（手机「已关联的设备」里显示的名字）只在关联的那一刻取，已经关联的设备不会跟着变。

### 要知道的

- **`sessions/` 就是所有用户的 WhatsApp 关联。** 里面是每个关联设备的密钥，不进 git。丢了，每个人都要重新扫码。和数据库一起备份。
- **只发布在本机回环地址上。** WAHA 自己会监听容器的所有网卡，没有选项可关，`compose.yaml` 把它只映射到 `127.0.0.1`。不要用主机网络模式跑它。
- **桥能看到用户的全部聊天。** 关联设备会收到账号的所有消息。会话建的时候关掉了消息、群组、聊天、标签的存储，后端只取用户「给自己发消息」的那一个对话，其余当场丢弃，但消息确实经过这个进程。
- **停掉桥**（`docker compose down`）会让所有 WhatsApp 账号的通道断开，页面上显示正在重试；桥回来后网关自己接上。
- **key 要换的话**：按「首次部署」重新生成，同时改桥的 `.env` 和后端的 `.env`，然后重建桥、重启后端。已关联的会话不受影响。

## 邮箱连接器（Gmail / Outlook）

后端和 worker 的 `.env` 都要有 Composio 的项目 key（`ak_…`，同一把）。只有后端需要另外几项：

```bash
# 后端 .env
composio_api_key=ak_…
composio_gmail_auth_config_id=ac_…
composio_outlook_auth_config_id=ac_…
mail_authorization_return_url=https://office-test.hkgai.net/api/mail-accounts/callback
# worker .env
composio_api_key=ak_…
```

- 两个 `auth_config_id` 每个 Composio 项目只建一次：`uv run python -m scripts.create_mail_auth_configs`，把打印的两行抄进 `.env`。本地和服务器用同一个项目就共用这两个 id。
- Outlook 只申请 `Mail.Read`、`Mail.ReadWrite`、`Mail.Send`、`User.Read`、`offline_access`（写在脚本的 `_SCOPES` 里）。Composio 的默认还会要日历、联系人、Teams 聊天和邮箱设置，用不上，又让授权页多出几行。现有的配置已于 2026-12-06 用 `PATCH /api/v3.1/auth_configs/{id}` 收窄；已连接的帐户保留原来的授权，重连时才换成新的。
- 学校或公司的微软帐户（如 HKBU）常被组织设成「需要管理员批准」：微软的授权页会直接拦下，我们改不了。这样的用户只能请组织管理员批准 Composio - Outlook，或改用个人帐户；「邮箱」页的 Outlook 卡片在未连接时提示这一点。
- 共用一个 Composio 项目的前提是两边连的是同一个库（现在都是 `hkgai_office`）：授权挂在 `hkgai-office:{用户 id}` 名下，同一个库里用户 id 才不会撞。哪天服务器换了自己的库，就要给它单独建一个 Composio 项目。
- `mail_authorization_return_url` 必须是用户浏览器能打开的前端地址，本地是 `http://localhost:3366/api/mail-accounts/callback`。
- 任何一项没配，连接器页就不出现邮箱；不影响其它功能。

## Composio 应用连接器（Google 全家、Slack、研发类，只读）

用同一个 Composio 项目 key。后端另加一项回调地址，没有它（或没有 key）目录里就不出现这些应用：

```bash
# 后端 .env
connector_authorization_return_url=https://office-test.hkgai.net/api/connectors/composio/callback
# 本地是 http://localhost:3366/api/connectors/composio/callback
```

每个应用的授权配置 id 存在它的目录项上，不进 `.env`。目录项用脚本建，每个 Composio 项目每个应用只建一次（会在 Composio 里建一个托管授权配置、取它的 logo，写入的目录项**默认不发布**）。共享库上建一次，本地和服务器就都有：

```bash
cd backend-office
for args in \
  "googledrive|Google Drive" "googledocs|Google Docs" "googlesheets|Google Sheets" \
  "googlecalendar|Google Calendar" "googleslides|Google Slides" "googletasks|Google Tasks" \
  "slack|Slack" "github|GitHub" "jira|Jira" "confluence|Confluence"; do
  uv run python -m scripts.manage_connector_catalog add-composio \
    --toolkit "${args%%|*}" --name "${args#*|}"   # 可加 --name-i18n "zh-CN=…" --category 名称
done
uv run python -m scripts.manage_connector_catalog list          # 应用显示为 composio:<toolkit>
uv run python -m scripts.manage_connector_catalog publish --toolkit googledrive
```

- Linear 不建 Composio 目录项：目录里已有远程 MCP 的 Linear（OAuth，已发布），两个都在会出现两张 Linear 卡片。
- 工具只取 Composio 标为只读（`readOnlyHint`）且不带 `destructiveHint` 的，连上时写进 `tools_preview`，worker 只放行这里面的工具。每个工具的 schema 每一步都在模型的上下文里，所以一个应用有上限：Composio 标为常用（important）的排前面，其余按 Composio 的顺序补满（上限与各应用的数目见 `app/services/connector/composio.py#_MAX_APP_TOOLS`）。
- **先部署再发布**：旧代码（服务器后端、worker）不认得没有 URL 的连接器，有人连上这种连接器后，旧后端列他的连接器会出错。所以服务器后端和 worker 都换上新代码之前，不要发布这些目录项，本地也不要去连。
- **部署共用授权流程那一版（`composio_grants`）时**：进行中的授权（邮箱和应用连接器）存在 Redis 里的键名变了，部署那一刻正停在授权页的用户回来会看到「授权已过期」，重新连接即可；旧键 10 分钟后自然过期。

## 对象存储（RustFS）

文件（会话附件、交付物、项目与资料库文件、会议录音、反馈图片）、技能包和发布的站点都存在测试服务器上的 RustFS（S3 兼容），2026-12-11 起不再用阿里云 OSS。生产环境另有一套（`office-s3.hkgai.net`），密钥不同、数据不通，不要混用。

| 桶 | 内容 | 谁用 |
|---|---|---|
| `office-files` | 文档、会话文件、资料库、项目文件、会议录音 | 后端、worker |
| `office-skills` | 技能包（含平台技能 `official/…`、`system/…`） | 后端、worker |
| `office-sites` | `publish_site` 发布的站点，`{slug}/…`，对象匿名只读（不能匿名列目录） | worker 写，nginx 读 |

- **访问**：path-style（`https://office-test-s3.hkgai.net/<桶>/<key>`），SigV4，region `us-east-1`。密钥 `office` 对 `office-*` 桶有全部权限，别的桶一概不能访问；只写在各处的 `.env` 里。
- **谁用哪个地址**：服务器后端读写走 `s3_endpoint=http://127.0.0.1:9000`，给浏览器的签名链接走 `s3_public_endpoint=https://office-test-s3.hkgai.net`（签名链接只对签它的 host 有效，内网地址签的换成域名会 403）。本地后端和 sandbox worker 不在这台机器上，两项都用 `https://office-test-s3.hkgai.net`（本地后端只配 `s3_endpoint`）。
- **配置项**（后端与 worker 同名）：`s3_endpoint`、`s3_access_key_id`、`s3_secret_access_key`、`s3_document_bucket=office-files`、`s3_skill_bucket=office-skills`、`site_base_url=https://office-test-sites.hkgai.net`；后端另有 `s3_public_endpoint`，worker 另有 `s3_site_bucket=office-sites`。worker 的配置不接受未知项，`.env` 里留着 `oss_*` 会起不来。
- **跨域**：`/etc/default/rustfs` 的 `RUSTFS_CORS_ALLOWED_ORIGINS` 只有 `https://office-test.hkgai.net`，所以本地开发页面（`:3366`）直传文件会被浏览器拦下；要测上传就把开发地址加进去并 `systemctl restart rustfs`。
- **孤儿上传清理**：浏览器直传的对象带 `lifecycle=orphan` 标签，被会话、排队消息、项目、资料库、录音或反馈引用时后端去掉标签；`office-files` 的生命周期规则一天后删掉仍带标签的对象，并清理一天未完成的分片上传。规则已装好（2026-12-11）；重装用 `uv run python -m scripts.setup_bucket_lifecycle`（整体替换该桶的生命周期配置并打印结果）。
- **发布的站点**：nginx `sites-available/office-test-sites`（照生产的 `office-sites.conf`）把 `/{slug}/` 读成桶里的 `{slug}/index.html`，只放行 GET、丢掉查询串，每个页面加 `Content-Security-Policy: sandbox …`，站点之间、站点与应用互相读不到。站点里不能用根路径引用，也没有 localStorage / cookie。
- **磁盘**：数据直接在系统盘上（2026-12-11 剩约 32G，RustFS 占 558M），大批数据进来前先看 `df -h /`。
- **从 OSS 迁来的数据**：只迁 office 库里引用到的对象（OSS 的桶与别的部署共用，不能整桶搬），key 不变、逐个核对过大小：文档 `metaseq-computer` → `office-files` 2206 个约 515 MB，技能包 `axon-skills` → `office-skills` 52 个约 5 MB，站点 `axon-preview` → `office-sites` 26 个（`session_site` 的每个 slug 下全部对象，共 50 个）。旧站点在聊天记录里的链接仍是 OSS 上的旧地址；空间页列出的是新地址。
- **迁移脚本** `/root/office-oss-to-rustfs.py`：从库里读出引用的 key 与站点 slug，OSS 密钥取自 `.env.bak-20261211-s3`，RustFS 密钥与库取自当前 `.env`；已有且大小相同的跳过，可重复跑，最后报告各类数量，以及 OSS 上已不存在的、站点页面里有根路径引用的。

  ```bash
  uv run --no-project --with oss2 --with boto3 --with 'psycopg[binary]' python /root/office-oss-to-rustfs.py
  ```
- 已知问题：RustFS 1.0.7 起 GET 变慢（rustfs/rustfs#10137），大文件下载和预览要留意。

## 更新 worker（只在 agent-worker 有改动时）

```bash
# 经 HKGAI-H800 跳转，密码登录；本机没有 sshpass，用 SSH_ASKPASS + ControlMaster（socket 放短路径，如 /tmp/claude-1000/sbx）
cd ~/sandbox/agent-workers/office
git -C agent-worker pull --ff-only && git -C axon pull --ff-only
cd agent-worker && ~/.local/bin/uv sync --frozen
PATH=$HOME/.local/bin:$PATH nohup ./scripts/restart_all.sh > logs/restart_all.log 2>&1 < /dev/null &
# 之后随时看进度，所有 worker 都 alive 才算完：
tail -n 20 logs/restart_all.log; ./scripts/worker.sh status
```

- **要等多久**：所有 worker 同时重启，每个先排空自己手上的轮次（最长 `shutdown_drain_seconds`，300 秒），排空就立刻起来，空闲的几秒内就回来。整个过程取决于最慢的那个，最坏约 10 分钟（`worker.sh` 的 `STOP_GRACE_SECONDS`）。排空期间这个 worker 不接新的轮次，新消息会排队等到有 worker 起来。
- **必须用 `nohup` 跑**：前台跑时 SSH 一断脚本就停，正停在「停了还没起」的 worker 会一直停着。断开过的话，用 `./scripts/worker.sh status` 查，停着的用 `./scripts/worker.sh start <名字>` 起来。
- `restart_all.sh` 用 `uv` 起进程。经非交互 SSH 执行时 PATH 里没有 `~/.local/bin`，脚本会先把 worker 全停掉、再起不来（`setsid: failed to execute uv`），所以必须像上面这样带上 PATH。

worker 的 `.env` 与 `models.toml` 不进 git：库和 Redis 走 `10.33.4.105`，`identity_credential_encryption_key` 必须和后端一致。

### 换模型

- **worker**：改 `agent-worker/models.toml`，provider 管地址和密钥，`[models.<id>]` 的 `api_model` 是网关上的模型名。改前 `cp -p models.toml models.toml.bak-<日期>-<说明>`，改完用 `.venv/bin/python -c 'import tomllib; tomllib.load(open("models.toml","rb"))'` 校验，再重启 worker 才生效。
- **后端**（会话标题、会议纪要）：改 `.env` 的 `llm_base_url` / `llm_api_key` / `llm_model`，再重启后端。`meeting_settings.model` 为空时会议也用 `llm_model`。
- 密钥用标准输入传给远端脚本写进文件，不要出现在命令行或输出里；查看时只看键名或打码。
- HKChat 网关（`test-new-api.hkchat.app`）在 Cloudflare 后面：Python `urllib` 默认的 User-Agent 会被 403（`error code 1010`），自己写脚本探测时要设一个 User-Agent。

## 语音输入上线检查

- 前后端配套发布：`/api/speech/transcribe` 收原始 `audio/wav`（16 kHz 单声道，默认上限 2 MiB，即 `speech_max_audio_bytes`），不走附件上传；nginx 沿用现有的请求体上限（测试 50M、生产 200M），不需要单独配置。外层网关不能缓存、留存或采集语音请求体和转写响应。
- `speech_recognize_url`（完整的 HTTPS 地址，含路径）和 `speech_recognize_api_key` 只配在后端环境。缺任一项时不会向服务商发录音，可用来停用转写，不影响文字输入。转写请求只将短音频和随机请求 ID 交给 HKGAI OpenSpeech；不转交账号、会话或项目数据。应用服务不归档原始录音，转写结果不缓存；用户主动发送后才走普通消息流程。
- 默认每个 API worker 两路（包含上传和转写），每用户每分钟 20 次。按所有 API worker 的总数乘以 `speech_max_in_flight_per_worker` 估算最高并发，再按供应商共享 Key 的实际配额留余量；这不是跨实例的全局配额。预发用合成音频压测饱和和恢复，同时观察普通消息发送的延迟和错误率。
- 公网启用前确认服务商的录音和转写保留期、删除机制和允许处理的数据类别，并向用户明确说明录音会发送给 HKGAI OpenSpeech。未确认前不要为真实用户配置生产 Key。

## 排查

- **页面样式错乱，但代码没问题**：dev 服务器的 Turbopack 缓存没跟上。删 `.next` 再重启。目录移动或改名以后也要删。
- **`Can't locate revision '<id>'`**：库比代码新，说明这份代码落后了，部署新代码即可。不要去改 `alembic_version` 表。
- **接口 401**：没登录或会话失效，正常。**503 `identity_provider_unavailable`**：Meeting 连不上，不是登出。
- **流式输出卡住**：先查 nginx 那两个 SSE location 的 `proxy_buffering off`。
- **定时任务不触发、排队消息不发、IM 不回、会议录音一直「归档中」**：先看后台进程还在不在（`PORT=8015 bash scripts/deploy.sh background status`）。没有任何守护进程会把它拉起来，挂了就 `PORT=8015 bash scripts/deploy.sh background start`，再看 `logs/background.log` 末尾是什么把它带走的。
- **WhatsApp 扫码时一直转圈或提示平台连不上**：先看桥是否在跑（`docker ps | grep whatsapp-bridge`），再按「部署 WhatsApp 桥 → 验证」逐条试。桥的日志：在 `deploy/whatsapp-bridge` 里 `docker compose logs --tail 100`。
- **WhatsApp 扫了码但提示二维码过期**：可能是这个账号被 WhatsApp 要求通行密钥，这种账号目前连不了。
- **WhatsApp 连上了，给自己发消息没反应**：看 `logs/background.log` 里有没有 `im gateway: account <id> channel down`；没有的话，是消息没被认成用户自己的对话，规则在 `app/integrations/im/whatsapp/events.py`。
- **限流把一群人当成一个人（大家一起被 429）**：看 `logs/uvicorn.log` 里请求的来源，若是 `100.125.x.x`，说明 nginx 的取真实 IP 那三行丢了（见「拓扑」的 nginx 一行）。
- **端口被占**：先用 `ss -ltnp | grep :<端口>` 看清是谁，确认是 office 自己的进程再停。

## 当前状态（2026-12-12）

| 部分 | 现在跑的 | 部署时间 |
|---|---|---|
| 服务器后端 | `office@8f62281` | 2026-12-12 18:29，无新迁移 |
| 服务器前端 | `office@414a8a5` | 2026-12-12 18:34（ooxml-ui 2.16，锁文件变了，跑过 npm ci） |
| sandbox worker | `hkgai-office@6430ff8`，axon `master@875009c` | 2026-12-11 20:22 重启，5 个 worker + reaper |
| 共享库 `hkgai_office` | `e5b9c2d4f781`（head） | — |

**存储已切到 RustFS（2026-12-11 20:19 起）**：三处都跑在 S3 代码与 `s3_*` 配置上，阿里云 OSS 不再使用。切换前最后一次补拷多了 1 个文档。`office-test-sites.hkgai.net` 已经通过负载均衡指到本机，迁来的站点能打开。本地后端（8015）要在拉到新代码后重启。

**配置**

- 模型：后端与 worker 都走 HKChat 测试网关 `https://test-new-api.hkchat.app/v1` 的 `t2_hkgai-v3_fp8_1m_e10`。后端 `.env` 带 `llm_extra_body={"chat_template_kwargs": {"thinking": false}}`；worker 的 `HKGAI-V3` 与看图用的 `hkgai-v3-vision` 都在 provider `hkchat-test-api` 上（密钥只在 `models.toml` 里），`deepseek-v4-flash` 等仍走 `hkgai-api1`。
- worker 沙箱：`sandbox_cpu=1`、`sandbox_cpu_request=250m`、内存 `1Gi`。
- 加密密钥：`identity_credential_encryption_key` 与 `mcp_credential_encryption_key` 在服务器后端、本地后端、sandbox worker 三处相同；`im_credential_encryption_key` 在服务器与本地后端相同。换钥匙会让库里已加密的数据读不出。
- IM 网关只在服务器开（`im_gateway_enabled=true`），本地保持关闭；WhatsApp 桥只在服务器（容器 `whatsapp-bridge-whatsapp-bridge-1`，WAHA `gows-2026.11.1`，设备名 `HKGAI Office`）。
- 邮箱（Gmail / Outlook，经 Composio）与 Composio 应用连接器（目录项 id 9–18）已上线，回调是 `https://office-test.hkgai.net/api/...`。
- 服务器没有部署管理后台（`app.admin_main`）。
- 语音输入：服务器后端 `.env` 没有配 `speech_recognize_url` / `speech_recognize_api_key`，所以测试环境的听写是关着的；本地后端配了。
- 服务器后端 `.env` 的备份在同目录：`.env.bak-20261204`、`.env.bak-20261204-whatsapp`、`.env.bak-20261205-mail`、`.env.bak-20261205-composio`、`.env.bak-20261209-llm`、`.env.bak-20261209-mcpkey`、`.env.bak-20261211-s3`；worker 的在 `agent-worker/`：`models.toml.bak-*`、`.env.bak-*`。

**还没用真实账号验证的**

- Outlook 读信与发信（含附件）；Gmail 已验证过发信、存草稿、回复与附件。
- Composio 应用连接器的授权与智能体调用。
- 微信、企业微信的收发。
- WhatsApp：给自己发的消息能否起任务、答复能否发回；网关清扫（扫码后不等连上就关掉，一两个小时后桥上的会话应被删除）。微信登录只跟随 `qq.com` 下的 HTTPS 地址，扫码报平台不可达时先看日志里 `not a WeChat address` 后面的主机。
