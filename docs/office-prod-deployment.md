# office-prod 生产环境部署记录

2026-12-10 首次部署。本文记录生产环境的组成、当时的部署步骤，以及之后怎么更新。测试环境（office-test）见 [office-deployment.md](office-deployment.md)，两套环境互不共用数据。

文中不写任何密码与密钥：它们只在各机器的 `.env` / `/etc/default/rustfs` 里。

## 拓扑

```
浏览器 ─HTTPS→ 华为云 ELB（TLS）─HTTP→ office-prod:80 nginx
                                        ├─ office.hkgai.ai（及 office-temp.hkgai.net）→ 前端 :3315 → 后端 :8015
                                        └─ office-sites.hkgai.net → RustFS 192.168.31.28:9000 桶 office-sites（发布的站点）
浏览器 ─HTTPS→ 华为云 ELB（TLS）→ office-s3.hkgai.net → RustFS 192.168.31.28（不经过 office-prod）

后端 ── 华为云 RDS（库 office）、华为云 DCS Redis（db 0）、RustFS（内网 192.168.31.28:9000）
worker（HKGAI-sandbox-prod）── RDS / Redis 经中转 10.33.7.186，RustFS 经 office-s3.hkgai.net；沙箱服务在同一台机器上，生产独用
```

| 组件 | 位置 | 说明 |
|---|---|---|
| 机器 | `ssh office-prod`（189.1.243.8，经 HKGAI-jump） | Ubuntu 24.04，8 核 / 30G；内网 IP 192.168.22.17 |
| 后端 | `/root/office-prod/backend`，分支 `office-prod` | uvicorn :8015（2 workers）+ 后台进程，`scripts/deploy.sh` 管理 |
| 前端 | `/root/office-prod/frontend`，分支 `office-prod` | Next :3315，`serve.sh` 管理；`.env.production` 只有 `BACKEND_API_URL=http://127.0.0.1:8015` |
| 对象存储 | 独立机器 `ecs-office-s3`（`ssh office-s3`，内网 192.168.31.28，经 office-prod），RustFS 1.0.7，systemd 服务 `rustfs` | 2026-12-12 起（见「对象存储迁到独立机器」）。配置 `/etc/default/rustfs`，数据 `/data/rustfs0`（1000G 数据盘，XFS）；桶 `office-files`（文件）、`office-skills`（技能包）、`office-sites`（发布的站点，对象匿名只读） |
| WhatsApp 桥 | Docker，`backend/deploy/whatsapp-bridge` | WAHA，`127.0.0.1:3080`，账号数据在 `sessions/` |
| nginx | nginx.org 1.31，`/etc/nginx/conf.d/` | `office-temp.conf`、`office-sites.conf`（含 `upstream rustfs_s3` → 192.168.31.28:9000）、`elb-real-ip.conf`；`office-s3.conf` 已于 2026-12-12 删除 |
| 数据库 | 华为云 RDS PostgreSQL 18，库 `office` | 只有华为云 VPC 内可达 |
| Redis | 华为云 DCS，db 0 | 只有华为云 VPC 内可达，免密 |
| worker | HKGAI-sandbox-prod（hkgai-vm-010，10.33.7.181，经 HKGAI-H800）`~/sandbox/agent-workers/office-prod/agent-worker`，分支 `office-prod` | 2026-12-12 起（见「worker 迁到 HKGAI-sandbox-prod」）。20 个 worker × 并发 6 + sandbox-reaper；`../axon` 是独立克隆（`master`） |
| 沙箱服务 | 同上机器 | k3s + gVisor + OpenSandbox，server 只听 `127.0.0.1:8099`；安装与升级见机器上的 `~/opensandbox-host/README.md` |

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
- `office-s3.conf`（2026-12-12 已删除，见「对象存储迁到独立机器」）：按 RustFS 的 nginx 指南，原样透传 `Host`（SigV4 签了它），上传下载不缓冲、不限大小。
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

**尚未启动**：worker 机器目前连不上生产 RDS / Redis / RustFS。

以上是首次部署时在 HKGAI-sandbox 上的做法；2026-12-12 起 worker 在 HKGAI-sandbox-prod，见下文。

## 日常更新

```bash
# 后端
ssh office-prod
cd /root/office-prod/backend && git pull --ff-only && PORT=8015 WORKERS=2 bash scripts/deploy.sh deploy
# deploy / restart / stop 都要带 PORT=8015 WORKERS=2，否则脚本按默认 :8005 起第二套进程
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8015/api/v1/me     # 401

# 前端（锁文件变了先跑上面的 npm ci）
cd /root/office-prod/frontend && git pull --ff-only && PORT=3315 ./serve.sh deploy
curl -s http://127.0.0.1:3315/api/release                                    # 当前提交

# worker（在 HKGAI-sandbox-prod 上）
export PATH=$HOME/.local/bin:$PATH
cd ~/sandbox/agent-workers/office-prod
git -C axon pull --ff-only                      # axon 有改动时
cd agent-worker && git pull --ff-only && uv sync --frozen
nohup ./scripts/restart_all.sh 20 > logs/restart_all.log 2>&1 &   # 一定带 20：不带参数只重启前 5 个
# 一定先 export 上面的 PATH：否则每个 worker 停下后都起不来（setsid: uv not found），脚本还会继续停下一个
grep "failed to restart" logs/restart_all.log                        # 第一个 worker 重启完就查
./scripts/worker.sh status
```

顺序：后端（`deploy` 会跑 `alembic upgrade head`）→ 前端 → worker。前端要在 worker 之前：worker 产出的东西要新前端才能正确显示（例如 Word / PPT 不再有 PDF 预览）。

不经过 DNS 的整体检查（在 office-prod 上）：

```bash
curl -s -o /dev/null -w '%{http_code}\n' -H 'Host: office.hkgai.ai' http://127.0.0.1/   # 200
curl -s -o /dev/null -w '%{http_code}\n' http://192.168.31.28:9000/health/live   # 200（存储，不再经本机 nginx）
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

## 当前版本（2026-12-12）

office 线（测试环境）整体合进 office-prod 后部署，三个仓库除下面几处外与 office / hkgai-office 一致：

| 仓库 | 版本 | 只在生产的 |
|---|---|---|
| workshop-backend | `07a3508`，迁移到 `e5b9c2d4f781` | Meeting 地址 `hkmeeting.ai`、邀请码 `GR283K`、`scripts/create_invite_code.py`、本文 |
| workshop-frontend | `e1f33d0` | Meeting 地址 `hkmeeting.ai`、桌面客户端默认 `office.hkgai.ai` |
| agent-worker | `e4c8383`（axon `875009c` 未变） | Meeting 地址 `hkmeeting.ai` |

以后同步测试环境的内容：在各仓库把 `office`（worker 是 `hkgai-office`）合进 `office-prod`，冲突只该出在上表这几处；再按「日常更新」部署。

- **语音输入**：后端 `.env` 加了 `speech_recognize_base_url=https://openspeech.hkgai.net`、`speech_recognize_path=/api/v1/speech_recognize` 与 `speech_recognize_api_key`（改前备份 `.env.bak-20261212-speech`）。三项缺一，输入框的麦克风会提示「语音输入尚未配置」。
- **前端构建曾失败**：tsconfig 含 `.next/types`，新构建会连同在线那版的路由类型一起检查，这次删掉的 interrupt 路由仍在其中。当时把它移到 `/root/frontend-next-types.stale-20261212` 后重新部署；`serve.sh` 现在构建前自己删掉它（frontend `c97875e`）。

## worker 迁到 HKGAI-sandbox-prod（2026-12-12）

worker 从与测试环境共用的 HKGAI-sandbox 搬到生产专用的 HKGAI-sandbox-prod（hkgai-vm-010，10.33.7.181，经 HKGAI-H800 跳转）。旧机器上的 office-prod worker 已停，目录还在，不要再启动它：两台同时跑时，同一个会话的下一轮可能落到另一台，接不上那台上的 `/workspace`。

- **沙箱服务**：这台机器自己装了 k3s v1.37.3+k3s1、gVisor release-20261207.4、OpenSandbox 1.3.0，沙箱镜像 `axon-sandbox:v2` 在本机构建。会话的 `/workspace` 放在 800G 的 XFS（`/var/lib/axon-workspaces`，每个会话限 2G）。安装包与说明在机器上的 `~/opensandbox-host/`（本地同步在工作区的 `opensandbox-host/`）。
- **代码**：`~/sandbox/agent-workers/office-prod/` 下 `axon`（`master`）与 `agent-worker`（`office-prod`）都是 git 克隆，用各自的只读 deploy key（GitHub 上标题 `hkgai-sandbox-prod`，私钥 `~/.ssh/github-{axon,agent-worker}`，ssh 别名 `github-axon` / `github-agent-worker`）。
- **配置**：`.env`、`models.toml` 从旧机器原样复制（权限 600），只改了 `sandbox_api_key`，取本机 `~/opensandbox/sandbox.toml` 的 `api_key`。`db_uri` / `redis_url` 本来就是中转 `10.33.7.186:5432` / `:6379`。
- **容量**：20 个 worker，每个 `max_concurrency=6`，共 120 个并发轮次。上限由两处决定：
  - RDS `max_connections` 384，后端也在用；每个 worker 的连接池上限是 2 × 并发 + 4，20 × 16 = 320。
  - 每个沙箱预留 1Gi 内存，节点约能放 245 个 pod，空闲沙箱（一轮结束后保留 15 分钟）也算在内。

  要再加并发，先调大 RDS 的 `max_connections` 和 k3s 的 `max-pods`。
- **沙箱规格**：每个沙箱 CPU 预留 0.25 核、上限 1 核，内存 1Gi，可写层与 `/tmp` 4Gi（`sandbox_cpu_request`、`sandbox_cpu`、`sandbox_memory`、`sandbox_ephemeral_storage`）。空闲 15 分钟回收容器（`sandbox_reaper_idle_seconds=900`），`/workspace` 空闲 7 天才删。
- **单轮上限**：最多调用模型 1000 次（`max_turns`），最长 6 小时（`max_execution_time=21600`）。两者都不能设成不限：`max_execution_time` 同时是卡住的轮次被强制结束、释放并发名额的时间，且必须小于沙箱的兜底存活时间（空闲回收时间 + 24 小时），否则 worker 启动时报错。
- **模型与备用**：会话都用 `HKGAI-V3`（new-api 上的 `t1_hkgai-v3-1`）。它失败时依次换到三个备用，都是 deepseek-v4.1-flash：`deepseek-v4.1-flash-hkgai`（HKGAI 外部 API 平台）、`deepseek-v4.1-flash-byteplus`（BytePlus ModelArk）、`deepseek-v4.1-flash-maas`（华为云 ModelArts MaaS）。链上每一段都不重试，失败即换下一段。各自的 key 只在 `models.toml` 里；三个备用的上下文按 1M 配置，未经各平台确认。
- **重启后不会自动起来**：worker 由 `worker.sh` 后台启动，不归 systemd 管；机器重启后 k3s、OpenSandbox 会自己恢复，worker 要手动 `./scripts/restart_all.sh 20`。
- **日志**：`agent-worker/logs/`，按天或按大小切割，保留 7 天（错误日志 30 天）。

## 对象存储迁到独立机器（2026-12-12）

RustFS 从 office-prod 本机（`127.0.0.1:9000`）迁到独立机器 `ecs-office-s3`（192.168.31.28:9000，与 office-prod 同一子网）。新机器上的 IAM 用户、密钥、三个桶、桶的匿名权限、`office-files` 的生命周期规则与 CORS 都与原来相同，所以 worker 与浏览器都不用改。

- **数据**：`rc mirror --overwrite` 把三个桶从旧 RustFS 复制过来（office-files 55、office-skills 50、office-sites 2 个对象），逐个核对 key、大小、ETag 一致；后端重启后再同步一次，没有新增。
- **后端**：`.env` 的 `s3_endpoint` 改为 `http://192.168.31.28:9000`，`PORT=8015 WORKERS=2 bash scripts/deploy.sh restart`。
- **nginx**：先把 `office-s3.conf` 里 `upstream rustfs_s3` 改为 `server 192.168.31.28:9000;`；随后 ELB 把 `office-s3.hkgai.net` 直接转到新机器，`office-s3.conf` 就删掉了，它定义的 `upstream rustfs_s3` 挪进 `office-sites.conf`（站点仍经 office-prod 的 nginx，读的是新机器）。
- **worker**：经 `https://office-s3.hkgai.net` 访问，没有改动、没有重启。
- **旧 RustFS**：office-prod 本机的 `rustfs` 服务仍在运行、数据保留，已没有配置指向它。回滚：用下面的备份恢复后端 `.env`、`office-s3.conf`、`office-sites.conf`，ELB 把 `office-s3.hkgai.net` 转回 office-prod，`nginx -t && systemctl reload nginx`，再重启后端；回滚前先把新机器上多出的对象同步回来。

| 备份 | 内容 |
|---|---|
| `/root/office-prod/backend/.env.bak-20261212-s3new` | `s3_endpoint` 改为新机器之前的后端 `.env` |
| `/root/office-s3.conf.bak-20261212` | upstream 改为新机器之前的 `office-s3.conf` |
| `/root/office-s3.conf.bak-20261212-removed` | 删除前的 `office-s3.conf`（upstream 已指向新机器） |
| `/root/office-sites.conf.bak-20261212-upstream` | 挪入 upstream 之前的 `office-sites.conf` |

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

## 上线前还要做的

1. **DNS 与 ELB**（已完成）：`office.hkgai.ai`、`office-temp.hkgai.net`、`office-s3.hkgai.net`、`office-sites.hkgai.net` 解析到 ELB（119.13.83.182），ELB 做 HTTPS 后转发到 189.1.243.8:80。
2. **worker 网络**（2026-12-10 已打通）：PostgreSQL 与 Redis 经中转 `10.33.7.186` 的 5432 / 6379，RustFS 经 `https://office-s3.hkgai.net`；worker `.env` 的 `db_uri`、`redis_url`、`s3_endpoint` 已按此填写（改前的备份 `.env.bak-20261210-relay`）。同日已启动（5 个 worker + sandbox-reaper，`bash scripts/restart_all.sh`）。
3. **正式域名 `office.hkgai.ai`**（2026-12-10 已切换）：后端四个回调地址、nginx `server_name`、RustFS CORS、桌面客户端默认地址都已改。再换域名时同样改这四处。若在第三方后台登记过回调地址（Google / Microsoft 邮箱授权、Composio），也要加上新地址；MCP 连接器用 client-metadata 地址自我描述，不用登记。
4. 后端 `.env` 里从测试环境带来一条「rotate these」的 TODO，指大模型密钥曾写在源码里，生产可考虑换一把。
