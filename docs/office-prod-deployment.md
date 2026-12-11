# office-prod 生产环境部署手册

生产环境 office-prod：访问地址 **https://office.hkgai.ai**，服务器 **189.1.243.8**（`ssh office-prod`，经 HKGAI-jump，root 密码登录）。2026-12-10 首次部署。本文写生产环境的组成、首次部署做了什么、之后怎么更新。测试环境（office-test）见 [office-deployment.md](office-deployment.md)，两套环境互不共用数据。

**生产的任何改动（推送 `office-prod` 分支、改配置、重启）都要用户明确要求，每次先问。**

文中不写任何密码与密钥：它们只在各机器的 `.env` / `/etc/default/rustfs` 里。

## 拓扑

```
浏览器 ─HTTPS→ 华为云 ELB（TLS）─HTTP→ office-prod:80 nginx
                                        ├─ office.hkgai.ai（及 office-temp.hkgai.net）→ 前端 :3315 → 后端 :8015
                                        ├─ office-s3.hkgai.net    → RustFS :9000
                                        └─ office-sites.hkgai.net → RustFS 桶 office-sites（发布的站点）

后端 ── 华为云 RDS（库 office）、华为云 DCS Redis（db 0）、RustFS（127.0.0.1:9000）
worker（HKGAI-sandbox）── 同一个 RDS / Redis / RustFS，沙箱服务与测试 worker 共用
```

| 组件 | 位置 | 说明 |
|---|---|---|
| 机器 | `ssh office-prod`（189.1.243.8，经 HKGAI-jump） | Ubuntu 24.04，8 核 / 30G；内网 IP 192.168.22.17 |
| 后端 | `/root/office-prod/backend`，分支 `office-prod` | uvicorn :8015（2 workers）+ 后台进程，`scripts/deploy.sh` 管理 |
| 前端 | `/root/office-prod/frontend`，分支 `office-prod` | Next :3315，`serve.sh` 管理；`.env.production` 只有 `BACKEND_API_URL=http://127.0.0.1:8015` |
| 对象存储 | RustFS 1.0.7，systemd 服务 `rustfs` | 配置 `/etc/default/rustfs`，数据 `/data/rustfs0`；桶 `office-files`（文件）、`office-skills`（技能包）、`office-sites`（发布的站点，对象匿名只读） |
| WhatsApp 桥 | Docker，`backend/deploy/whatsapp-bridge` | WAHA，`127.0.0.1:3080`，账号数据在 `sessions/` |
| nginx | nginx.org 1.31，`/etc/nginx/conf.d/` | `office-temp.conf`、`office-s3.conf`、`office-sites.conf`、`elb-real-ip.conf` |
| 数据库 | 华为云 RDS PostgreSQL 18，库 `office` | 只有华为云 VPC 内可达 |
| Redis | 华为云 DCS，db 0 | 只有华为云 VPC 内可达，免密 |
| worker | HKGAI-sandbox `~/sandbox/agent-workers/office-prod/agent-worker`，分支 `office-prod` | `../axon` 软链到 `../office/axon`，与测试 worker 共用 axon |

## 首次部署做了什么

### 1. 代码

- 三个仓库的 `office-prod` 分支：文件存储从阿里云 OSS 换成 S3（RustFS，boto3、path-style、SigV4）；worker 的 `publish_site` 仍走 OSS。
- 孤儿上传按 S3 标准做法清理：浏览器直传签上 `x-amz-tagging: lifecycle=orphan`，文件被引用时去掉标签；`office-files` 的生命周期规则删除仍带标签、超过 1 天的对象，并清理 1 天未完成的分片上传。
- Meeting 服务地址改为 `https://hkmeeting.ai`。

### 2. 机器准备

- 装了 Node 22（NodeSource）、uv（装到 `/usr/local/bin`）、nginx（后改为 nginx.org 版本）。
- 为 `workshop-backend`、`workshop-frontend` 各加了一把**只读** deploy key，私钥在 `/root/.ssh/deploy_{backend,frontend}`，`/root/.ssh/config` 里的别名是 `github-backend` / `github-frontend`。

### 3. 后端

1. `git clone -b office-prod github-backend:acodercat/workshop-backend.git /root/office-prod/backend`
2. `.env` 以测试环境后端为底，改动如下：
   - `db_uri`、`redis_url` 指向华为云 RDS / DCS；
   - 去掉 `oss_*`，加 `s3_endpoint=http://127.0.0.1:9000`、`s3_public_endpoint=https://office-s3.hkgai.net`、`s3_access_key_id`、`s3_secret_access_key`、`s3_document_bucket=office-files`、`s3_skill_bucket=office-skills`；
   - `meeting_service_url=https://hkmeeting.ai`；
   - 新生成 `secret_key` 与 `identity_` / `im_` / `mcp_credential_encryption_key`（worker 用同样的 identity 与 mcp 两把）；
   - 四个回调地址指向应用域名（首次部署时是 `https://office-temp.hkgai.net`，2026-12-10 改为 `https://office.hkgai.ai`）：`/api/connectors/oauth/callback`、`/api/connectors/client-metadata`、`/api/mail-accounts/callback`、`/api/connectors/composio/callback`；
   - `im_gateway_enabled=false`，不配 WhatsApp 桥；
   - 大模型、SMTP、Composio 沿用测试环境的配置。
3. `uv sync`，`uv run alembic upgrade head`（空库，建到 `a4d8c1e07b36`）。
4. 平台技能：从测试库导出 `user_id IS NULL` 的 48 行 `skill`（原 id），技能包从 OSS `axon-skills` 按原 key 复制到 `office-skills` 并核对大小，再把 `skill.id` 序列设到最大值。用户数据一概不迁。
5. `uv run python -m scripts.setup_bucket_lifecycle` 给 `office-files` 装上生命周期规则。
6. `PORT=8015 WORKERS=2 bash scripts/deploy.sh deploy`。

### 4. 前端

```bash
git clone -b office-prod github-frontend:acodercat/workshop-frontend.git /root/office-prod/frontend
cd /root/office-prod/frontend
echo 'BACKEND_API_URL=http://127.0.0.1:8015' > .env.production
npx -y npm@12.2.0 ci --registry=https://registry.npmmirror.com   # 锁文件需要 npm 12
PORT=3315 ./serve.sh deploy
```

### 5. RustFS 与 nginx

- RustFS 的 IAM 用户 `office` 只对 `office-*` 桶有权限。
- `RUSTFS_CORS_ALLOWED_ORIGINS="https://office-temp.hkgai.net,https://office.hkgai.net,https://office.hkgai.ai"`，改完要 `systemctl restart rustfs`。
- `office-temp.conf`：应用，SSE 两个接口不缓冲、超时 24 小时；`client_max_body_size 200M`，与 200 MiB 的上传上限一致。
- `office-s3.conf`：按 RustFS 的 nginx 指南，原样透传 `Host`（SigV4 签了它），上传下载不缓冲、不限大小。
- 三个站点都监听 80（ELB 转发到 80；最初是 8081，后来改了），`X-Forwarded-Proto` 固定为 https（TLS 在 ELB 上结束）。**不要在这台机器上跑前端的 `deploy/install.sh`**，它会写入冲突的 nginx 配置。

### 6. worker

```bash
cd ~/sandbox/agent-workers && mkdir office-prod && cd office-prod
ln -s ../office/axon axon
git clone -b office-prod git@github-agent-worker:acodercat/agent-worker.git agent-worker
cd agent-worker && cp ../../office/agent-worker/models.toml . && uv sync
```

`.env` 以测试 worker 为底：库与 Redis 换成生产的，去掉 `oss_document_bucket_name`，加 `s3_*`（`s3_endpoint=http://189.1.243.8:9000`），`meeting_service_url` 与两把加密密钥同后端；`publish_site` 用的 `oss_*` 与 `preview_domain` 保留。

与测试 worker 共用沙箱服务没有冲突：sandbox reaper 只回收自己库里记录的沙箱，PID 文件在各自目录的 `run/` 下。

2026-12-10 网络打通后已启动，见「上线收尾」第 2 条。

## 日常更新

三个仓库的 `office-prod` 分支从测试环境的线（后端、前端 `office`，worker `hkgai-office`）合并过来，但它们在存储上已经分叉（S3 / RustFS 对阿里云 OSS），合并时注意这部分冲突。什么时候合并、合并哪些，由用户决定。部署前不跑测试，部署后做下面的存活检查。

```bash
# 后端
ssh office-prod
cd /root/office-prod/backend && git pull --ff-only && PORT=8015 WORKERS=2 bash scripts/deploy.sh deploy
# deploy / restart / stop 都要带 PORT=8015 WORKERS=2，否则脚本按默认 :8005 起第二套进程
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8015/api/v1/me     # 401

# 前端（锁文件变了先跑上面的 npm ci）
cd /root/office-prod/frontend && git pull --ff-only
rm -rf .next/types .next-staging/types   # 旧构建的路由类型，删过路由时会让新构建的类型检查失败；运行中的服务不读它
PORT=3315 ./serve.sh deploy
curl -s http://127.0.0.1:3315/api/release                                    # 当前提交

# worker（在 HKGAI-sandbox 上）
export PATH=$HOME/.local/bin:$PATH
cd ~/sandbox/agent-workers/office-prod/agent-worker && git pull --ff-only && uv sync --frozen
nohup ./scripts/restart_all.sh > logs/restart_all.log 2>&1 < /dev/null &   # SSH 断开也不会停在一半
tail -n 20 logs/restart_all.log; ./scripts/worker.sh status                 # 全部 alive 才算完
```

重启 worker 会中断生产上在跑的对话，要用户同意后再做。

### 换模型

- worker：改 `agent-worker/models.toml`（provider 管地址和密钥，`[models.<id>]` 的 `api_model` 是网关上的模型名），后端：改 `.env` 的 `llm_base_url` / `llm_api_key` / `llm_model`；改前备份为 `<文件>.bak-<日期>-<说明>`，改完各自重启才生效。
- 密钥用标准输入写进文件，不出现在命令行或输出里。
- HKChat 网关在 Cloudflare 后面，Python `urllib` 默认的 User-Agent 会被 403（`error code 1010`），自己探测时设一个 User-Agent。

不经过 DNS 的整体检查（在 office-prod 上）：

```bash
curl -s -o /dev/null -w '%{http_code}\n' -H 'Host: office.hkgai.ai' http://127.0.0.1/   # 200
curl -s -o /dev/null -w '%{http_code}\n' -H 'Host: office-s3.hkgai.net' http://127.0.0.1/health/live   # 200
curl -s -o /dev/null -w '%{http_code}\n' -H 'Host: office-sites.hkgai.net' http://127.0.0.1/   # 404（根路径没有内容）
```

## 备份（首次部署时留下的）

| 文件 | 内容 |
|---|---|
| `/root/backend.env.bak-20261210` | 填回调地址之前的后端 `.env` |
| `/root/office-temp.conf.bak-20261210` | 上限改为 200M 之前的应用 nginx 配置 |
| `/root/backend.env.bak-20261210-domain` | 回调地址改为 office.hkgai.ai 之前的后端 `.env` |
| `/root/office-sites.conf.bak-20261210-port` | 站点配置改监听 80 之前（8081） |
| `/root/backend.env.bak-20261210-im` | 打开 IM 网关、接上 WhatsApp 桥之前的后端 `.env` |
| `/root/nginx-ubuntu-etc.bak-20261210.tgz` | 换成 nginx.org 版本之前的 `/etc/nginx` |
| `/etc/default/rustfs.bak-20261210-cors` | 加 CORS 之前的 RustFS 配置 |
| HKGAI-sandbox `~/sandbox/agent-workers/office-prod/agent-worker/.env.bak-20261210-sites` | 站点改走 RustFS 之前的 worker `.env` |

## 发布的站点（2026-12-10 改走 RustFS）

`publish_site` 不再用阿里云 OSS，office-prod 已完全不依赖阿里云。站点存在桶 `office-sites` 的 `{slug}/` 下，地址是 `https://office-sites.hkgai.net/{slug}/`：没有通配域名，所以按路径区分。

- **桶**：桶策略只开匿名 `s3:GetObject`，不能匿名列目录；9000 端口不对外，只经 nginx 读。
- **nginx**（`conf.d/office-sites.conf`）：`/{slug}` 跳到 `/{slug}/`，以 `/` 结尾补 `index.html`，只放行 GET；丢掉查询串，请求带不了 S3 子资源或 `response-*` 覆盖；隐藏 RustFS 的响应头；不存在的文件返回 404。
- **隔离**：每个页面带 `Content-Security-Policy: sandbox allow-scripts allow-forms allow-popups allow-modals allow-downloads`，运行在匿名源里，站点之间、站点与应用互相读不到；页面加载自己的资源因此算跨源，所以加 `Access-Control-Allow-Origin: *`。
- **代价**：站点里不能用根路径引用（`/assets/...`），`publish_site` 发布前检查并拒绝；也不能用 localStorage、cookie、IndexedDB。
- **配置**：worker `.env` 有 `s3_site_bucket=office-sites`、`site_base_url=https://office-sites.hkgai.net`，没有任何 `oss_*`；后端 `.env` 有 `site_base_url=https://office-sites.hkgai.net`。

## 邀请码

在 office 注册要填 office 自己的邀请码（和 Meeting 无关）。生产环境没有管理后台，所以首个系统码用脚本发：

```bash
cd /root/office-prod/backend && uv run python -m scripts.create_invite_code --unlimited --note="初始注册码"
```

2026-12-10 发了一个不限次数、不过期的初始码（码本身不写在这里，查库 `select code from invite_code where note='初始注册码'`）。以后要按批次发码就加 `--max-uses=N`。用户注册后各自有推荐码。Meeting 那边的邀请码是后端配置 `meeting_invitation_code`（`GR283K`），注册时自动带上，用户看不到。

## IM 机器人（2026-12-10 开启）

微信、企业微信、WhatsApp 三个平台都已开放。IM 网关在后端的后台进程里运行（`im_gateway_enabled=true`），负责维持各个账号的连接。生产库只有这一套后端在连，所以只能在这里开网关。

WhatsApp 要经过同机的 WAHA 桥，按 `deploy/whatsapp-bridge/README.md` 部署：

- **Docker**：用 Ubuntu 源里的 `docker.io` 和 `docker-compose-v2`，systemd 开机自启；容器的重启策略是 `unless-stopped`。
- **桥**：在 `/root/office-prod/backend/deploy/whatsapp-bridge` 目录里 `docker compose up -d`，镜像 `devlikeapro/waha:gows-2026.11.1`，只监听 `127.0.0.1:3080`。
- **密钥**：桥的 `.env` 只存密钥的 SHA-512，原始密钥在后端 `.env` 的 `im_whatsapp_bridge_api_key` 里；`im_whatsapp_bridge_url=http://127.0.0.1:3080`。
- **`sessions/` 就是所有已绑定的 WhatsApp 账号**，要和数据库一起备份；丢了所有用户都得重新扫码。它和 `.env` 都已被 git 忽略。
- **检查**：`curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3080/api/server/version` 返回 401；带 `X-Api-Key` 头时返回版本号和 `"engine":"GOWS"`。后台进程日志里有 `im gateway: ENABLED`。

## 上线收尾

1. **DNS 与 ELB**（已完成）：`office.hkgai.ai`、`office-temp.hkgai.net`、`office-s3.hkgai.net`、`office-sites.hkgai.net` 解析到 ELB（119.13.83.182），ELB 做 HTTPS 后转发到 189.1.243.8:80。
2. **worker 网络**（2026-12-10 已打通）：PostgreSQL 与 Redis 经中转 `10.33.7.186` 的 5432 / 6379，RustFS 经 `https://office-s3.hkgai.net`；worker `.env` 的 `db_uri`、`redis_url`、`s3_endpoint` 已按此填写（改前的备份 `.env.bak-20261210-relay`）。同日已启动（5 个 worker + sandbox-reaper，`bash scripts/restart_all.sh`）。
3. **正式域名 `office.hkgai.ai`**（2026-12-10 已切换）：后端四个回调地址、nginx `server_name`、RustFS CORS、桌面客户端默认地址都已改。再换域名时同样改这四处。若在第三方后台登记过回调地址（Google / Microsoft 邮箱授权、Composio），也要加上新地址；MCP 连接器用 client-metadata 地址自我描述，不用登记。
4. 后端 `.env` 里从测试环境带来一条「rotate these」的 TODO，指大模型密钥曾写在源码里，生产可考虑换一把。

## 当前状态（2026-12-11）

| 部分 | 现在跑的 | 启动时间 |
|---|---|---|
| 后端 | `office-prod@ac16aae` | 2026-12-10 22:27 |
| 前端 | `office-prod@a1dc3c5` | 2026-12-10 20:47 |
| worker | `office-prod@7a49ba5`（5 个 worker + reaper） | 2026-12-10 21:55 |
| RustFS | systemd `rustfs`，active | — |
| WhatsApp 桥 | 容器 `whatsapp-bridge-whatsapp-bridge-1` | — |

- **模型（已改配置，未重启）**：2026-12-11 后端 `.env` 的 `llm_model` / `llm_api_key` 与 worker `models.toml` 里 `HKGAI-V3`、`hkgai-v3-vision` 的 `api_model` 及 provider `hkchat-test-api` 的密钥，都改为 HKChat 网关上的 `t1_hkgai-v3-1`（新密钥）。备份：后端 `.env.bak-20261211-v3-1`，worker `models.toml.bak-20261211-v3-1`。后端与 worker 重启后才生效，在此之前仍是 `t2_hkgai-v3_fp8_1m_e10`。
- 测试环境 12-10 之后的改动（邮件附件、会议录音上限 600 / 500 MB、Word / PPT 不再转 PDF 等）还没有合并到 `office-prod`。
