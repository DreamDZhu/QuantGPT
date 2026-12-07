# 部署指南

将 QuantGPT 部署到你自己的服务器上运行。

---

## 1. 环境要求

| 项目 | 最低配置 | 推荐配置 |
|:-----|:---------|:---------|
| CPU | 2 核 | 4 核 |
| 内存 | 4 GB | 8 GB |
| 磁盘 | 20 GB | 50 GB（含行情数据镜像） |
| OS | Ubuntu 22.04 / Debian 12 / macOS / Windows | 同左 |
| Python | 3.10（`pyproject.toml: requires-python >= 3.10`） | **3.11 或 3.12**（CI 在 3.12 上跑；3.14 过新，部分依赖不兼容） |
| Docker | 24.0+（Docker 部署方式） | 同左 |
| 行情数据 | 本地 stockdb 镜像目录（`QUANTGPT_MIRROR_DIR`，默认 `G:/ptrade/data/mirror`） | 镜像 + 每日同步（`QUANTGPT_SYNC_ENABLED=1`，18:00） |

表达式回测不需要任何 API Key。没有本地镜像时会回退 baostock（低配额，慢），或直接返回 `error_code="data_unavailable"`。

---

## 2. 部署方式

### 方式一：Docker 部署（推荐）

```bash
git clone https://github.com/Miasyster/QuantGPT.git
cd QuantGPT

# 准备配置
cp .env.example .env
# 编辑 .env（见第 3 节）

# 构建并启动
docker compose up -d --build

# 查看日志
docker compose logs -f
```

服务启动后访问 `http://localhost:8003`。

### 方式二：裸机部署

```bash
git clone https://github.com/Miasyster/QuantGPT.git
cd QuantGPT

python3 -m venv venv
source venv/bin/activate
pip install -e .

# 构建前端
cd frontend && npm ci && npm run build && cd ..

cp .env.example .env
bash restart.sh
```

---

## 3. 配置说明

编辑 `.env` 文件：

### 3.1 LLM（可选）

```bash
# 不填则为纯表达式模式（手动输入因子表达式，无 AI 生成）
LLM_API_KEY=sk-你的key
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_MODEL=deepseek-chat
```

可换成任何兼容 OpenAI 接口的模型。旧变量 `DEEPSEEK_API_KEY`、`DEEPSEEK_BASE_URL`、`DEEPSEEK_MODEL` 仍然有效，同时设置时优先使用 `LLM_*`。

### 3.2 数据库

```bash
# 默认 SQLite，零配置，留空即可
# 如需 PostgreSQL：
# DATABASE_URL=postgresql+asyncpg://quantgpt:password@localhost:5433/quantgpt
```

Docker 部署默认把 SQLite 存放在 `quantgpt-data` 卷（`/app/data/quantgpt.db`），不再挂载项目根目录的 `quantgpt.db`。升级时如需保留旧数据，请把旧文件复制到该卷中。

行情镜像与可选数据源：

```bash
QUANTGPT_MIRROR_DIR=G:/ptrade/data/mirror   # 只读权威源（日K/复权/指数 + meta.json）
XINGYAO_BASE_URL=https://…                  # 星耀 HTTP：基本面/PIT/成分/60m（token 名 XY_API_TOKEN）
QUANTGPT_SYNC_ENABLED=1                     # 每日 18:00 三源同步编排（默认关闭）
QUANTGPT_OFFLINE=1                          # 断网演练：不发起任何外部请求
```

完整环境变量清单见 [API_DOC.md](API_DOC.md#配置环境变量)。

### 3.3 认证

**当前版本不启用认证**：`quantgpt/auth.py` 是固定本地用户的 stub（无 JWT、无密码、无 API Key），`require_admin` 恒为真，
`POST /api/v1/admin/login` 固定返回 `{"token": "local-admin"}`，`POST /api/v1/admin/api-keys` 返回 `{"detail": "API keys not available — auth is disabled"}`。

`.env.example` 里的 `AUTH_DISABLED`、`JWT_*`、`SMTP_*`、`QUANTGPT_ADMIN_PASSWORD` 目前不会被读取生效（保留给未来多用户版本）。
部署时只需要关心：跨域来源 `QUANTGPT_CORS_ORIGINS`、并发与配额（`QUANTGPT_MAX_ACTIVE_TASKS`、`QUANTGPT_RATE_LIMIT`、
`QUANTGPT_WORKER_PROCESSES`、`QUANTGPT_TASK_BACKEND`）。运行状态用 `GET /api/v1/admin/overview`（任务数/成功率/状态分布）与
`GET /api/v1/admin/scheduled-jobs`（排程任务与下次触发时间）查看；`POST /api/v1/admin/scheduled-jobs/{job_id}/run` 可手动触发。

---

## 4. MCP 集成

部署完成后，可通过 MCP 协议连接 Claude Code / Claude Desktop / Codex CLI。**`command` 必须写绝对路径**（Claude Desktop 不解析相对路径）：

```json
{
  "mcpServers": {
    "quantgpt": {
      "type": "stdio",
      "command": "/你的项目路径/QuantGPT/venv/bin/python",
      "args": ["-m", "quantgpt"]
    }
  }
}
```

Windows 写法：`"command": "C:\\项目路径\\QuantGPT\\venv\\Scripts\\python.exe"`。

配置文件位置：
- Claude Code：项目根目录 `.mcp.json`
- Claude Desktop (Mac)：`~/Library/Application Support/Claude/claude_desktop_config.json`
- Claude Desktop (Win)：`%APPDATA%\Claude\claude_desktop_config.json`

HTTP 服务已在跑时，也可以挂到已运行的进程上：`/mcp`（streamable-HTTP）与 `/mcp-sse`（SSE），
`python -m quantgpt --transport streamable-http --port 8003`。两种形态暴露同一套 **18 个工具**（12 本地 + 6 WQ BRAIN），
清单与参数见 [MCP_GUIDE.md](MCP_GUIDE.md)。

### 可选：第二模型评审（DeepSeek）

18 个 QuantGPT 工具不含评审工具；第二模型由独立 MCP 服务提供：

```yaml
mcp_servers:
  deepseek:
    command: "G:/ptrade/tools/QuantGPT/.venv/Scripts/python.exe"
    args: ["G:/ptrade/tools/QuantGPT/scripts/mcp_deepseek.py"]
    env:
      DEEPSEEK_API_KEY: "${DEEPSEEK_API_KEY}"
```

未注册或 key 不可用时，研究仍可运行，但报告必须写 `single_model=true` / `cross_review.status=unavailable`，不得声称“双模型一致”。

知识库 canonical 路径：`G:/ptrade/tools/QuantGPT/reports/knowledge/`。当前版本没有 `knowledge_search` / `knowledge_add` 工具，Agent 手工读写并在报告中留 `knowledge_loaded` / `knowledge_written`；工具化计划见 `G:/ptrade/reports/计划_研究记忆与双模型评审_v1.md`。

---

## 5. 数据预热与每日同步（可选）

首次回测会自动取数；也可以提前预热某个股票池：

```bash
python -m quantgpt --prefetch hs300 csi500
```

开启每日同步（默认关闭）后，18:00 会编排三源同步并写 `data/state/sync_status.json`：

```bash
QUANTGPT_SYNC_ENABLED=1
```

同步结果与健康度用 `GET /api/v1/data-health/summary`（含 `min_start_date`（当前为 `2014-01-01`）、默认起止日、镜像文件数与行数）和
`GET /api/v1/data-health/sync-status` 查看。回测日期不得早于该下限，早于它会直接返回 422。

---

## 6. 常见问题

### Windows 中文系统启动报 UnicodeDecodeError

确保使用最新版代码（已修复）。如果仍有问题，将 `.env` 文件用记事本另存为 UTF-8 编码。

### Docker 中连接不上宿主机 PostgreSQL

使用 `host.docker.internal` 替代 `localhost`：

```bash
DATABASE_URL=postgresql+asyncpg://quantgpt:password@host.docker.internal:5433/quantgpt
```

### 前端页面空白

确认已构建前端：`cd frontend && npm ci && npm run build`。Docker 方式会自动构建。

### MCP 连接失败

1. 确认 `cwd` 是绝对路径
2. 在项目目录下手动运行 `python3 -m quantgpt` 检查是否有报错
3. 确认 `.env` 文件编码正确且无语法错误

## 研究数据源

| 数据 | 唯一运行来源 |
| --- | --- |
| A 股日线、估值输入和行业映射 | stockdb 镜像 / 本地申万映射 |
| 指数时点成分、指数基准 | 星耀服务及其对应本地缓存 |
| 财务因子 | 星耀构建的本地 PIT 面板 |

日常更新走 `python -m quantgpt.sync_orchestrator`；旧预热脚本及快捷刷新入口已停用。
Baostock、AkShare、RQData 和 adata 不参与研究取数，也不使用它们的旧行情、成分或基准缓存。
旧环境变量 `QUANTGPT_DATA_SOURCE=legacy`、`QUANTGPT_DATA_BACKEND=adata`、
`QUANTGPT_FUNDAMENTALS_SOURCE=baostock` 或 `QUANTGPT_LEGACY_REFRESH=1` 不会重新启用旧链路。
若镜像、星耀指数或 PIT 缺数据，按模块报告缺失，不跨供应商补齐。
旧数据健康接口中的 Baostock 栏只展示历史守卫记录。
当前星耀映射未覆盖中证 2000（`csi2000`）；涉及该指数的请求会报告数据缺失，不再用旧源推导成分或借用其他基准。
