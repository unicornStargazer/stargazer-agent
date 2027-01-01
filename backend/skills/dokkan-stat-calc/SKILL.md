---
name: dokkan-stat-calc
description: 七龙珠爆裂激战（Dokkan Battle）角色攻击/防御面板、动前动后防、回合多动反击与 Boss 伤害/承伤测算。凡涉及角色数值面板、抗伤能力、反击伤害或承伤估算时激活。
---
# Dokkan 面板与承伤测算

## 定位卡片和条件

1. 首算用 `search_cards(keyword=...)` 原样提交玩家称呼。后端解析黑话、属性、稀有度和变身形态；按 `parsedHints`、`exactMatch`、标题与形态核对，禁止自行拆词反复搜索。无法唯一定位时请用户确认候选 `cardId`，不要猜卡。
2. 用 `get_card_detail(card_id=...)` 核对 `rarity`、`highestStateKey`、`forms`；指定觉醒时传 `state_key`。读取 `primarySuper`、`followUpSuper`、`turnPhases`、`passiveEffects`、`antiSuperCountermeasures`、`links`、`linkPresets`、`domains` 和 `normalCounters`。讨论链接时引用真实 Lv.10 效果。
3. 按 `defaultEnabled` 处理默认条件。仅对 `needsClarification=true` 且用户尚未指定的条件调用 `ask_user_clarification`。每个选项的 `reply_text` 必须带出对应的 `effectId` 或 `turnPhaseKey` 原值。独立条件可多选，互斥项按 `clarificationGroup` 设置同一 `exclusive_group`，按 `stacking` 询问必要层数。

- 卡名、属性、费数与稀有度照录工具事实，澄清选项用玩家用语。

## 计算和追问

- **同队/搭档与 5 类辅助乘区**：问「A 和 B 同队时 A 的面板」只对**主卡 A** 调用 `calc_card_panel`。从搭档 B 只提取：① 共享链接 ID（`active_link_ids`）、② 满足 A 的队友类别触发条件、③ B 给 A 的辅助加成（**严禁**去问 B 自身的叠层或登场动画等不影响 A 的条件）。按真实乘区区分 5 类辅助：前置被动辅助（`support_atk_pct`/`support_def_pct`，无需先手）、后置被动辅助（`post_support_atk_pct`/`post_support_def_pct`，**须 B 放 A 前面先手触发**或跨回合持续）、必杀辅助（`sa_support_atk_pct`/`sa_support_def_pct`，**须 B 先手放必杀**或 ≥2 回合跨回合）、主动技辅助（`active_support_atk_pct`/`active_support_def_pct`）、领域辅助（`domain_support_atk_pct`/`domain_support_def_pct`）。澄清时只确认影响 A 的站位或吃珠触发条件。
- **技能玉（珠子）、领域与道具**：用户说「+400 防珠子 / +900 攻珠子」等白值技能玉时传 `skill_orb_def` / `skill_orb_atk`；连击/暴击/必杀威力珠调整 `potential_aa_level` / `potential_crit_level` / `sa_boost_nodes`（闪避珠暂不支持，需如实说明）。主卡自身领域传 `active_domain_ids`；外部/队友领域若给了百分比直接传 `domain_support_atk_pct` / `domain_support_def_pct`，若只说了角色名未给数值，可先查该卡的 `get_card_detail.domains` 取出匹配加成再填入（敌方受击增伤型领域暂不参与承伤乘算，需如实说明）。道具减伤传 `item_dr_pct`（维斯 40、依卡洛斯 35）。

- **Boss 条件澄清**：指定 Boss 时先用 `search_challenges` 与 `get_boss_detail` 读取真实阶段、必杀与机制。若有多阶段/多必杀、可叠层攻防强化或暴击扣防，且用户未指定，必须用 `ask_user_clarification` 让用户选择阶段与条件（0层/半层/满层、是否按暴击等）；可与卡片条件同批或分步确认，不替用户假设。
- **卡片焦点匹配（`display_focus`）**：单次 `calc_card_panel` 传入 `display_focus` 及 Boss 条件（`boss_name`/`battle_number`/`phase_number`/`enemy_base_normal_atk`/`enemy_base_super_atk`/`enemy_super_atk_raise_pct`/`enemy_has_supered_this_turn`/`enemy_mechanism_boost_pcts`）。扛不扛得住/承伤/吃必杀传 `taken`，纯问防御/站位传 `defense`，纯问攻击/输出传 `attack`，问能打多少伤害传 `dealt`，问全面面板传 `both`。

- 首算用 `calc_card_panel` 传 `card_id` 和高层语义条件，严禁手填底层乘区、必杀倍率或链接加成。优先用户指定条件，否则按最高可用觉醒、满破和 `link_preset="COMMON_5"` 测算。满破 `potential_percent=100` 默认 `sa_boost_nodes=15`（+75%），55% 默认 6。全链接用 `FULL`，无链接用 `NONE`，精确组合只传 `active_link_ids`。
- 用 `enabled_effect_ids`、`disabled_effect_ids` 和 `effect_stacks` 指定效果开关及层数，用 `turn_phase_key` 选择一个回合窗口。必杀叠攻用 `sa_stack_count`，不与被动层数混用。一次计算读取动前、动后与回合结果，不拆分重复调用。
- **跨回合必杀叠防（`sa_def_stack_count`）**：前序回合已叠加的必杀叠防常驻于必杀防御乘区，**动前防御与动前受击防御就能吃到**；只有本回合尚未打出的必杀加防才仅计入动后。角色若主必杀叠攻、追击必杀叠防，必须分别传 `sa_stack_count`（主必杀叠攻总层数）和 `sa_def_stack_count`（行动前已叠防层数，如前 4 回合每回合 2 发追击叠防传 `8`），严禁把叠防层数塞进 `sa_stack_count` 污染攻击面板，也严禁在正文声称“前序回合叠的必杀防御动前吃不到”。
- **永久（`isForever` / ∞）与多回合（≥2 回合）触发被动**：这类被动在前序回合触发后，效果会保留到战斗结束或持续回合结束，下一次登场时**动前防御与动前受击防御就会吃到它**，且仍位于**后置被动乘区**与前置乘区相乘（绝不能并入前置乘区加算）。第 3 回合及以后且已启用此类被动时，后端默认按已触发延续；若前序回合仅叠了部分层数（如上回合 1 层、本回合叠满 3 层），或要测第 1 回合未触发 / 强制指定已触发，用 `pre_action_effect_stacks`（或 `pre_action_effect_ids`）精确指定。仅限 1 回合的受击/攻击被动不可跨回合带入动前。
- **协同/条件必杀（`extraSupers`）**：若 `get_card_detail` 返回非空 `extraSupers` 且用户确认满足搭档条件（如「有贝吉塔」），必须调用 `calc_card_panel(patch_previous=True, primary_super_skill_id=<skillId>)` 重算，让置顶面板卡片、回合总输出和正文保持完全一致；严禁只在正文里引用联动必杀数值而让面板卡片停留在默认必杀。
- **按本轮意图决定是否沿用上轮缓存，禁止每轮无条件复用。** 同卡同场景局部微调（如切全链接、改 55% 潜能、改层数）时传 `patch_previous=True`，只填变化项。改为 55% 且采用默认节点时同时传 `potential_percent=55, sa_boost_nodes=6`。继续测算同一 Boss 时传 `display_focus="taken"` 或 `"dealt"`，或传入新的 Boss 参数。
- 转纯面板时重新核对攻防被动，换卡或无基准时用 `patch_previous=False` 起算。仅成功结果可作基准。
- 指定 Boss 时用 `search_challenges`（红区=究极的危险地带、蓝区=至高的壮阔战役；古拉=克维拉、沙鲁=赛鲁等）、`get_boss_detail` 核对阶段，传 `boss_map_id` 或敌方攻击面板、属性、攻击类型及暴击条件，读取 `damageResult`。独立伤害测算仍用 `calc_battle_damage`。
- **极限承伤压测与达标方案**：自定义攻击不搜副本。缺 `enemy_prop_type` 时用 `ask_user_clarification` 依次列极速、极技、极知、极力、极体，开放自定义输入，提示回复序号或具体属性。
  - **自身机制** 属性明确后，先核对 `antiSuperCountermeasures` 与被动文本，说明闪避（回避）、必杀无效化、必杀反击、复活及延迟/鬼魂类主动技的适用攻击、触发条件与概率。
  - **自身成长** 核对跨回合叠防（`sa_def_stack_count`）、永久或多回合被动（`pre_action_effect_ids`）、主动技、领域与全属性格挡。动前只计受击时已生效的效果。
  - 「能不能动前吃 X 必杀不死」「怎么吃住」优先直接调 1 次 `stress_test_card(focus_mode="SURVIVAL", enemy_attack_panel=..., enemy_prop_type=..., enemy_attack_type="SUPER")`。换算整数（`2000w=20000000`），平 A 用 `NORMAL`，已知叠防层数传 `stack_count_hint`。
  - 按 `stressTiers` 的裸接 / 单维斯 / 双维斯 / 叠防 + 维斯各档实算承伤对比队伍血线，区分动前与动后，结合 `countermeasures`、`stressSummary` 给出可行方案。仅引用返回的档位，不再反复微调调用。
- **单回合输出 / 秒杀 Boss 压测**：
  - 纯输出（「能不能一回合打 2 亿」）：不搜副本，调 `calc_card_panel(display_focus="attack")`，用 `turnSummary` 的保底（`guaranteedTurn`）、期望（`expectedTurn`）、极限（`maxTurn`）回合总攻及期望有效总攻对比目标，区分单发面板与回合总输出。
  - 「能不能一回合打死 xx 副本」确认 Boss 和阶段后优先直接调 1 次 `stress_test_card(focus_mode="KILL_CHECK", boss_map_id=..., battle_number=..., phase_number=...)`。必要时先用 `search_challenges`、`get_boss_detail` 确认目标。按 `stressTiers` 的实际回合伤害对比 Boss 血量，结合 `countermeasures`、`stressSummary` 直接给出结论，不反复微调，严禁用原始攻击面板对比血量。

## 实战结论

本次返回的 `combatSnapshot` 是实战判断的唯一事实源。分别核对动前/动后减伤、全属性格挡、总暴击率与反必杀对策；按 `slot1Verdict` 和 `slot23Verdict` 分别说明一号位与二三号位表现，逐项尊重 `benchmarkVerdicts` 的基准承伤。严禁心算减伤、把概率对策写成必定生效，或与基准承伤矛盾地宣称“稳接红区”。缺少快照或对应基准时明确说明无法判断。

前端已置顶展示面板。用 3–5 句玩家用语说明实际条件、关键站位和可选微调，不复述整表。仅 `forms` 非空时建议查看变身形态。
