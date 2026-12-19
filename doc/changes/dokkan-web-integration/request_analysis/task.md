# `dokkan-web` 接口接入与领域 Skill 实施任务清单（task）

按依赖顺序拆分，每个任务可独立验证；每完成一个阶段同步更新 [project-architecture.md](../../../docs/project-architecture.md) 变更记录。

---

## T1：配置扩展与 `dokkan-web` HTTP 适配层
- **依赖**：确认未决事项 1（`dokkan-web` 鉴权方式）
- **改动范围**：
  - `backend/src/dokkan_agent/bootstrap/settings.py`：新增可选 `DokkanWebSettings`（`baseUrl`、超时、可选认证头），更新 `config/development.example.json` 示例。
  - `backend/src/dokkan_agent/infrastructure/dokkan/client.py`：实现 `DokkanWebClient`（基于 `httpx.AsyncClient`，统一解包 `DokkanResponse`，超时与错误脱敏映射）。
  - `backend/src/dokkan_agent/infrastructure/dokkan/mappers.py`：实现卡片列表/详情、类别、Boss 阶段的精简 DTO 裁剪逻辑。
- **验收方式**：
  - `uv run python scripts/check_code_style.py` 0 违规。
  - `uv run pytest tests/contract/test_settings_and_startup.py -q` 通过；实测 `DokkanWebClient` 请求本地 `http://127.0.0.1:8989/dokkan/cards/list` 返回裁剪后的精简数据。

## T2：注册卡片、类别与 Boss 只读 Tools
- **依赖**：T1
- **改动范围**：
  - `backend/src/dokkan_agent/infrastructure/tool/dokkan_tools.py`：定义 `search_cards`、`get_card_detail`、`search_categories`、`search_challenges`、`get_boss_detail`（严格 `ToolParameters` 与 Pydantic 输出）。
  - `backend/src/dokkan_agent/bootstrap/runtime.py` & `lifespan.py`：当配置了 `dokkanWeb` 时初始化 `DokkanWebClient` 并在组合根注入上述工具（关闭生命周期时优雅 `aclose`）。
- **验收方式**：
  - `uv run python scripts/check_code_style.py` 0 违规。
  - `uv run pytest -q` 全量通过；使用 `curl` 或本地脚本实测工具调用与错误边界（如无效 `cardId`、`dokkan-web` 不可达时返回受控工具错误）。

## T3：注册面板与伤害/承伤计算 Tools
- **依赖**：T1、T2
- **改动范围**：
  - `backend/src/dokkan_agent/infrastructure/tool/dokkan_calc_tools.py`：定义 `calc_card_panel`（对接 `/dokkan/calc/panel`）与 `calc_battle_damage`（对接 `/dokkan/calc/damage`），为常见非必填字段提供合理默认映射，并将结果整理为清晰可读的数值摘要。
  - `backend/src/dokkan_agent/bootstrap/runtime.py`：注册上述两个计算工具。
- **验收方式**：
  - `uv run python scripts/check_code_style.py` 0 违规。
  - 对接本地 `dokkan-web` 实测调用 `calc_card_panel` 与 `calc_battle_damage`，核对返回数值与 `dokkan-admin-frontend` 计算页一致。

## T4：编写 4 个 Dokkan 领域 Skill（`backend/skills/`）
- **依赖**：T2、T3（工具名称与参数契约已确定）
- **改动范围**：
  - `backend/skills/dokkan-stat-calc/SKILL.md`（及 `references/multipliers.md`）
  - `backend/skills/dokkan-team-builder/SKILL.md`
  - `backend/skills/dokkan-boss-tactics/SKILL.md`
  - `backend/skills/dokkan-pull-advice/SKILL.md`
- **验收方式**：
  - `FilesystemSkillCatalog.discover` 能无错加载全部 4 个 Skill（符合 YAML frontmatter 与大小/命名规范）。
  - 真实模型对话抽测：问面板/承伤时自动激活 `dokkan-stat-calc` 并调用计算工具而非心算；问配队/Boss 时先查真实数据再作答。

## T5：SSE 工具进度事件（`tool_start` / `tool_end`）与前端联调
- **依赖**：T2
- **改动范围**：
  - 后端：`domain/agent/models.py`、`application/runtime/runner.py`、`interfaces/http/sse.py`、`interfaces/http/routes.py`、`backend/docs/http-contract.md`。
  - 前端：`dokkan-agent-frontend/src/agentClient.ts`、`src/App.tsx`、`src/components/AgentCards.tsx`（解析 `tool_start`/`tool_end` 并映射友好中文名，驱动 `ToolTracePanel`）。
- **验收方式**：
  - 后端 `uv run python scripts/check_code_style.py` + `uv run pytest -q` 全量通过。
  - 前端 `npm run build` 0 错误；浏览器实测提问时能看到工具调用逐步转圈 → 完成，普通闲聊不显示工具框，报错时立即停转。

## T6：架构文档同步与端到端回归
- **依赖**：T1–T5
- **改动范围**：
  - 更新 `docs/project-architecture.md`（同步最新拓扑、已接入的 `dokkan-web` Tools、4 个 Skill、SSE 协议及 Changelog）。
- **验收方式**：
  - 端到端走通 4 个典型场景（查卡/配队、面板承伤、高难 Boss 对策、红币建议）并核对文档与代码一致。
