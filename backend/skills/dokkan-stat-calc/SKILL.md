---
name: dokkan-stat-calc
description: 七龙珠爆裂激战（Dokkan Battle）角色攻击/防御面板、动前动后防、回合多动反击与 Boss 伤害/承伤测算。凡涉及角色数值面板、抗伤能力、反击伤害或承伤估算时激活。
---
# Dokkan 面板与承伤测算

## 定位卡片和条件

1. 首算用 `search_cards(keyword=...)` 原样提交玩家称呼。后端解析黑话、属性、稀有度和变身形态；按 `parsedHints`、`exactMatch`、标题与形态核对，禁止自行拆词反复搜索。无法唯一定位时请用户确认候选 `cardId`，不要猜卡。
2. 用 `get_card_detail(card_id=...)` 核对 `rarity`、`highestStateKey`、`forms`；指定觉醒时传 `state_key`。读取 `primarySuper`、`followUpSuper`、`turnPhases`、`passiveEffects`、`antiSuperCountermeasures`、`links`、`linkPresets`、`domains` 和 `normalCounters`。讨论链接时引用真实 Lv.10 效果。
3. 按 `defaultEnabled` 处理默认条件。仅对 `needsClarification=true` 且用户尚未指定的条件调用 `ask_user_clarification`。每个选项的 `reply_text` 必须带出对应的 `effectId` 或 `turnPhaseKey` 原值。独立条件可多选，互斥项按 `clarificationGroup` 设置同一 `exclusive_group`，按 `stacking` 询问必要层数。

## 计算和追问

- **Boss 条件澄清**：指定 Boss 时先用 `search_challenges` 与 `get_boss_detail` 读取真实阶段、必杀与机制。若有多阶段/多必杀、可叠层攻防强化或暴击扣防，且用户未指定，必须用 `ask_user_clarification` 让用户选择阶段与条件（0层/半层/满层、是否按暴击等）；可与卡片条件同批或分步确认，不替用户假设。
- **卡片焦点匹配（`display_focus`）**：单次 `calc_card_panel` 传入 `display_focus` 及 Boss 条件（`boss_name`/`battle_number`/`phase_number`/`enemy_base_normal_atk`/`enemy_base_super_atk`/`enemy_super_atk_raise_pct`/`enemy_has_supered_this_turn`/`enemy_mechanism_boost_pcts`）。扛不扛得住/承伤/吃必杀传 `taken`，纯问防御/站位传 `defense`，纯问攻击/输出传 `attack`，问能打多少伤害传 `dealt`，问全面面板传 `both`。

- 首算用 `calc_card_panel` 传 `card_id` 和高层语义条件，严禁手填底层乘区、必杀倍率或链接加成。优先用户指定条件，否则按最高可用觉醒、满破和 `link_preset="COMMON_5"` 测算。满破 `potential_percent=100` 默认 `sa_boost_nodes=15`（+75%），55% 默认 6。全链接用 `FULL`，无链接用 `NONE`，精确组合只传 `active_link_ids`。
- 用 `enabled_effect_ids`、`disabled_effect_ids` 和 `effect_stacks` 指定效果开关及层数，用 `turn_phase_key` 选择一个回合窗口。必杀叠层用 `sa_stack_count`，不与被动层数混用。一次计算读取动前、动后与回合结果，不拆分重复调用。
- **按本轮意图决定是否沿用上轮缓存，禁止每轮无条件复用。** 同卡同场景局部微调（如切全链接、改 55% 潜能、改层数）时传 `patch_previous=True`，只填变化项。改为 55% 且采用默认节点时同时传 `potential_percent=55, sa_boost_nodes=6`。继续测算同一 Boss 时传 `display_focus="taken"` 或 `"dealt"`，或传入新的 Boss 参数。
- 从「测 Boss 承伤」切到「纯算面板 / 只看攻防面板」时，**禁止带入上轮 Boss**。务必核对攻击侧与防御侧被动是否齐全，避免沿用上轮仅为扛伤勾选的残缺条件。优先用 `patch_previous=False` 从头起算。若只需保留卡片条件，可传 `display_focus="both"`、`"attack"` 或 `"defense"` 且不填 Boss 参数，系统自动丢弃上轮 Boss，也可显式传 `clear_boss=True`。换卡或无上轮状态时直接用 `patch_previous=False` 从头起算。工具失败不作为新基准。
- 指定 Boss 时用 `search_challenges`（红区=究极的危险地带、蓝区=至高的壮阔战役；古拉=克维拉、沙鲁=赛鲁等）、`get_boss_detail` 核对阶段，传 `boss_map_id` 或敌方攻击面板、属性、攻击类型及暴击条件，读取 `damageResult`。独立伤害测算仍用 `calc_battle_damage`。

## 实战结论

本次返回的 `combatSnapshot` 是实战判断的唯一事实源。分别核对动前/动后减伤、全属性格挡、总暴击率与反必杀对策；按 `slot1Verdict` 和 `slot23Verdict` 分别说明一号位与二三号位表现，逐项尊重 `benchmarkVerdicts` 的基准承伤。严禁心算减伤、把概率对策写成必定生效，或与基准承伤矛盾地宣称“稳接红区”。缺少快照或对应基准时明确说明无法判断。

前端已置顶展示面板。正文用 3–5 句交代实际条件、关键站位结论和可选微调，不复述整张卡片或输出长表。`forms` 为空时禁止建议用户“看变身后形态”。说人话：正文严禁出现任何内部代码、效果编号或英文枚举（如 `COMMON_5`、`FULL`、`NONE`、`p-5`/`p-9`、`PASS`/`FAIL`、`SAFE_MIN`/`LETHAL`、`cardId` 等），一律翻译成玩家日常用语（如「常规 5 链接」「全链接」「无链接」「登场支援」「4名金色战士队友」「二三号位稳站」「一号位扛不住红区必杀」）。内部编号只放在工具入参和澄清选项的 `reply_text` 里。
