"""将 dokkan-web 原始大对象裁剪为低噪音摘要，避免撑爆 Agent 披露预算。"""

from typing import Any

CARD_LIST_FIELDS = (
    "cardId",
    "cardIcon",
    "cardName",
    "aliases",
    "title",
    "propType",
    "rarity",
    "cost",
    "ezaFlag",
    "superEzaFlag",
    "dokkanFesFlag",
    "carnivalFlag",
)
CARD_DETAIL_FIELDS = (
    "cardId",
    "cardIcon",
    "cardName",
    "aliases",
    "title",
    "propType",
    "rarity",
    "cost",
    "ezaFlag",
    "superEzaFlag",
    "baseCardId",
    "nextCardId",
)
FORM_FIELDS = ("cardId", "cardName", "title", "propType")
CATEGORY_FIELDS = ("categoryId", "categoryName", "categoryNameEn")
CHALLENGE_LIST_FIELDS = ("eventId", "eventName", "stageCount", "mapCount", "latestStageTime")
MAP_BRIEF_FIELDS = ("mapId", "difficultyName", "dataStatus")
ENEMY_FIELDS = ("id", "name", "element", "hp", "atk", "def", "dr", "max_attacks", "base_sa_chance")


def _as_dict(value: Any) -> dict[str, Any]:
    is_dict = isinstance(value, dict)
    if is_dict:
        return value
    return {}


def _get_list(source: dict[str, Any], key: str) -> list[Any]:
    value = source.get(key)
    is_list = isinstance(value, list)
    if is_list:
        return value
    return []


def _first_value(source: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = source.get(key)
        if value:
            return value
    return None


def _pick(source: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    picked: dict[str, Any] = {}
    for key in keys:
        value = source.get(key)
        if value is not None:
            picked[key] = value
    return picked


def _trim_text(value: Any, max_len: int) -> str | None:
    if value is None:
        return None
    text = str(value)
    stripped = text.strip()
    if not stripped:
        return None
    length = len(stripped)
    if length <= max_len:
        return stripped
    truncated = stripped[:max_len]
    return f"{truncated}..."


def _get_trimmed(source: dict[str, Any], key: str, max_len: int) -> str | None:
    value = source.get(key)
    trimmed = _trim_text(value, max_len)
    return trimmed


def summarize_card_list(model: Any) -> dict[str, Any]:
    data = _as_dict(model)
    raw_items = _get_list(data, "data")
    items: list[dict[str, Any]] = []
    for raw in raw_items:
        row = _as_dict(raw)
        item = _pick(row, CARD_LIST_FIELDS)
        raw_categories = _get_list(row, "categoryList")
        item["categories"] = raw_categories[:8]
        raw_links = _get_list(row, "linkList")
        item["links"] = raw_links
        items.append(item)
    fallback_total = len(items)
    total = data.get("total", fallback_total)
    result = {"total": total, "items": items}
    return result


def _summarize_state(raw_state: Any) -> dict[str, Any]:
    state = _as_dict(raw_state)
    specials: list[dict[str, Any]] = []
    raw_specials = _get_list(state, "specialSkills")
    for raw_sa in raw_specials:
        sa = _as_dict(raw_sa)
        sa_name = sa.get("name")
        sa_ki = sa.get("ki")
        raw_effect = _first_value(sa, ("effect", "description"))
        sa_effect = _trim_text(raw_effect, 240)
        sa_item = {"name": sa_name, "ki": sa_ki, "effect": sa_effect}
        specials.append(sa_item)
    actives: list[dict[str, Any]] = []
    raw_actives = _get_list(state, "activeSkills")
    for raw_act in raw_actives:
        act = _as_dict(raw_act)
        act_name = act.get("name")
        act_cond = _get_trimmed(act, "condition", 180)
        raw_act_eff = _first_value(act, ("effect", "description"))
        act_eff = _trim_text(raw_act_eff, 240)
        act_item = {"name": act_name, "condition": act_cond, "effect": act_eff}
        actives.append(act_item)
    leader_skill = _get_trimmed(state, "leaderSkill", 320)
    passive_skill = _get_trimmed(state, "passiveSkill", 5000)
    domains = _get_list(state, "passiveDomains")
    state_key = state.get("stateKey")
    lv_max = state.get("lvMax")
    sa_lv_max = state.get("saLvMax")
    hp_val = state.get("hpValue")
    atk_val = state.get("atkValue")
    def_val = state.get("defValue")
    summary = {
        "stateKey": state_key,
        "lvMax": lv_max,
        "saLvMax": sa_lv_max,
        "hp": hp_val,
        "atk": atk_val,
        "def": def_val,
        "leaderSkill": leader_skill,
        "passiveSkill": passive_skill,
        "passiveDomains": domains,
        "specialSkills": specials,
        "activeSkills": actives,
    }
    return summary


def summarize_card_detail(model: Any) -> dict[str, Any]:
    card = _as_dict(model)
    result = _pick(card, CARD_DETAIL_FIELDS)
    states: list[dict[str, Any]] = []
    raw_states = _get_list(card, "states")
    for raw_state in raw_states:
        summarized = _summarize_state(raw_state)
        states.append(summarized)
    forms: list[dict[str, Any]] = []
    raw_forms = _get_list(card, "forms")
    for raw_form in raw_forms:
        form = _as_dict(raw_form)
        form_item = _pick(form, FORM_FIELDS)
        forms.append(form_item)
    links: list[dict[str, Any]] = []
    raw_link_details = _get_list(card, "linkDetails")
    for raw_link in raw_link_details:
        link = _as_dict(raw_link)
        link_name = _first_value(link, ("linkName", "name"))
        raw_lv1 = _first_value(link, ("level1Description", "lv1Description", "description"))
        raw_lv10 = _first_value(link, ("level10Description", "lv10Description"))
        lv1_text = _trim_text(raw_lv1, 120)
        lv10_text = _trim_text(raw_lv10, 120)
        link_item = {"name": link_name, "lv1": lv1_text, "lv10": lv10_text}
        links.append(link_item)
    categories = _get_list(card, "categories")
    fallback_links = _get_list(card, "links")
    result["categories"] = categories
    result["links"] = links if links else fallback_links
    result["forms"] = forms
    result["states"] = states
    return result


def summarize_category_list(model: Any) -> dict[str, Any]:
    data = _as_dict(model)
    raw_items = _get_list(data, "data")
    items: list[dict[str, Any]] = []
    for raw in raw_items:
        row = _as_dict(raw)
        item = _pick(row, CATEGORY_FIELDS)
        items.append(item)
    fallback_total = len(items)
    total = data.get("total", fallback_total)
    result = {"total": total, "items": items}
    return result


def summarize_challenge_list(model: Any) -> dict[str, Any]:
    data = _as_dict(model)
    raw_items = _get_list(data, "data")
    items: list[dict[str, Any]] = []
    for raw in raw_items:
        row = _as_dict(raw)
        item = _pick(row, CHALLENGE_LIST_FIELDS)
        items.append(item)
    fallback_total = len(items)
    total = data.get("total", fallback_total)
    result = {"total": total, "items": items}
    return result


def summarize_challenge_detail(model: Any) -> dict[str, Any]:
    event = _as_dict(model)
    stages: list[dict[str, Any]] = []
    raw_stages = _get_list(event, "stages")
    for raw_stage in raw_stages:
        stage = _as_dict(raw_stage)
        maps: list[dict[str, Any]] = []
        raw_maps = _get_list(stage, "maps")
        for raw_map in raw_maps:
            mp = _as_dict(raw_map)
            map_item = _pick(mp, MAP_BRIEF_FIELDS)
            maps.append(map_item)
        stage_id = stage.get("stageId")
        stage_name = stage.get("stageName")
        stage_item = {"stageId": stage_id, "stageName": stage_name, "maps": maps}
        stages.append(stage_item)
    event_id = event.get("eventId")
    event_name = event.get("eventName")
    stage_count = event.get("stageCount")
    result = {
        "eventId": event_id,
        "eventName": event_name,
        "stageCount": stage_count,
        "stages": stages,
    }
    return result


def _summarize_enemy(raw_enemy: Any) -> dict[str, Any]:
    enemy = _as_dict(raw_enemy)
    summary = _pick(enemy, ENEMY_FIELDS)
    attacks: list[dict[str, Any]] = []
    raw_attacks = _get_list(enemy, "attacks")
    for raw_atk in raw_attacks[:6]:
        atk = _as_dict(raw_atk)
        atk_name = atk.get("name")
        atk_val = _first_value(atk, ("atk", "damage"))
        raw_eff = _first_value(atk, ("effect", "description"))
        atk_eff = _trim_text(raw_eff, 180)
        atk_item = {"name": atk_name, "atk": atk_val, "effect": atk_eff}
        attacks.append(atk_item)
    skills: list[str] = []
    raw_skills = _get_list(enemy, "skills")
    for raw_skill in raw_skills[:12]:
        is_dict = isinstance(raw_skill, dict)
        if is_dict:
            title = _first_value(raw_skill, ("name", "title"))
            desc = _first_value(raw_skill, ("description", "effect"))
            combined = f"{title}: {desc}" if title and desc else (title or desc)
            trimmed = _trim_text(combined, 160)
        else:
            trimmed = _trim_text(raw_skill, 160)
        if trimmed:
            skills.append(trimmed)
    summary["skills"] = skills
    summary["attacks"] = attacks
    return summary


def summarize_challenge_map(model: Any) -> dict[str, Any]:
    detail = _as_dict(model)
    battles: list[dict[str, Any]] = []
    raw_battles = _get_list(detail, "battles")
    for raw_battle in raw_battles:
        battle = _as_dict(raw_battle)
        rounds: list[dict[str, Any]] = []
        raw_rounds = _get_list(battle, "rounds")
        for raw_round in raw_rounds:
            rnd = _as_dict(raw_round)
            enemies: list[dict[str, Any]] = []
            raw_enemies = _get_list(rnd, "enemies")
            for raw_enemy in raw_enemies:
                summarized = _summarize_enemy(raw_enemy)
                enemies.append(summarized)
            phase_num = rnd.get("phaseNumber")
            comment = _get_trimmed(rnd, "comment", 180)
            round_item = {"phaseNumber": phase_num, "comment": comment, "enemies": enemies}
            rounds.append(round_item)
        battle_num = battle.get("battleNumber")
        boss_flag = battle.get("bossFlag")
        battle_item = {"battleNumber": battle_num, "bossFlag": boss_flag, "rounds": rounds}
        battles.append(battle_item)
    map_id = detail.get("mapId")
    difficulty = detail.get("difficultyName")
    data_status = detail.get("dataStatus")
    result = {
        "mapId": map_id,
        "difficultyName": difficulty,
        "dataStatus": data_status,
        "battles": battles,
    }
    return result
