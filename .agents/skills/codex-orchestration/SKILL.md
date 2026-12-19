---
name: codex-orchestration
description: >-
  Use this skill for all tasks across the entire project (dokkan-web,
  dokkan-admin-frontend, dokkan-agent-frontend, stargazer-agent). Enforces the
  division of responsibilities where the agent owns architecture, overall design,
  decisions, code review, and final verification, while Codex executes the
  concrete code/file implementation.
---

# 总体设计 + Codex 执行 + 独立验收工作流

在本项目的所有工作区（`dokkan-web`、`dokkan-admin-frontend`、`dokkan-agent-frontend`、`stargazer-agent` 等）中，你负责**调研、总体设计、技术决策、任务派发、代码 Review 与最终功能验证**；**Codex** 负责按你的设计进行**执行层编码落地**。

## 执行步骤

### 1. 亲自调研与总体设计（我方负责）

在派发任何执行任务给 Codex 之前，你必须先亲自完成设计与决策：

1. 阅读相关源码、配置与文档，掌握现有架构与约束；
2. 明确**要干什么、该怎么干**：确定整体方案、跨服务/模块边界、接口定义、数据结构、关键逻辑与边界条件；
3. 将方案拆解为可执行、边界清晰的实施任务（必要时先与用户确认重大设计决策）。

> 禁止直接把模糊需求抛给 Codex 让它自己决定架构和方案。

### 2. 检查 Codex 可用性

确认 `codex` CLI 可用（例如 `which codex`）。

- 若未找到 `codex` 或认证/权限失败，**立即停止**，向用户报告具体报错，切勿自行替代 Codex 修改业务代码。

### 3. 下发设计指令（Codex 执行）

**前置编码规范（强制且省 Token）**：每次指令（含返工与子任务）开头要求遵守 `code-style-unified` 及目标仓库规范。我方内联适用清单：Java 附第 0 章及注释、常量、复用要点；Python 附第 0 章及本地门禁；文档仅附 Markdown、YAML、一致性与路径检查。禁止例行要求 `cat ~/.codex/skills/code-style-unified/SKILL.md`，有疑问才局部查对应章节。

**按需并发与 Token 成本控制**：

1. **轻量/同质任务合单**：少量文件、文档或配置同步、跨仓同质小改动必须用单个 `codex exec` 配合 `--add-dir` 一次完成，禁止拆分并发，避免重复冷启动。
2. **重任务按需并发**：仅跨仓或同仓互不依赖且文件不重叠的重型开发任务（多文件实现、独立构建测试）可同轮并行启动多个 `codex exec`，或明确要求启用内部 sub-agent。逐一划定独占可写文件，依赖或冲突部分串行。
3. **推理强度分级**：机械、文档或逐点明确任务用 `-c model_reasoning_effort="low"`，常规编码用 `"medium"`，复杂调试或算法用 `"high"`，禁止默认 `xhigh`。
4. **低回合与精简输入输出**：一次给齐精确路径、符号、改动要点、接口契约、验收标准和权限参数。非 Git 或未信任目录加 `--skip-git-repo-check`；额外仓库及需写入的 `.agents` 子目录分别加 `--add-dir`。要求局部读取、合并读写与验证命令、跳过无关探测，摘要不超过 10 行。

命令模板（按实际范围增删目录参数）：

```bash
codex exec -C "<仓库>" --add-dir "<另一仓库>" -s workspace-write -c 'model_reasoning_effort="low"' '遵守 code-style-unified 及目标仓库规范；仅查 Markdown、YAML、规则一致性和相对链接。仅同步 <文件清单>：<改动要点>。局部读、合并命令、不做无关探测，变更与验证摘要≤10行。'
codex exec -C "<仓库>" -s workspace-write -c 'model_reasoning_effort="medium"' '遵守 code-style-unified 及目标仓库规范；第0章：复杂或聚合结果先承接，保留0.4例外；补方法与步骤注释、用具名常量、复用已有 Client，执行 <本地门禁>。仅改 <路径与符号>：<设计、契约与验收标准>。局部读、合并命令、不做无关探测，变更与验证摘要≤10行。'
```

### 4. 独立 Code Review 与功能验证（我方负责）

收到 Codex 的执行结果后，**不能只看 Codex 的自述就放行**，必须由你亲自验收：

1. **代码 Review**：运行 `git status`、`git diff` 并阅读相关变更文件，对照第 1 步的设计方案逐项检查：
   - 实现是否忠实于整体设计，逻辑与边界条件是否正确；
   - **必查 `code-style-unified` 第 0 章**：自定义函数和方法最多 4 个业务参数，定义与调用的参数列表单行，**复杂或聚合调用结果先由变量承接（轻量 getter、判空及判态调用按 0.4 例外处理）**，禁止链式方法调用；涉及大模型调用时核对官方 OpenAI SDK 及适配层复用。按第 0.6 节核对例外和检查器覆盖范围，未覆盖项须人工检查；
   - **必查工程规范**：核对方法级注释与核心步骤注释，确保业务值使用带注释的常量、枚举或配置项，不引入魔法值；检查已有工具类或 Client 的复用、本地门禁及各任务的写入范围。任一适用项不达标即打回返工。
2. **独立验证**：按改动范围亲自运行或独立复测目标工程的编译、单元测试、Lint、构建或功能验证。仅修改文档或 Skill 时，检查 Markdown 结构、YAML 前置元数据、规则一致性和引用路径，无需运行应用构建或全套测试。
3. **打回返工**：若 Review 发现问题或验证不通过，总结明确的问题清单与修正要求，**再次下发指令让 Codex 修改**，直到你自己验收通过。

### 5. 最终整合答复

确认设计落地完整、Review 无误且验证全部通过后，向用户输出最终整合结论：

- 总体设计与关键决策说明；
- 各服务/仓库的变更文件与实现要点；
- 你亲自完成的 Review 结论与实际测试/验证结果。
