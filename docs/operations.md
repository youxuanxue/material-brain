# MB (MaterialBrain) 运行与门禁说明

## 本地运行

1. 初始化 PostgreSQL 实例并设置 `MATERIALSPACE_DSN`（如 `host=/Users/feng/.local/share/material-brain-8768/socket dbname=postgres user=materialspace`）。
2. 初始化表结构与默认领域：`uv run python -m material_brain init`。
3. 创建实例账号：`MATERIALSPACE_PASSWORD=... uv run python -m material_brain account researcher`。
4. 可选导入既有 20 篇审校论文与原版 PDF：`uv run python -m material_brain import-legacy-20 --legacy-dsn "..."`。
5. 启动服务：`uv run python -m material_brain serve --host 127.0.0.1 --port 8768`。

## 质量门禁

```bash
bash scripts/preflight.sh
```
