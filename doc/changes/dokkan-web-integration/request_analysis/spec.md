# `dokkan-web` 接口接入与领域 Skill 方案规格（spec）

## 1. 需求背景与目标

当前 `stargazer-agent` 已完成基础对话内核、SQLite 持久化、SSE 流式输出、三层渐进式 Skill 披露以及独立 C 端前端（`dokkan-agent-frontend`）对接，但 Agent 尚未连接任何 Dokkan 业务事实源与计算引擎，无法查询真实卡片/Boss 数据或计算准确面板与承伤。

本次变更的目标：
1. 在 `stargazer-agent/backend` 中安全、低噪音地接入 `dokkan-web` 的只读查询与数值计算接口，封装为受 `ToolRegistry` 管控的原子 Tools。
2. 借助现有的「L1 Skill 摘要 + Function Calling」原生路由机制，配置 4 个核心 Dokkan 领域 Skill，支撑配队、面板承伤、Boss 对策与抽卡换币四类高频场景。
3. 补齐 SSE 工具调用进度事件（`tool_start` / `tool_end`），让 C 端前端实时呈现真实的 Agent 工具核验过程，并保持与现有架构文档同步更新。

---

## 2. 范围与非目标

### 在范围内
- `stargazer-agent/backend` 新增可选 `dokkanWeb` 配置段（`baseUrl`、超时、可选认证头），兼容未配置该段时仍可独立启动。
- 实现 `dokkan-web` HTTP 适配层（`infrastructure/dokkan/`），对接卡片列表/详情、类别列表、高难 Boss 列表/详情/地图阶段、面板计算、伤害/承伤计算共 8 个只读接口，并做响应字段精简裁剪。
- 注册 6 个面向 Agent 的原子只读 Tools（全部严格 Pydantic 参数/输出校验）。
- 编写 4 个符合 `Agent Skills specification` 的领域 `SKILL.md`（放置于配置指定的 `skillsDirectory`）。
- 扩展 `AgentRunner` 与 HTTP SSE 协议，透传 `tool_start` / `tool_end` 事件，并在 `dokkan-agent-frontend` 中消费展示。
- 同步更新 `docs/project-architecture.md` 变更记录。

### 明确非目标
- **不做独立的硬编码「意图识别分类器 / 前置小模型路由」**：现代支持 Tool Calling 的模型结合 L1 Skill 目录已具备更强的复合意图理解能力，硬路由会割裂「配队 + 算承伤」这类复合问题。
- **不接入任何写接口**：不暴露 `/cards/tags/batch`、`/categories/save`、数据同步等变更类接口给 C 端 Agent。
- **本期不新增结构化 `card` SSE 事件**：先确保真实工具数据驱动的文本推理与工具轨迹稳定可用，结构化卡片直出作为下一阶段演进项。
- **本期不改造 `dokkan-web` 自身业务逻辑**（除非确认内网鉴权拦截需要加白名单，见第 6 节未决事项）。

---

## 3. 技术方案设计

### 3.1 配置扩展（`bootstrap/settings.py`）
在 `Settings` 中新增可选段 `dokkan_web: DokkanWebSettings | None = None`（JSON 键 `dokkanWeb`）：
- `base_url: NonEmptyText`（如 `http://127.0.0.1:8989/dokkan`，复用 HTTP(S) 校验，去尾斜杠）
- `connect_timeout_seconds: int = 5`（1–30）
- `read_timeout_seconds: int = 15`（1–120）
- `auth_header_name: NonEmptyText | None = None`、`auth_token: SecretStr | None = Field(default=None, repr=False)`（若 `dokkan-web` 开启 Sa-Token 鉴权时使用，严禁在日志/错误中回显）

> 兼容性：未配置 `dokkanWeb` 时，`create_agent_runner` 仅注册内置 Skill 工具，确保现有无外部依赖的 164+ 测试全部零改动通过。

### 3.2 `dokkan-web` 适配层与原子 Tools

在 `infrastructure/dokkan/` 实现 `DokkanWebClient`（基于 `httpx.AsyncClient`，复用连接池，统一处理超时、HTTP 非 200 及 `DokkanResponse.success == false` 并映射为可恢复的 `ToolErrorCode`），并在 `infrastructure/tool/dokkan_tools.py` 注册以下 6 个原子只读工具：

| Tool 名称 | 对接 `dokkan-web` 接口 | 关键入参 | 返回裁剪策略（防止撑爆 64K 披露预算） |
| --- | --- | --- | --- |
| `search_cards` | `POST /dokkan/cards/list` | `keyword`、`propType?`、`rarity?`、`categoryId?`、`pageSize`（上限 10） | 仅返回 `cardId`、名称、称号、属性、稀有度、是否极限、是否可觉醒/变身摘要 |
| `get_card_detail` | `POST /dokkan/cards/detail` | `cardId`、`includeLinks?`、`includeTransformations?` | 返回白值（base/eza）、队长技、被动技能、必杀技、主动/领域、Link 名称与满级数值、变身链 `cardId` 列表；剔除无关图片/管理字段 |
| `search_categories` | `POST /dokkan/categories/list` | `keyword`、`pageSize`（上限 20） | 返回 `categoryId`、中文名、简要说明 |
| `search_challenges` | `POST /dokkan/challenges/list` | `keyword`、`pageSize`（上限 10） | 返回活动 ID、名称、类型、关卡摘要 |
| `get_boss_detail` | `POST /dokkan/challenges/detail` + `/challenges/map/detail` | `eventId?`、`mapId?` | 传 `eventId` 返回关卡与地图 ID 列表；传 `mapId` 返回各阶段 Boss 的属性、血量、基础普攻/必杀、常驻减伤与战斗机制文本 |
| `calc_card_panel` | `POST /dokkan/calc/panel` | 卡片面板计算参数（`cardId`、突破、队长倍率、触发被动/Link/领域/反击次数等） | 返回动前/动后四档防御、单发/极限一回合攻击面板、反击与多动汇总、关键乘区明细 |
| `calc_battle_damage` | `POST /dokkan/calc/damage` | 伤害/承伤结算参数（`mode: DEALT/TAKEN/BOTH`、我方攻防/减伤/全克/格挡、敌方属性/攻防/减伤/机制提升） | 返回造成伤害区间、承受普攻/必杀伤害区间与是否破防结论 |

*(注：`search_challenges` 与 `get_boss_detail` 分离，遵循「先查候选 ID、再按需读详情」的 `KnowledgeGateway` 原则，避免模型臆造 ID。)*

### 3.3 领域 Skill 设计（4 个核心 Skill）

放置于 `skillsDirectory`（推荐新建 `backend/skills/` 并在本地配置指向该目录），严格遵循三层披露规范：

1. **`dokkan-stat-calc`**（面板与承伤计算）
   - L1 触发描述：涉及角色攻击/防御面板、动前动后防、反击倍率、Boss 必杀承伤或伤害计算时激活。
   - L2 正文规则：**强制先调用 `search_cards` / `get_card_detail` 拿到真实卡片数据，再调用 `calc_card_panel` / `calc_battle_damage` 获取精确结果，严禁 LLM 自行心算乘区**；需要参考细则时按 L3 读取 `references/multipliers.md`（同步自 `dokkan-web/.agents/skills/dokkan-stat-calc/`）。
2. **`dokkan-team-builder`**（配队构筑与连携）
   - L1 触发描述：涉及组队、围绕某张核心卡配队、1 号位抗伤选择、替代位与站位轮转时激活。
   - L2 正文规则：先查核心卡的队长技与类别（`get_card_detail`），再按类别/关键词查候选队友（`search_cards`），按「双队长覆盖 → 1 号位先手抗伤 → 2 号位吃满链接 → 3 号位辅助/浮游」输出清晰编队与主副轴。
3. **`dokkan-boss-tactics`**（高难 Boss 机制对策）
   - L1 触发描述：涉及红区/高难关卡怎么打、Boss 机制（受击叠层、封必杀、锁位、领域）应对与道具轴时激活。
   - L2 正文规则：先通过 `search_challenges` + `get_boss_detail` 查真实阶段数据，结合 `calc_battle_damage` 校验致命必杀线，给出针对性对策与道具窗口。
4. **`dokkan-pull-advice`**（抽卡、换币与极限优先级）
   - L1 触发描述：涉及红币/祭币兑换、卡池值不值得抽、极限（EZA）培养优先级时激活。
   - L2 正文规则：先查候选卡当前最新形态（含是否已极限），从「0 破机制完整度、1 号位稀缺性、队长覆盖率、高难保质期」四个维度给出分级建议。

### 3.4 SSE 工具进度事件（`tool_start` / `tool_end`）

- 在 `domain/agent/models.py` 增加轻量展示事件 `ToolExecutionStarted(call_id, tool_name, summary)`、`ToolExecutionFinished(call_id, tool_name, ok, duration_ms, error_code)`。
- `AgentRunner.stream` 在调用 `tools.execute(call, context)` 前后 yield 上述事件（不落库、不进模型上下文，仅用于前端实时可观测）。
- `interfaces/http/sse.py` 与 `routes.py` 编码为 `event: tool_start` 与 `event: tool_end`。
- `dokkan-agent-frontend` 的 `agentClient.ts` 解析 `tool_start` / `tool_end` 并驱动现成的 `ToolTracePanel`（工具名映射为友好中文标签，如「检索卡片图鉴」「执行面板与承伤引擎」；出错时立刻标红停转）。

---

## 4. 验收条件

1. 未配置 `dokkanWeb` 时，`stargazer-agent` 现有全部单元测试、契约测试与 `check_code_style.py` 100% 通过。
2. 配置 `dokkanWeb.baseUrl = "http://127.0.0.1:8989/dokkan"` 后：
   - 提问「查一下某张卡的详情/被动」时，Agent 能自动调用 `search_cards` → `get_card_detail`，回答与 `dokkan-web` 数据库一致，且不超披露预算。
   - 提问「测算某张卡满破双 220% 的动前/动后防与接 800 万必杀承伤」时，Agent 能激活 `dokkan-stat-calc` 并调用 `calc_card_panel` / `calc_battle_damage` 返回精确数值。
   - 提问「怎么打某个高难 Boss」时，Agent 能调用 `search_challenges` / `get_boss_detail` 输出真实阶段数值与对策。
3. 前端在真实后端流式对话中，调用工具时实时显示 `ToolTracePanel`（开始转圈 → 完成打钩 / 失败停转），无工具调用的普通闲聊不显示空轨迹框。
4. `backend/scripts/check_code_style.py` 0 违规，`dokkan-agent-frontend` `npm run build` 0 错误，`docs/project-architecture.md` 变更记录已更新。

---

## 5. 风险与应对

| 风险 | 影响 | 应对策略 |
| --- | --- | --- |
| `dokkan-web` 卡片/Boss 原始响应体过大 | 触发 16K/64K 披露预算上限导致运行中断 | 适配层强制白名单字段裁剪 + 分页 `pageSize` 上限（≤ 10），不透传原始大 JSON |
| 模型传错 `calc_card_panel` 复杂参数 | 频繁返回 `INVALID_ARGUMENTS` 消耗工具预算 | 在 `dokkan-stat-calc` Skill 中给出清晰参数映射模板，并为非必填参数设置合理默认值 |
| `dokkan-web` 服务未启动或超时 | 拖慢整轮对话或抛 500 | 适配层独立短超时（5s 连接 / 15s 读取），捕获网络/HTTP 异常转为可读 `ToolErrorCode`，让模型明确告知用户「数据服务暂不可用」而非编造数据 |
| 代码规范门禁（CS001–CS005） | 新增 Python 代码若存在多行调用、链式属性调用或未承接返回值会导致架构测试失败 | 严格按 `backend/docs/code-style.md` 编写，每个任务完成后执行 `check_code_style.py` |

---

## 6. 未决事项（实施前确认）

1. **`dokkan-web` 鉴权状态**：`POST /dokkan/cards/*`、`/dokkan/challenges/*`、`/dokkan/calc/*`、`/dokkan/categories/list` 在本机直接访问是否需要携带 Sa-Token 登录态？如需要，我们是通过 `dokkanWeb.authToken` 配置固定内部 Token，还是在 `dokkan-web` 对本机只读查询接口放行？
2. **领域 Skill 存放目录**：是否直接在 `stargazer-agent/backend/skills/` 下维护正式的 4 个 Dokkan Skill（与 `examples/skills/` 演示目录分离）？
