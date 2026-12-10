# Docker Compose 部署

此目录的 `docker-compose.yml` 为 Docker Compose 准备，服务拓扑与
`podman-compose.yml` 一致：前端 Nginx、Web API、后台 Worker、MySQL 和
Redis。API 与 Worker 共用 `Containerfile` 构建；前端静态站点通过
`Containerfile.frontend` 构建。Nginx 直接监听主机 TCP 80，并将 `/api/` 反向代理到 API。

## 前置条件

- Docker Engine 及 Docker Compose plugin。
- 当前 HTTP 部署开放 TCP 80；不要向公网开放 MySQL 3306 或 Redis 6379。HTTP 不加密，登录凭据和会话数据会明文传输。
- 已准备 `stock_screener/.env`，可从 `.env.example` 复制，并设置强密码、
  `AGENT_TOKEN` 与 Web 登录凭据。
- 仓库自带的 GitHub Actions 部署流程会在 runner 构建镜像归档，传到 ECS 后加载；
  服务器本地运行 Compose 时仍可使用 `--build` 构建。

在项目根目录创建持久化目录并配置权限：

```bash
sudo mkdir -p /data/moneymanager/{mysql,redis,artifacts}
sudo chown -R "$USER":"$USER" /data/moneymanager
```

## 启动与维护

```bash
cd /opt/MoneyManager/stock_screener
cp .env.example .env  # 首次执行；之后编辑 .env
chmod 600 .env
cd deploy
docker compose -f docker-compose.yml up -d --build
```

检查：

```bash
docker compose -f docker-compose.yml ps
docker compose -f docker-compose.yml logs -f web-api
curl -fsS http://127.0.0.1/healthz
```

升级、停止和查看 Worker 日志：

```bash
docker compose -f docker-compose.yml up -d --build
docker compose -f docker-compose.yml logs -f web-worker
docker compose -f docker-compose.yml down
```

Docker 配置特意不带 Podman 的 `:Z` SELinux 挂载标记；若改回 Podman，请使用
`podman-compose.yml` 和 [README.md](README.md)。

### 指数 HAR 前向周审计

在 ECS 的部署副本中，从 `stock_screener/` 安装审计脚本和两个 systemd 单元。服务通过标准输入在现有 worker 容器内执行，使用容器中已部署的前向审计模块。

```sh
install -D -m 0644 scripts/weekly_index_forward_audit.py /usr/local/lib/moneymanager/weekly_index_forward_audit.py
install -m 0644 deploy/systemd/moneymanager-index-audit.{service,timer} /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now moneymanager-index-audit.timer
systemctl start moneymanager-index-audit.service
journalctl -u moneymanager-index-audit.service -n 30 --no-pager
```

每周一北京时间 10:00 触发，结果保存在 `/data/moneymanager/artifacts/index-forward-audit/`。飞书投递使用 ECS 上权限为 `0600` 的 `/etc/moneymanager/index-audit.env` 中的 `FEISHU_WEBHOOK_URL`。缺少配置时服务照常生成产物并在日志里列出原因。
