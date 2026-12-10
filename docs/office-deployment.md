# Office 部署手册

给之后做部署的 AI 会话看：office 的后端、前端、worker 分别在哪、怎么更新、哪些规矩不能破。
命令照抄即可；凡是写着「当前状态」的地方都带日期，动手前先按「核对现状」重新确认。

## 拓扑

| 组件 | 位置 | 分支 | 端口 / 进程 | 日志 |
|---|---|---|---|---|
| 后端（服务器） | `159.138.155.17:/root/ai-computer/office-backend`（`ssh 159.138.155.17`，root） | `office` | uvicorn `app.public_main:app` `0.0.0.0:8015`，2 个 worker；后台进程 `python -m app.workers.run` | `logs/uvicorn.log`、`logs/background.log`、`logs/app.log`、`logs/error.log` |
| 前端（服务器） | `159.138.155.17:/root/ai-computer/office-frontend` | `office`（2026-12-10 起；此前的 `office-meetingos-layout` 改名为 `office`，原来的 `office` 改名为 `office-workshop`，不再维护） | `next start`，`127.0.0.1:3315` | `frontend.log` |
| nginx（服务器） | `/etc/nginx/sites-enabled/office-test` | — | `office-test.hkgai.net` 监听 8081 → `127.0.0.1:3315`；`/api/sessions/*/stream` 与 `/api/users/me/events` 关 `proxy_buffering`、`proxy_read_timeout 24h`；`client_max_body_size 50M`；`set_real_ip_from 100.125.0.0/16` + `real_ip_header X-Forwarded-For` + `real_ip_recursive on`，从右往左跳过负载均衡器取用户 IP，限流才按每个用户计（没有它，所有请求的来源都是负载均衡器）。改前的备份：`/root/office-test.nginx.bak-20261206` | — |
| WhatsApp 桥（服务器） | `159.138.155.17:/root/ai-computer/office-backend/deploy/whatsapp-bridge`，Docker 容器（WAHA，GOWS 引擎，镜像版本固定在 `compose.yaml` 里） | — | `127.0.0.1:3080`；数据目录 `sessions/` | `docker compose logs` |
| Worker | `HKGAI-sandbox`（10.33.7.182，用户 `hkgai`，密码登录，经 `ProxyJump HKGAI-H800`）`~/sandbox/agent-workers/office/` | `agent-worker`：`hkgai-office`；`axon`：`master` | `./scripts/restart_all.sh` 起 5 个 worker + sandbox-reaper | 见该目录 |
| 后端（本地开发） | `hkgai/backend-office` | `office` | `0.0.0.0:8015`，局域网同事也连它 | `logs/uvicorn.log` |
| 前端（本地开发） | `hkgai/frontend/office`（独立 clone） | `office` | `next dev` `:3366`；`.env.local` 指向 `http://localhost:8015` | — |

**共享数据**：本地后端、服务器后端、sandbox worker 用**同一个** Postgres 库 `hkgai_office` 和同一个 Redis（db 3）。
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
5. **部署要用户点头。** 推送、迁移、重启服务器都是对外的动作，每次都要先确认。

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

先确认本地 `office` 已推送，本地检查通过（ruff、ruff format、mypy、pytest）。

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
npm ci                       # package-lock.json 变了才需要；npm ci 会顺带跑 postinstall
PORT=3315 ./serve.sh deploy  # 构建到 .next-staging，再停、换、启
```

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

## office-prod 对象存储（RustFS）

office-prod 的文件（会话附件、交付物、项目与资料库文件、会议录音、技能包）存在 RustFS 1.0.7（S3 兼容），不再用阿里云 OSS；发布的站点（`oss_preview_domain`）不变。旧数据不迁移。

- **寻址**：path-style（`endpoint/bucket/key`），不要设 `RUSTFS_SERVER_DOMAINS`；签名 SigV4，region `us-east-1`。
- **两个桶**：`agent-files`（文件）和 `agent-skills`（技能包），部署前建好（`mc mb` 或 boto3 `create_bucket`）。
- **换掉默认的 `rustfsadmin` 密钥**：`RUSTFS_ACCESS_KEY` / `RUSTFS_SECRET_KEY`。
- **公网地址**：nginx 给 RustFS 一个 HTTPS 域名，且和应用**不同源**（如 `files.<域名>`）——内联预览的 HTML 在这个源上渲染，同源就能冒充应用。它必须公网可达：Office Online 会直接拉签名 URL。nginx 不要改写 `Host`（SigV4 签了它），`client_max_body_size` 不小于上传上限。
- **CORS**：`RUSTFS_CORS_ALLOWED_ORIGINS=<应用的源>`，如 `https://office.example.com`。浏览器会带 `Content-Type` 和 `x-amz-tagging` 两个请求头直接 PUT，并 GET / HEAD / Range 读文件。RustFS 用环境变量配的 CORS 回 `Access-Control-Allow-Headers: *`，两个头都放行；前面若有 nginx 自己答预检，也要放行 `x-amz-tagging`。
- **孤儿上传清理**：浏览器上传的对象带 `lifecycle=orphan` 标签，被会话、排队消息、项目、资料库、录音或反馈引用时后端去掉标签；桶的生命周期规则一天后删掉仍带标签的对象，并清理一天未完成的分片上传。建桶后跑一次（可重复跑，会整体替换该桶的生命周期配置并打印结果）：

```bash
uv run python -m scripts.setup_bucket_lifecycle
```
- **后端 `.env`**：

```bash
s3_endpoint=http://127.0.0.1:9000          # 后端自己访问 RustFS 的地址
s3_access_key_id=…
s3_secret_access_key=…
s3_public_endpoint=https://files.<域名>     # 浏览器拿到的签名 URL 用这个 host
# s3_region=us-east-1
# s3_document_bucket=agent-files
# s3_skill_bucket=agent-skills
```

- 签名 URL 只对签它的 host 和方法有效：用内网地址签的 URL 换成公网 host 会 403，GET 签的 URL 拿去 HEAD 也是 403。
- 已知问题：RustFS 1.0.7 起 GET 变慢（rustfs/rustfs#10137），大文件下载和预览要留意，升级前看这个 issue 的进展。

## office-prod 生产环境（2026-12-10 首次部署）

- **机器**：`ssh office-prod`（189.1.243.8，经 HKGAI-jump），Ubuntu 24.04。RustFS 1.0.7 是 systemd 服务 `rustfs`，配置在 `/etc/default/rustfs`，桶 `office-files` / `office-skills`。
- **代码**：`/root/office-prod/{backend,frontend}`，都在 `office-prod` 分支，用各仓库的只读 deploy key 拉（`~/.ssh/config` 的 `github-backend` / `github-frontend`）。
- **后端**：`cd /root/office-prod/backend && git pull --ff-only && PORT=8015 WORKERS=2 bash scripts/deploy.sh deploy`，`curl 127.0.0.1:8015/api/v1/me` 应为 401。库是华为云 RDS 的 `office`，Redis 是华为云 DCS 的 db 0。
- **前端**：`cd /root/office-prod/frontend && git pull --ff-only`；锁文件变了先 `npx -y npm@12.2.0 ci --registry=https://registry.npmmirror.com`，再 `PORT=3315 ./serve.sh deploy`，看 `/api/release`。
- **nginx**：nginx.org 版，`/etc/nginx/conf.d/`：`office-temp.conf`（应用，`office-temp.hkgai.net`）与 `office-s3.conf`（RustFS，`office-s3.hkgai.net`），都监听 8081，负载均衡做 TLS。不要在这台机器上跑前端的 `deploy/install.sh`。
- **worker**：HKGAI-sandbox 的 `~/sandbox/agent-workers/office-prod/agent-worker`，`../axon` 软链到 `office/axon`，与测试 worker 共用沙箱服务（回收只看自己库里的行）。
- **平台技能**：首次部署时从测试库导入 48 个（原 id、原 key）；桶生命周期已由 `scripts/setup_bucket_lifecycle.py` 配好。
- **对象存储地址**：浏览器拿到的签名 URL 用 `s3_public_endpoint=https://office-s3.hkgai.net`；RustFS 的 CORS 放行 `https://office-temp.hkgai.net` 与 `https://office.hkgai.net`。
- **待办**：两个域名的解析与负载均衡；worker 机器到 RDS / Redis / RustFS 的网络，通了再启动 worker；四个 OAuth 回调地址等正式域名定下再填。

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

## 当前状态（2026-12-09）

- 共享库 `hkgai_office` 在 `c8e2f5a19d47`（2026-12-09 21:52 由服务器后端 `fcca8a0` 的部署执行：`project_work_item.due_date` / `description`，只加两个可空列。此前 `e5b1c7d94a26`（2026-12-09 17:52 由服务器后端 `86cf9a2` 的部署执行：`session.mail_conversation`，在邮件页开始的会话，只加一列、默认 false。此前 `48728c0b2995`（`meeting_trash_favorite`，会议进回收站时记下要还原的收藏），已由同事本地后端执行。此前 `d8a3f6c2b915`（2026-12-09 由服务器后端 `6089bf9` 的部署执行：`library_file.origin_meeting_id`，知识库里的会议文件记下来源会议。此前 `c4f9a2e7d1b3`，2026-12-08 由本地执行：`project.experts` 项目专家，只加一列、默认 `[]`；服务器后端 `9a90bef` 不读它，照常运行。此前 `b3e8d1f4a7c2`，2026-12-08 由服务器后端 `5da83d7` 的部署执行：项目协作——`project_member` / `project_invitation` / `project_work_item` / `project_activity`、`session.work_item_id`、`project_file.origin_library_file_id`；置顶从 `project.pinned_at` 移进 `project_member` 后删掉该列，旧代码读项目会报错，本地后端须在新代码上。此前 `06afc3e65868`（2026-12-08 由本地执行：术语库三张表 `glossary` / `glossary_term` / `glossary_default`，只加表，代码还没提交、服务器后端不读它们；随后把 e-Glossary（2026-06-11 版，119,898 条）以用户 153 的名义存入资料库（library_file 60，改名「术语库.xml」）并公开，是唯一公开的术语库，所以人人翻译都用它。此前 `c4f1d8a2e6b3`（2026-12-08 由本地执行：`skill.sort_order` / `expert.sort_order`，目录顺序；接在 `5d18f1186497` 之后。`5d18f1186497`（`library_file.published_at`，公共资料库）是另一个会话在本地先跑的、代码还没提交，迁移文件已原样收进 `office` 的 `1dc0b5f`，否则任何后端都部署不了；术语库迁移 `06afc3e65868` 的 `down_revision` 已是 `c4f1d8a2e6b3`。随后 `scripts.backfill_official_skill_order --apply` 按 MeetingOS 顺序写入官方技能位置，`upload_skill --origin OFFICIAL --publish` 上架 6 个移植技能（id 141–146）并重传 `hk-translation`（140），`upload_expert` 重载 6 位专家（只带官方技能、各有 sort_order），全部 ready。此前 `47876fe99379`（2026-12-08 已在库里：专家表 `expert`，随后端 `ee01bc5` 部署，`alembic upgrade head` 无事可做。此前 `891a5da67780`：2026-12-08 由本地执行：`skill.description_i18n` 技能页各语言的描述，只加一个可空列；随后 `scripts/backfill_official_skill_copy.py --apply` 给 32 个官方技能写入简繁英三种名称与描述，并以 `scripts.upload_skill --origin OFFICIAL --publish` 上架官方技能 `hk-translation`（粤英翻译，id 140，源文件在 `axon/tools/agent-skills/hkgai-office/hk-translation/`）。此前 `a9aa40dd747b`，同日本地执行（原定由服务器后端的部署执行）：`project.archived_at` 项目归档，只加一个可空列。此前 `d2edddec854d`，2026-12-08 由本地执行：`skill.icon` 技能图标，只加一个可空列；随后 `scripts/archive/backfill_official_skill_icons.py --apply` 给 32 个官方技能写入图标。代码是 `office@4a1f9fe`，服务器后端还在 `858ffce`：旧代码不读这一列，照常运行；部署新代码之前不能回退这个迁移。此前 `1a8f460beee1`，2026-12-08 由本地先执行：`project.skills` 与 `project_mcp_server`。此前 `6e1d4b9a2c07`，2026-12-08 由服务器后端的部署执行：热词表 `meeting_term`。此前 `2be1a7c21a96`，2026-12-07 由本地后端执行：`afce539eaedd` 资料库文件可来自会议、`cfa95eddeee2` 关联会议两张表、`2be1a7c21a96` 纪要旧稿表 `meeting_minutes_backup`，代码于 2026-12-08 随 `90d2570` 提交并部署。此前 `26a7264ba061`，2026-12-07 由服务器后端的部署执行：四张表加 `thinking_effort`，开着思考的会话与定时任务回填为 `high`，随后删掉 `session` / `schedule` 的 `thinking_enabled`；此前同日 `c5d2a8f3e917` 清掉个人邀请码的使用上限）。本地后端要和服务器同一个提交再启动：旧代码读 `thinking_enabled` 会报错。
- Composio 应用连接器在服务器上线（2026-12-05）：后端、前端、worker 都已部署；服务器 `.env` 加了 `connector_authorization_return_url`（备份 `.env.bak-20261205-composio`）。10 个目录项已发布（id 9–18：Google Drive、Docs、Sheets、Calendar、Slides、Tasks，Slack，GitHub，Jira，Confluence）；Linear 没建，目录里已有官方的远程 MCP Linear。同日删除了港會通目录项（id 8，没有用户连接过），目录顺序改为这 10 个在前、原有的在后；邮箱已从连接器页移走（见下）。**还没用真实账号走过授权和智能体调用。**
- 共享库数据（2026-12-08）：`scripts.archive.backfill_connector_catalog_copy --apply` 给 16 个连接器目录项写入简繁英三种说明；删除用户 153 重复的「通用会议概要」模板（`d4d86bb5…`，与 `0e2e190b…` 内容相同，默认模板是公共模板，不受影响）。
- 服务器 nginx：`office-test` 加了取真实 IP 的三行（2026-12-06），后端日志里的来源从负载均衡器变成用户 IP；伪造的 `X-Forwarded-For` 不被采用。
- 服务器后端：`office@fcca8a0`（2026-12-09 21:52 部署，跑了迁移 `c8e2f5a19d47`：待办截止日期与描述；知识库同名冲突「保留两者」；同一文件再次加入项目不记新版本；跨会话文件列表可按 `file_key` 读一个；逐句编辑可整场改讲者名；纪要译文存下后可按语言编辑；自家模型写纪要带会议名称与时间；批量热词说明略过的行。此前同日 20:07 `5b7706a`，无迁移：去掉按 IP 的全局默认限流（只限有装饰器的端点）、限流 Redis 0.5s 超时后回落内存计数、连接器保存时拒绝非法或保留的 header、后台列表搜索统一 `ilike_contains`；同时带上 `543236d` / `b18ad5b` 资料库重命名保留扩展名并按列长截断。此前同日 18:46 `3558d72`：review 整理——会议模型单独的 `meeting_llm_extra_body`（服务器没配 `meeting_llm_base_url`，不用改 `.env`）、`session.updated` 不带状态、纪要保存遇登出照常上报。此前同日 17:52 `86cf9a2`，跑了迁移 `e5b1c7d94a26`：邮件页的历史对话——建会话带 `mail_conversation`，`GET /sessions?mail_conversation=true` 列出；同时带上 `6579bbb` 会议进回收站取消收藏、恢复时还原，`660a463` 纪要不再输出转写行号引用，`3c7e212` 改名 / 置顶 / 移动项目发出 `session.updated`，`1959f17` 同传中途改翻译语言。此前同日 `6089bf9`（2026-12-09 部署，跑了迁移 `d8a3f6c2b915`：会议列表与详情返回 `saved_to_library`；新建已有热词时合并；会议的第一份纪要不论谁写都存档，`meeting_overview_timeout_seconds` 180 → 60；后端自己的模型（会话标题、会议纪要）换成 HKChat 测试网关的 `t2_hkgai-v3_fp8_1m_e10`，`.env` 改了 `llm_base_url` / `llm_api_key` / `llm_model` 并新增 `llm_extra_body={"chat_template_kwargs": {"thinking": false}}` 关掉思考（备份 `.env.bak-20261209-llm`，本地后端 `.env` 同样改过、未重启）。此前同日 `e4e8021`：不限制用量——`usage_limits_enabled` 默认关闭，余额不足不再拒绝、预算执行器不启动（后台日志 `budget enforcer: disabled`）、不查并发任务上限、发消息限流与上传配额；预扣与结算照常记账，余额可为负；无迁移。此前同日 `a908202`：review 整理——邀请锁项目行、归档项目不能改指令与配置、`glossary_category_unknown` / `meeting_matter_self_link`、热词改用 advisory lock；无迁移；这次重启让服务器后端的连接器凭证密钥生效。此前 `dcfaa5d`（2026-12-08 部署：项目专家——项目可配几位专家作为任务候选（迁移 `c4f9a2e7d1b3` 已由本地执行，`alembic upgrade head` 无事可做）。此前同日 `9a90bef`：review 修正——同传不占连接调翻译、事项至少两场、热词并发串行、项目编辑加锁、待办必须带项目、术语分类保留最后一条、成员邮箱只给所有者、开始待办记入动态、读取单个项目文件的接口；无迁移。此前同日 `54c2fa6`：从待办发起任务时待办转为进行中。此前同日 `5da83d7`：项目协作（成员与邀请、角色、计划待办、活动记录，迁移 `b3e8d1f4a7c2`）、QA 修复（纪要翻译、模板副本编号、Gmail 摘要、专家跨语言搜索）、去掉议题分析接口。此前同日 `f01959f`：资料库替换需确认（`replace`）、已公开的文件不可替换或删除（`library_file_published`）、`GET /library/files/{id}` 与 `/preview-url`、术语库输入校验与默认 upsert、会议问答记录 `GET /meetings/{id}/conversation`、邮件详情列出附件；无迁移。此前同日 `0e0d24d`：公共资料库、术语库（页面与 API，迁移 `06afc3e65868` 已在库里，`alembic upgrade head` 无事可做）、HTML 邮件预览（新依赖 `nh3`）。此前同日 `95cc680`：专家与 MeetingOS 对齐——单条消息可引用专家（`expert_id`）、专家不就绪（下架或缺技能）即拒绝，`expert_unavailable` / `session_has_expert`；技能与专家按 `sort_order` 排序；`alembic upgrade head` 无事可做。此前同日 `ee01bc5`：专家——对话以某个角色进行，带上它的指令与技能。此前同日 `63d0b4d`：修复带邮箱新建会话 500（`owned_providers` 把查询结果直接交给 `dict()`）。此前同日 `78dba65`：技能名称与描述按界面语言返回，支持语言加 zh-HK。此前同日 `d6067c1`：项目可归档与恢复，迁移 `a9aa40dd747b`；技能图标 `skill.icon`（同事的 `4a1f9fe`，迁移 `d2edddec854d` 本地先跑过）。此前同日 `858ffce`：项目可设技能与连接器——每轮带上项目技能、新会话默认打开项目连接器，迁移 `1a8f460beee1`（本地先跑过）；邮箱页读信与回复、勾选的邮件交给智能体，新错误 `mail_message_not_found`；热词撞词拒存。此前同日 `90d2570`：我的热词——按词库纠正同传字幕与已结束会议的转写，迁移 `6e1d4b9a2c07`；关联会议、纪要旧稿、资料库文件可来自会议。此前 `a38a1ec`，2026-12-07 部署：思考分四档、按轮记录；极速改为 `HKGAI-V3`，新会话与定时任务默认极速，迁移 `26a7264ba061`。此前同日 `608f5f6`：个人邀请码不再限制邀请人数，迁移 `c5d2a8f3e917`。此前 2026-12-06 `5f4e74f`：丢失的轮次按最后一次上报计费；停止写进轮次由续租读回（迁移 `b3e8f1a6c2d4`）；登录用户的全局限流按用户计。此前同日 `e5820bc`：登录、验证码、注册、重设密码在按账号之外加回按 IP 的限流。此前同日 `0cb1712`：`agent.stopped` 带 `status`、`session.ready` 带 `turn_id`；后台进程的 Redis 有超时、IM 网关不再因 Redis 退出；会议归档结果不明时保留录音；登录与注册按账号限流、Meeting 账号接口 12s 超时；上传超限 413 `file_too_large`；库无变化。此前同日 `6c14db6`：定时任务可以打开邮箱，表 `schedule_mail_account`，每次触发在新会话里打开它们。此前同日 `be98432`：邮箱记下授权失效、跨会话的邮件处理记录 `GET /email-draft-outcomes`；之后同日：发信前先取工具定义，取不到时草稿仍可重试；主题只能一行；没有回音的存草稿按存草稿告知智能体；撤销 Composio 授权不再占着行锁；处理记录不列出 5 分钟内仍在发送中的草稿）。`.env` 的备份在同目录：`.env.bak-20261204`（加 IM 配置之前）、`.env.bak-20261204-whatsapp`（加 WhatsApp 桥配置之前）、`.env.bak-20261205-mail`（加邮箱配置之前）、`.env.bak-20261205-composio`（加 Composio 应用回调之前）。
- 服务器前端：`office@1f1c461`（分支于 2026-12-10 由 `office-meetingos-layout` 改名，服务器检出已改为跟踪 `origin/office`）（2026-12-09 21:53 部署：项目待办截止日期、描述与处理人、看板拖动改状态、新建项目选专家、归档项目只读浏览；知识库「保留两者」、对话文件直接阅读并注明已存入；纪要编辑可预览、译文可单独编辑、改讲者名一并改全部句子、公共模板按界面语言显示、批量热词列出略过的行。此前同日 20:08 `3c92460`：侧栏导航不被挤掉、唯一负责人退出项目先说明、看板五列放得下。此前同日 18:47 `f9d7f55`：review 整理——邮件筛选不误伤搜索、跨标签取消置顶、翻译语言依次保存；「恢复旧稿」移进纪要菜单。此前同日 17:53 `72fa776`：邮件列表头部「历史对话」，邮件对话从侧栏打开到 `/mail/{id}`，`/mail` 不再记上次的对话；同时带上侧栏同步别处的改名 / 置顶 / 移动、即时转写的翻译开关与语言、复制概要模板不再打开编辑。此前同日 `1a78896`（2026-12-09 部署：存入知识库后显示「已存入」；去掉邮件设定里的提问建议；新建已有热词提示「已合并」；技能不再以 /slug 显示在用户消息里。此前同日 `b465180`：去掉邀请页与未用的光线特效（依赖 `ogl`）。此前同日 `70745c4`：review 整理——弹窗统一 `useDialogTarget`、知识库布局照 MeetingOS。此前 `d551848`（2026-12-08 部署：默认繁体——首访不再按浏览器语言选，没有 `NEXT_LOCALE` cookie 的访客一律 zh-HK；之前被自动设过语言的访客保留原值。此前同日 `fb943a8`：项目配置照 MeetingOS 分卡片、项目专家（配置里挑选，输入框「＋ → 专家」只列这几位）、项目任务标出来源。此前同日 `060cbb0`：项目文件整页阅读、头像菜单的外观与皮肤改为子菜单、会议与项目的 review 修正（录音转会议后刷新列表、同传设定离开先确认、资料文件原地重试、已归档项目可退出等）。此前同日 `92f21e5`：同传设置与录制界面对齐 MeetingOS、知识库文件整页阅读、头像菜单照 MeetingOS 重排并隐藏积分、偏好加字号大小。此前同日 `00497ec`：即时同传改为独立页面、未登录打开项目邀请链接的说明页。此前同日 `545701f`：项目协作、全面整理（登录门槛、加载失败与过期提示、统一确认框、命名「智能知识库」）、会议首页对齐 MeetingOS、QA 修复；构建前须删服务器上过期的 `.next/types` 与 `.next-staging/types`（仍指向已删除的路由，类型检查报错）。此前同日 `2309470`：资料库替换确认、取消公开确认、点开即预览、引用资料与附件共用 30 个文件、会议问答跨设备续上、邮件附件列表，连同用户自己的改动与同事的 `0ad0391`。此前同日 `edc9dd4`：邮箱页左侧列表可拖动调宽；回复草稿（不带主题）的卡片不再不显示。此前同日 `d3e86f2`：会议「议题」改为问答、公共资料库、术语库页、HTML 邮件预览；构建前删了服务器上过期的 `.next/types`（仍指向已删除的 topics 路由，类型检查报错）。此前同日 `1dba0f6`：专家与 MeetingOS 对齐——输入框「＋ → 专家」、消息下「已启用专家」、页头专家菜单换专家即新对话、不就绪的专家禁用并说明；分支之后的 `bcba409` 只挪了两行错误文案与一行注释，未重新部署。此前同日 `91e3d1a`：专家页与「开始对话」，侧栏「专家·技能·连接器」一个入口（同事的 `0bec0ff` / `b0012c3` / `91e3d1a`）；MeetingOS 对齐第一批——上传整页、会议列表确认与成功提示、侧栏顺序与命名（概要模板、智能知识库、IM机器人）、详情工具栏下载纪要 / 下载音频带文字；自动化任务卡片三列。此前同日 `ec830ea`：技能、连接器页切换语言后重新加载；精选技能里粤英翻译替换周报；技能图标加 `languages`。此前同日 `92d627c`：会议详情的文案与布局照 MeetingOS（纪要工具栏、原地重新生成纪要、转录标签与关联会议同一行、导出签字留档、点卡片播放）；项目归档与恢复；每个技能有自己的图标（同事的 `388b76c`）。此前同日 `546ad18`：邮箱页改为左侧邮件列表、右侧对话，侧栏「我的邮箱」；项目中心与项目设置（模板、技能、连接器）；自动化任务按状态筛选；技能、连接器页布局对齐 MeetingOS（同事的 `fcd9dfa`）。此前同日 `38fefe0`：邮箱工作台首版。此前同日 `9f8ff1b`：长标题不再撑宽会议卡片。此前同日 `156fc6f`，服务器从 `office` 切到这个分支：我的热词页与「按热词校正」、侧栏「任务 / IM」改名「任务 / 频道」、同事的导航页头部与贴边布局调整。此前 `office@b71bd5b`，2026-12-07 部署：会议页布局向 MeetingOS 对齐——详情页左栏纪要、右栏「逐字稿 / 议题」，纪要头部操作直接可见，列表行与详情页可导出 Markdown、存入资料库。此前同日 `f88b41f`：思考深度按钮在宽屏上以模型名开头「HKGAI V3 · 思考 · 中」；同日先部署了同事的 `9e9e1d9`（统一工具页交互并修复焦点裁切）。此前同日 `6f57953`：思考深度按审查整理——切换的保存依次发出、命名统一、无障碍修正。此前同日 `274ac38`：默认改为「中」。此前同日 `9c2331a`：去掉模型选择，改为思考深度四档滑杆。此前 2026-12-06 `bffb2fe`：补 `cross_site_request` 文案。此前同日 `606d8cc`，第一次用 `serve.sh deploy` 部署：一轮只由 `agent.stopped` 结束；拦截跨站写请求（经公网地址验证：本站 204、他站 403）；首次发送不再重复建会话；分享页凭证过期回到输入密码。此前同日 `9951d4c`：Outlook 提示去掉「改用个人帐户」。此前同日 `8a388cd`：定时任务表单里「去连接邮箱」在新标签页打开、保存只发仍连接的邮箱；Outlook 未连接时提示组织帐户可能需要管理员批准；邮箱页第 6 个示例「把会议纪要发给参会人」。此前同日 `0455d18`：定时任务表单可选邮箱，`/mail` 页「每日邮件简报」模板，定时任务弹窗加宽一档；`d516bd3`：邮箱独立成 `/mail` 页面，侧栏「邮箱」；输入框里单独的「邮箱」开关，默认关闭；连接器页不再有邮箱。之后同日：授权失效时草稿卡片给出「前往邮箱重新连接」，输入框「邮箱」按钮带红点，处理记录「未能确认」悬停说明，zh-HK 邮箱用词统一）。其他分支不再维护。
- 邮箱连接器在服务器上线（2026-12-05）：
  - 服务器 `.env` 有 Composio 的四项，key 与两个授权配置 id 和本地是同一个项目；回调是 `https://office-test.hkgai.net/api/mail-accounts/callback`；
  - Gmail、Outlook 都已开放。邮件草稿（智能体拟稿、用户点了才发）在后端经 Gmail 真实验证过发信、存草稿、回复，以及带附件的发信和存草稿；Outlook 还没用真实邮箱测过（含附件）；
  - sandbox worker 现为 `hkgai-office@d656260`（2026-12-09 20:10 更新：连接器 header 不能覆盖 Host 等保留字段、SSRF 拒绝本地 NAT64 与 SIIT 地址；5 个 worker 与 reaper 逐个重启后正常。此前同日 18:50 `72836b9`：项目工具里的会话标题与成员名压成一行，同样重启过。此前 `760d42b`（2026-12-09 15:01 更新：review 整理——项目指令防越界、术语逐处匹配、定时任务只挂可用的项目；同时让 `mcp_credential_encryption_key` 在 worker 上生效。axon 仍 `875009c`。5 个 worker 与 reaper 逐个重启后正常。此前 `2b6c4f8`（2026-12-08 更新：项目成员可读彼此的会话、项目按成员资格校验；术语工具串行执行；`create_schedule` 的邮箱参数改名 `mailbox_ids`；`restart_all.sh` 改回逐个重启。axon 无变化。5 个 worker 与 reaper 逐个重启后正常。此前 `9df18e7`，同日更新：翻译用术语库的官方译名——沙盒 harness 每轮带 `find_official_terms` / `check_official_terms`，直接读共享库的术语表；同时带上 `7f0a07e` 起专家的角色设定进系统提示；随后重传 `hk-translation`（140）加入「官方译名」规则与 `references/official-terms.md`，仍为 PUBLISHED；5 个 worker 与 reaper 重启后正常，从 sandbox 读到术语库）、axon `master@875009c`（此前 `008dc9f`，axon `138a7cb`：2026-12-07 更新：按轮读取思考深度；`models.toml` 加了 `HKGAI-V3`（`hkgai-api1` 上的 `t2_hkgai-v3_fp8_1m_e10`，按档位发 `chat_template_kwargs.reasoning_effort`）与看图用的 `hkgai-v3-vision`，`.env` 的 `default_vision_model_id` 改为 `hkgai-v3-vision`，改前备份为 `models.toml.bak-20261207`、`.env.bak-20261207`。此前同日 `faf691c`：读不懂的停止原因按用户取消处理，不再让整轮续租失败。此前 2026-12-06 `421fe50`：丢失的轮次按最后一次上报计费、续租读回停止；`2f8a1f1`：`agent.stopped` 带 `status`；租约 120s；最终写入重试三分钟；会话流写入失败即暂停 5s；停机先等在跑的轮次跑完，最多 300s。此前同日 `4aee9c4`：定时任务按会话里打开的那个邮箱绑定，连接器或邮箱在这一轮里被断开就不创建；没打开邮箱却要收发邮件时，智能体请用户在输入框下方打开。此前同日 `397d6d0`：`create_schedule` 可以带上会话里打开着的邮箱；`cdcc266`：读信撞上授权失效时标记邮箱，提示去「邮箱」页；之后同日：主题只能一行，附件路径须为绝对路径，Outlook 的 403 只有授权类错误码才算失效）。它的 `.env` 在这之前没有 `composio_api_key`，所以服务器上的邮件工具此前从未启用；现已加上（备份 `.env.bak-20261205-mail`）。浏览器里的草稿卡片和 Outlook 读信还没在服务器上实测；`/mail` 页面（模板、处理记录、需要重新连接的状态）也还没在浏览器里走过。
- **HKGAI-V3 改走 HKChat 测试网关（2026-12-09 14:46）**：`HKGAI-V3` 与 `hkgai-v3-vision` 的 `api_model` 改回 `t2_hkgai-v3_fp8_1m_e10`，provider 换成新加的 `hkchat-test-api`（`https://test-new-api.hkchat.app/v1`，密钥只在服务器的 `models.toml` 里）；`hkgai-api1` 不动，deepseek-v4-flash 等仍走它。这个网关把思考放在 `reasoning` 字段，axon 两种字段都读，回传 `reasoning_content` 也接受。改前备份 `models.toml.bak-20261209-v3new`，5 个 worker 与 reaper 重启后正常，重启后第一轮已走通。此前 11:43 因 `api1.hkgai.net` 上的 V3 504，这两行临时指向 `t2_deepseek-v4-1-flash_fp8_1m`（备份 `models.toml.bak-20261209-v3down`）。
- 连接器凭证加密（2026-12-09）：之前 office 从没配过 `mcp_credential_encryption_key`，需要授权或 token 的连接器（如 Notion 的 OAuth）一保存就 500，前端只显示「出现错误，请重试」。现已生成 office 自己的一把，写进服务器后端、本地后端、sandbox worker 三处 `.env`，三处相同（各有备份 `.env.bak-20261209-mcpkey`；worker 原来那一行是从 agent-workshop 复制来的另一把，已替换，office 库里没有用它加密的数据）。**服务器后端已于 2026-12-09 随 `a908202` 的部署重启生效；sandbox worker 已于 2026-12-09 15:01 重启生效；本地后端还没重启。**以后换钥匙，库里已加密的连接器凭证都会读不出。
- 服务器没有部署 office 的管理后台（`app.admin_main`）。
- IM 机器人在服务器上线：
  - 服务器 `.env` 有 `im_credential_encryption_key`（与本地同一把，账号的凭证是用它加密的）和 `im_gateway_enabled=true`；
  - **IM 网关只在服务器上跑**。本地 `.env` 里 `im_gateway_enabled` 保持关闭，也不要再单独起网关；
  - 还没有用真实的微信、企业微信账号在服务器上验证过收发。
- WhatsApp 在服务器上线（2026-12-04）：
  - 桥是 `deploy/whatsapp-bridge` 里的容器 `whatsapp-bridge-whatsapp-bridge-1`（WAHA `gows-2026.11.1`），只监听 `127.0.0.1:3080`；它的 API key 的哈希在该目录的 `.env`，key 本身在后端 `.env` 的 `im_whatsapp_bridge_api_key`；
  - 部署后验证过：后端经桥向 WhatsApp 要到了真实的二维码，放弃后桥上不留会话；
  - 真实账号实测过的：扫码能连上（那个账号没有被要求通行密钥；被要求的连不了）；桥重建后会话自己恢复；事件里消息所在的对话写在 `from` 上、`to` 为空，识别已按此修正。解绑后桥上的会话随之删除。**修正后还没有确认**：给自己发的消息能否起任务、答复能否发回；
  - 桥配了设备名 `HKGAI Office`（客户端类型 Chrome），只对之后新关联的设备生效；
  - 本地没有配桥，所以本地页面上没有 WhatsApp。
  - **网关清扫还没有在服务器上验证**：扫码后不等页面连上就关掉，过一个多小时到两小时（要连续两次清扫都没人认领），桥上的会话应被删除、手机「已关联的设备」里那一项随之消失。看 `docker exec … curl localhost:3000/api/sessions?all=true` 或手机上的设备列表；
  - 微信登录现在只跟随 `qq.com` 下的 HTTPS 地址：若真实扫码报平台不可达，先看 `logs/background.log` / 后端日志里 `not a WeChat address` 后面实际给的主机。
