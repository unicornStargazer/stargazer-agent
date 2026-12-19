# `stargazer-agent` 项目说明（PROJECT）

> **定位**：七龙珠爆裂激战（Dokkan Battle）AI Agent 核心编排后端，基于 Python 3.12+ / FastAPI / Pydantic v2 / SQLite 采用六边形分层（Hexagonal / DDD）架构构建，负责对话会话事务、有界单 Agent 循环、三层渐进式 Skill 披露、严格 Schema 管控的工具调度、主动澄清中断与 SSE 流式推送。

---

## 1. 技术栈与运行环境

| 类别 | 技术选型 | 说明 |
| --- | --- | --- |
| 语言与框架 | Python 3.12+, FastAPI, Uvicorn | 由 `uv` 管理依赖（`../backend/uv.lock`），默认本地端口 `3000`（示例配置 `3001`） |
| 校验与模型 | Pydantic v2（`strict=True`, `extra="forbid"`） | 严格配置与 DTO 校验、脱敏错误映射 |
| 会话持久化 | SQLite（异步仓储 + 显式迁移） | 持久化会话历史、幂等 `requestId`、Profile 绑定与中断恢复 |
| 模型适配 | `httpx.AsyncClient`（OpenAI-Compatible API） | 支持流式 `chunk`、`reasoning_content`、`usage` 与增量 `tool_calls` 归并 |
| 下游业务数据源 | `dokkan-web` 只读 HTTP Client | 可选配置 `dokkanWeb`，对接图鉴、高难 Boss 与面板/承伤计算引擎 |
| 质量门禁 | `pytest` + `../backend/scripts/check_code_style.py` | 307+ 单元测试/契约/架构测试 + 自定义 AST 代码规范检查（CS001–CS005） |

---

## 2. 目录与分层架构

核心业务位于 `../backend`，严格遵守单向向内依赖：`interfaces / infrastructure -> application -> domain`，由 `bootstrap` 作为唯一组合根完成装配（由 `tests/architecture/test_dependencies.py` 自动守护）。

```text
stargazer-agent/
├── PROJECT.md                          # 本项目总览文档
├── docs/
│   └── project-architecture.md         # 三端全景架构活文档（含架构变更记录 Changelog）
├── doc/changes/                        # 需求分析与变更方案（如 dokkan-web-integration/）
└── backend/
    ├── config/                         # 配置示例（development.example.json / stargazer-agent.example.json）
    ├── docs/                           # 协议与内核设计文档（http-contract.md / runtime-core.md / code-style.md 等）
    ├── scripts/check_code_style.py     # 自定义 AST 代码风格检查器（CS001–CS005）
    ├── skills/                         # 正式 Dokkan 领域 Skill（4 个）
    │   ├── dokkan-stat-calc/           # 面板与承伤测算规范 + references/multipliers.md
    │   ├── dokkan-team-builder/        # 配队构筑、1 号位抗伤与主副轴轮转规范
    │   ├── dokkan-boss-tactics/        # 高难 Boss 机制拆解与道具窗口规范
    │   └── dokkan-pull-advice/         # 抽卡、红币/祭币兑换与极限优先级规范
    ├── tests/                          # contract / runtime / memory / provider / skill / architecture 测试
    └── src/dokkan_agent/
        ├── interfaces/http/            # FastAPI 路由、DTO、SSE 编码、严格校验与脱敏错误映射
        ├── application/
        │   ├── conversation/           # 会话串行锁、requestId 幂等去重、Profile 解析与事务提交
        │   ├── runtime/                # ContextBuilder、AgentRunner 有界循环、ModelCallCollector、RunAggregation
        │   ├── skill/                  # SkillService（L1/L2/L3 激活、资源读取、去重与上限控制）
        │   └── tool/                   # ToolRegistry（JSON/Schema 校验、输出验证、披露预算）
        ├── domain/                     # 纯领域模型、RunBudget/RunLimits 与 Port 协议（零外部 I/O 依赖）
        ├── infrastructure/
        │   ├── dokkan/                 # dokkan-web 只读客户端（client.py）与响应裁剪映射（mappers.py）
        │   ├── memory/                 # SQLite 会话仓储与数据库迁移
        │   ├── provider/               # OpenAI 兼容模型网关与 SSE 增量流解码器
        │   ├── skill/                  # 文件系统 Skill 发现、YAML frontmatter 解析与哈希快照
        │   └── tool/                   # Skill 工具、Dokkan 查询/计算工具与主动澄清工具
        └── bootstrap/                  # JSON 配置加载校验（settings.py）、应用装配与生命周期（lifespan.py）
```

---

## 3. 核心机制与特性

### 3.1 有界单 Agent 循环与预算控制
每条用户消息在独立 `RunContext` 中运行，默认预算上限（可在 `runtime` 配置）：
- 模型调用 ≤ `12` 次、工具执行 ≤ `24` 次、唯一 Skill 激活 ≤ `4` 个、资源读取 ≤ `8` 次；
- 单份资源正文 ≤ `16,000` 字符、累计工具/指令披露 ≤ `64,000` 字符、模型上下文 ≤ `128,000` 字符。

### 3.2 三层渐进式 Skill 披露（原生路由）
不依赖硬编码的独立意图分类器，通过 L1 摘要 + Function Calling 由模型原生处理单一及复合意图：
- **L1**：每轮首请求仅向模型注入 Skill `name` 与 `description` 元数据；
- **L2**：模型调用 `activate_skill(name)` 或用户显式 `$skill-name` 时加载 `SKILL.md` 正文与资源清单；
- **L3**：模型按需调用 `read_skill_resource(name, relative_path)` 读取 `references/multipliers.md` 等详细参考文档。

### 3.3 主动澄清中断与防长思考机制
- **防盲搜硬刹车**（`ContextBuilder.BASE_PROMPT` + 领域 Skill）：遇到非官方简称或社区外号时最多检索 2 次，禁止在思考链中反复脑补未知外号含义或长篇推演。
- **即时中断问答卡片**（`ask_user_clarification`）：当卡片/Boss 检索无唯一匹配或缺少关键前提条件时，模型调用 `ask_user_clarification`，`AgentRunner` 立即向前端发送 `event: clarification` 并终止本轮循环（不浪费额外模型调用），同时将可读问题摘要落库到 SQLite 供下一轮承接。

### 3.4 已注册工具清单（共 10 个）

| 分组 | 工具名 | 说明 |
| --- | --- | --- |
| Skill 披露 | `activate_skill` | 激活指定领域 Skill，获取 L2 正文与资源清单 |
| Skill 披露 | `read_skill_resource` | 按需读取已激活 Skill 的 L3 文本资源 |
| 主动澄清 | `ask_user_clarification` | 实体歧义/条件缺失时立即中断并向前端返回可点选问答卡片 |
| Dokkan 只读查询 | `search_cards` | 按关键词（含属性规范化与模糊拆词召回）、属性、稀有度、类别查候选卡与 `cardId` |
| Dokkan 只读查询 | `get_card_detail` | 按 `cardId` 获取精简后的白值、觉醒状态、队长技、被动、必杀、Link、领域与变身链 |
| Dokkan 只读查询 | `search_categories` | 检索 Dokkan 类别目录与 `categoryId` |
| Dokkan 只读查询 | `search_challenges` | 检索红区等高难挑战活动与 `eventId` |
| Dokkan 只读查询 | `get_boss_detail` | 传 `event_id` 查关卡与 `mapId`，传 `map_id` 查 Boss 各阶段攻防、减伤与机制 |
| Dokkan 数值计算 | `calc_card_panel` | 调用 `dokkan-web` `/calc/panel` 精确计算攻击面板、多动/反击与动前/动后防御 |
| Dokkan 数值计算 | `calc_battle_damage` | 调用 `dokkan-web` `/calc/damage` 精确结算造成伤害与承受 Boss 普攻/必杀伤害 |

*(注：当配置未启用 `dokkanWeb` 时，仅注册前 2 个内置 Skill 工具，保持无外部依赖独立运行。)*

---

## 4. HTTP 与 SSE 协议总览

| 方法与路径 | 说明 |
| --- | --- |
| `GET /api/status` | 返回 `ready`、`model`、`conversationStorage`、`defaultProfile` |
| `GET /api/profiles` | 返回对外公开的模型 Profile 列表（仅 `id` / `name` / `model`，不泄露密钥与 prompt） |
| `GET /api/history?sessionId=...` | 读取指定会话的历史消息（含 `reasoning` 与 `usage`） |
| `DELETE /api/history?sessionId=...` | 删除会话历史（会话运行中返回 `409 SESSION_BUSY`） |
| `POST /api/chat` | 非流式对话，入参 `{ sessionId, requestId, message, profileId? }` |
| `POST /api/chat/stream` | SSE 流式对话，支持事件：`reasoning`、`chunk`、`usage`、`tool_start`、`tool_end`、`clarification`、`done`、`error` |

- 标识校验规则：`sessionId`、`requestId`、`profileId` 匹配 `^[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*$`（长度 1–128，兼容 `deepseek-v4.1` 等命名并拦截路径穿越）；单条消息 ≤ 16,000 UTF-16 单元，总请求体 ≤ 32 KiB。
- 详细错误码与帧格式见 `../backend/docs/http-contract.md`。

---

## 5. 核心配置示例（`../backend/config/stargazer-agent.json`）

```json
{
  "skillsDirectory": "skills",
  "dokkanWeb": {
    "baseUrl": "http://127.0.0.1:8989/dokkan",
    "connectTimeoutSeconds": 5,
    "readTimeoutSeconds": 15
  },
  "server": { "host": "127.0.0.1", "port": 3000 },
  "storage": { "databasePath": "data/development.sqlite" },
  "provider": {
    "apiKey": "your-api-key",
    "baseUrl": "https://api.openai.com/v1",
    "includeStreamUsage": true
  },
  "agents": {
    "defaultProfileId": "deepseek-v4.1",
    "profiles": [
      { "id": "deepseek-v4.1", "name": "DeepSeek", "model": "deepseek-v4.1", "historyLimit": 12 }
    ]
  }
}
```

---

## 6. 本地开发与验证命令

在 `../backend` 目录下执行：

```bash
# 1. 安装/同步依赖
uv sync --locked

# 2. 运行代码风格门禁（CS001–CS005）
uv run python scripts/check_code_style.py

# 3. 运行全量单元测试、契约测试与架构依赖测试
uv run pytest -q

# 4. 启动服务（默认读取 backend/config/stargazer-agent.json）
uv run python -m dokkan_agent.main
```

---

## 7. 上下游关联项目

| 项目 | 路径 | 关系 |
| --- | --- | --- |
| `dokkan-agent-frontend` | `/Users/stargazer/IdeaProjects/dokkan-agent-frontend` | C 端龟仙屋淡蓝风格 AI 助手前端（端口 `5174`，代理 `/api` → `3000`），消费本服务全部 HTTP/SSE 接口与问答决策卡片 |
| `dokkan-web` | `/Users/stargazer/IdeaProjects/dokkan-web` | Spring Boot 业务数据与数值计算后端（端口 `8989 /dokkan`），作为本服务的图鉴、Boss 与计算引擎上游 |
| `dokkan-admin-frontend` | `/Users/stargazer/IdeaProjects/dokkan-admin-frontend` | 内容管理台（端口 `5173`），负责维护卡片数据、活动标签、社区外号 `aliases` 与高难关卡数据 |
