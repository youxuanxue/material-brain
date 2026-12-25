# MB (MaterialBrain) 运行与门禁说明

## 本地运行

1. 初始化 PostgreSQL 实例并设置 `MATERIALSPACE_DSN`（如 `host=/Users/feng/.local/share/material-brain-8768/socket dbname=postgres user=materialspace`）。
2. 初始化表结构与默认领域：`uv run python -m material_brain init`。
3. 创建实例账号：`MATERIALSPACE_PASSWORD=... uv run python -m material_brain account researcher`。
4. 启动服务：`uv run python -m material_brain serve --host 127.0.0.1 --port 8768`。
5. 录入素材：优先通过产品页面（`/sources`「+ 新增素材」，支持多文件批量上传、`<stem>-SI.pdf` 自动归并与 SHA256 去重）；大批量本地 PDF 目录也可选用 `uv run python -m material_brain batch-import --dir <dir> --domain <domain_code>`。

## 本机常驻部署与公网隧道约束

本机生产实例通过 Cloudflare Tunnel 对外暴露为 `https://mb.moneytipshub.com`，由三个彼此解耦的 macOS LaunchAgents 维持常驻与开机自启：

- `local.materialbrain.8768.postgres`：本地 PostgreSQL（socket 位于 `$HOME/.local/share/material-brain-8768/socket`）。
- `local.materialbrain.8768.web`：MB Web 服务与后台 `AgentWorker`，**固定监听 `127.0.0.1:8768`** 并开启 `MATERIALSPACE_HTTPS=1`。
- `local.materialbrain.8768.cloudflared`：Cloudflare Tunnel 守护进程，固定将 `https://mb.moneytipshub.com` 转发至 `http://127.0.0.1:8768`；重启 MB 不会中断隧道配置。

更新代码后的标准部署方式（在生产工作目录合并 `main` 后执行，禁止修改端口 `8768` 或去掉 `MATERIALSPACE_HTTPS=1`）：

```bash
git pull
bash scripts/deploy-local.sh
```

脚本会自动同步依赖、执行幂等 `init`、刷新并重启 `local.materialbrain.8768.web`，并校验本地 `http://127.0.0.1:8768/login` 与公网 `https://mb.moneytipshub.com/login` 均返回 `200`。

## 质量门禁

```bash
bash scripts/preflight.sh
```
