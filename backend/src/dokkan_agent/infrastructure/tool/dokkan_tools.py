"""dokkan-web 只读查询工具：卡片检索（含属性规范化与模糊拆词召回）、详情、类别与 Boss 阶段机制。"""

import re
from typing import Annotated, Any

from pydantic import BaseModel, Field

from dokkan_agent.application.runtime.context import RunContext
from dokkan_agent.application.tool.function_tool import ExecutableTool, FunctionTool, ToolParameters
from dokkan_agent.infrastructure.dokkan.client import DokkanWebClient, DokkanWebError
from dokkan_agent.infrastructure.dokkan.mappers import (
    summarize_card_detail,
    summarize_card_list,
    summarize_category_list,
    summarize_challenge_detail,
    summarize_challenge_list,
    summarize_challenge_map,
)

PROP_TYPE_ALIASES: dict[str, str] = {
    "超速": "超速",
    "SUPER_AGL": "超速",
    "超技": "超技",
    "SUPER_TEQ": "超技",
    "超知": "超知",
    "SUPER_INT": "超知",
    "超力": "超力",
    "SUPER_STR": "超力",
    "超体": "超体",
    "SUPER_PHY": "超体",
    "极速": "极速",
    "EXTREME_AGL": "极速",
    "极技": "极技",
    "EXTREME_TEQ": "极技",
    "极知": "极知",
    "EXTREME_INT": "极知",
    "极力": "极力",
    "EXTREME_STR": "极力",
    "极体": "极体",
    "EXTREME_PHY": "极体",
}

NOISE_PATTERN = re.compile(r"(?:\d+周年|极限|超极限|满破|零破|0破|LR|UR|SSR|EZA|SEZA|人造人|号)", re.IGNORECASE)
TOKEN_SPLIT_PATTERN = re.compile(r"[\s&＆/／+＋、,，·\-_()（）\[\]【】]+")


def _normalize_prop_type(raw: str | None) -> str | None:
    if not raw:
        return None
    stripped = raw.strip()
    upper = stripped.upper()
    pairs = PROP_TYPE_ALIASES.items()
    for key, canonical in pairs:
        if key in upper or key in stripped:
            return canonical
    return None


def _extract_fuzzy_tokens(keyword: str) -> list[str]:
    tokens: list[str] = []
    cleaned = NOISE_PATTERN.sub(" ", keyword)
    parts = TOKEN_SPLIT_PATTERN.split(cleaned)
    for part in parts:
        piece = part.strip()
        if piece and piece not in tokens:
            tokens.append(piece)
    raw_parts = TOKEN_SPLIT_PATTERN.split(keyword)
    for part in raw_parts:
        piece = part.strip()
        if piece and piece not in tokens:
            tokens.append(piece)
    return tokens


def _score_card_item(item: dict[str, Any], tokens: list[str]) -> int:
    name_val = item.get("cardName")
    title_val = item.get("title")
    name_text = ""
    if name_val:
        name_text = str(name_val)
    title_text = ""
    if title_val:
        title_text = str(title_val)
    combined = f"{name_text} {title_text}"
    score = 0
    for token in tokens:
        if token in name_text:
            score += 3
        elif token in combined:
            score += 1
    return score


def _rank_items(items: list[dict[str, Any]], tokens: list[str], limit: int) -> list[dict[str, Any]]:
    scored: list[tuple[int, int, dict[str, Any]]] = []
    numbered = enumerate(items)
    for idx, item in numbered:
        score = _score_card_item(item, tokens)
        scored.append((-score, idx, item))
    scored.sort()
    ranked: list[dict[str, Any]] = []
    for _, _, item in scored[:limit]:
        ranked.append(item)
    return ranked


class SearchCardsParameters(ToolParameters):
    keyword: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    prop_type: Annotated[str | None, Field(min_length=1, max_length=24)] = None
    rarity: Annotated[str | None, Field(min_length=1, max_length=8)] = None
    category_id: Annotated[int | None, Field(ge=1)] = None
    page_num: Annotated[int, Field(ge=1, le=50)] = 1
    page_size: Annotated[int, Field(ge=1, le=10)] = 8


class GetCardDetailParameters(ToolParameters):
    card_id: Annotated[int, Field(ge=1)]


class SearchCategoriesParameters(ToolParameters):
    keyword: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    page_size: Annotated[int, Field(ge=1, le=20)] = 15


class SearchChallengesParameters(ToolParameters):
    keyword: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    page_size: Annotated[int, Field(ge=1, le=10)] = 8


class GetBossDetailParameters(ToolParameters):
    event_id: Annotated[int | None, Field(ge=1)] = None
    map_id: Annotated[int | None, Field(ge=1)] = None


class DokkanQueryOutput(BaseModel):
    ok: bool
    data: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None


def _error_output(error: DokkanWebError) -> DokkanQueryOutput:
    output = DokkanQueryOutput(ok=False, error_code=error.code, error_message=error.message)
    return output


def _build_card_payload(parameters: SearchCardsParameters, keyword: str | None, prop_type: str | None, page_size: int) -> dict[str, Any]:
    payload: dict[str, Any] = {"pageNum": parameters.page_num, "pageSize": page_size}
    if keyword:
        payload["cardName"] = keyword
    if prop_type:
        payload["propType"] = prop_type
    if parameters.rarity:
        payload["rarity"] = parameters.rarity
    if parameters.category_id is not None:
        payload["categoryIds"] = [parameters.category_id]
    return payload


def create_dokkan_query_tools(client: DokkanWebClient) -> tuple[ExecutableTool, ...]:
    """创建 5 个只读业务查询工具；不暴露任何写入/同步接口。"""

    async def _fuzzy_card_fallback(parameters: SearchCardsParameters, norm_prop: str | None) -> dict[str, Any] | None:
        keyword = parameters.keyword
        if not keyword:
            return None
        tokens = _extract_fuzzy_tokens(keyword)
        for token in tokens[:3]:
            if token == keyword:
                continue
            payload = _build_card_payload(parameters, token, norm_prop, 20)
            model = await client.post("/cards/list", payload)
            summary = summarize_card_list(model)
            items = summary["items"]
            if items:
                ranked = _rank_items(items, tokens, parameters.page_size)
                summary["items"] = ranked
                summary["fuzzyNote"] = f"原词未精确命中，已按「{token}」模糊召回并按相关度排序"
                return summary
        if norm_prop and tokens:
            primary = tokens[0]
            relaxed_payload = _build_card_payload(parameters, primary, None, 20)
            model = await client.post("/cards/list", relaxed_payload)
            summary = summarize_card_list(model)
            items = summary["items"]
            if items:
                ranked = _rank_items(items, tokens, parameters.page_size)
                summary["items"] = ranked
                summary["fuzzyNote"] = f"按属性「{norm_prop}」未命中，已放宽属性筛选并按「{primary}」模糊召回"
                return summary
        return None

    async def search_cards(parameters: SearchCardsParameters, context: RunContext) -> DokkanQueryOutput:
        norm_prop = _normalize_prop_type(parameters.prop_type)
        payload = _build_card_payload(parameters, parameters.keyword, norm_prop, parameters.page_size)
        try:
            model = await client.post("/cards/list", payload)
            summary = summarize_card_list(model)
            items = summary["items"]
            if not items and parameters.keyword:
                fallback = await _fuzzy_card_fallback(parameters, norm_prop)
                if fallback is not None:
                    summary = fallback
        except DokkanWebError as error:
            failed = _error_output(error)
            return failed
        output = DokkanQueryOutput(ok=True, data=summary)
        return output

    async def get_card_detail(parameters: GetCardDetailParameters, context: RunContext) -> DokkanQueryOutput:
        payload = {"cardId": parameters.card_id}
        try:
            model = await client.post("/cards/detail", payload)
        except DokkanWebError as error:
            failed = _error_output(error)
            return failed
        if not model:
            missing = DokkanQueryOutput(ok=False, error_code="NOT_FOUND", error_message="未找到对应的卡片详情。")
            return missing
        summary = summarize_card_detail(model)
        output = DokkanQueryOutput(ok=True, data=summary)
        return output

    async def search_categories(parameters: SearchCategoriesParameters, context: RunContext) -> DokkanQueryOutput:
        payload: dict[str, Any] = {"pageNum": 1, "pageSize": parameters.page_size}
        if parameters.keyword:
            payload["keyword"] = parameters.keyword
        try:
            model = await client.post("/categories/list", payload)
        except DokkanWebError as error:
            failed = _error_output(error)
            return failed
        summary = summarize_category_list(model)
        output = DokkanQueryOutput(ok=True, data=summary)
        return output

    async def search_challenges(parameters: SearchChallengesParameters, context: RunContext) -> DokkanQueryOutput:
        payload: dict[str, Any] = {"pageNum": 1, "pageSize": parameters.page_size}
        if parameters.keyword:
            payload["eventName"] = parameters.keyword
        try:
            model = await client.post("/challenges/list", payload)
        except DokkanWebError as error:
            failed = _error_output(error)
            return failed
        summary = summarize_challenge_list(model)
        output = DokkanQueryOutput(ok=True, data=summary)
        return output

    async def get_boss_detail(parameters: GetBossDetailParameters, context: RunContext) -> DokkanQueryOutput:
        if parameters.map_id is not None:
            map_payload = {"mapId": parameters.map_id}
            try:
                model = await client.post("/challenges/map/detail", map_payload)
            except DokkanWebError as error:
                failed = _error_output(error)
                return failed
            summary = summarize_challenge_map(model)
            output = DokkanQueryOutput(ok=True, data=summary)
            return output
        if parameters.event_id is not None:
            event_payload = {"eventId": parameters.event_id}
            try:
                model = await client.post("/challenges/detail", event_payload)
            except DokkanWebError as error:
                failed = _error_output(error)
                return failed
            summary = summarize_challenge_detail(model)
            output = DokkanQueryOutput(ok=True, data=summary)
            return output
        invalid = DokkanQueryOutput(ok=False, error_code="MISSING_ID", error_message="请至少提供 event_id 或 map_id。")
        return invalid

    tool_search_cards = FunctionTool(name="search_cards", description="按名称（支持简称与模糊拆词召回）、属性（如 超技/极技）、稀有度或类别检索 Dokkan 卡片候选列表与 cardId。", parameters=SearchCardsParameters, output=DokkanQueryOutput, handler=search_cards)
    tool_card_detail = FunctionTool(name="get_card_detail", description="按 cardId 读取卡片白值、队长技、被动、必杀、主动技、领域、Link 与变身形态。", parameters=GetCardDetailParameters, output=DokkanQueryOutput, handler=get_card_detail)
    tool_categories = FunctionTool(name="search_categories", description="按关键词查询 Dokkan 类别目录及 categoryId。", parameters=SearchCategoriesParameters, output=DokkanQueryOutput, handler=search_categories)
    tool_challenges = FunctionTool(name="search_challenges", description="按关键词检索红区等高难挑战活动列表与 eventId。", parameters=SearchChallengesParameters, output=DokkanQueryOutput, handler=search_challenges)
    tool_boss_detail = FunctionTool(name="get_boss_detail", description="传 event_id 查询关卡和 mapId，传 map_id 查询 Boss 各阶段攻防、减伤与机制。", parameters=GetBossDetailParameters, output=DokkanQueryOutput, handler=get_boss_detail)
    return tool_search_cards, tool_card_detail, tool_categories, tool_challenges, tool_boss_detail
