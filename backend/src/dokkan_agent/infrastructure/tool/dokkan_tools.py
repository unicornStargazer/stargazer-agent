"""由 dokkan-web 负责卡片消歧和战斗档案，其他查询保留原摘要。"""

import math
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from dokkan_agent.application.runtime.context import RunContext
from dokkan_agent.application.tool.function_tool import ExecutableTool, FunctionTool, ToolParameters
from dokkan_agent.infrastructure.dokkan.client import DokkanWebClient, DokkanWebError
from dokkan_agent.infrastructure.dokkan.mappers import (
    summarize_card_list,
    summarize_category_list,
    summarize_challenge_detail,
    summarize_challenge_list,
    summarize_challenge_map,
)

# 卡片专属接口。
RESOLVE_PATH = '/agent/cards/resolve'
PROFILE_PATH = '/agent/cards/calc-profile'


class SearchCardsParameters(ToolParameters):
    query: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    keyword: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    prop_type: Annotated[str | None, Field(min_length=1, max_length=24)] = None
    rarity: Annotated[str | None, Field(min_length=1, max_length=8)] = None
    category_id: Annotated[int | None, Field(ge=1)] = None
    include_transformed_forms: bool = True
    page_size: Annotated[int, Field(ge=1, le=10)] = 8


class CardParameters(ToolParameters):
    @model_validator(mode='before')
    @classmethod
    def normalize_keys(cls, value: Any) -> object:
        # 仅兼容澄清文本中的别名，重复字段仍拒绝。
        mapping = isinstance(value, dict)
        if not mapping:
            return value
        data = value.copy()
        for alias, key in (('cardId', 'card_id'), ('stateKey', 'state_key')):
            if alias in data and key not in data:
                data[key] = data.pop(alias)
        return data

    @field_validator('card_id', mode='before', check_fields=False)
    @classmethod
    def parse_id(cls, value: Any) -> object:
        """兼容十进制文本与正整数浮点数，其他值交给严格校验。"""
        match value:
            case str():
                text = value.strip()
                digits = text.isdecimal()
                if digits:
                    value = int(text)
            case float():
                finite = math.isfinite(value)
                integral = value.is_integer()
                if finite and integral and value > 0:
                    value = int(value)
        return value


class GetCardDetailParameters(CardParameters):
    card_id: Annotated[int, Field(ge=1)]
    state_key: Literal['base', 'eza', 'seza'] | None = None


class SearchCategoriesParameters(ToolParameters):
    keyword: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    page_size: Annotated[int, Field(ge=1, le=20)] = 15


class SearchChallengesParameters(ToolParameters):
    keyword: Annotated[str | None, Field(min_length=1, max_length=64, description="副本别名或官方名，可与 Boss 名组合，如「红区古拉」「蓝区沙鲁」。")] = None
    page_size: Annotated[int, Field(ge=1, le=10)] = 8


class GetBossDetailParameters(ToolParameters):
    @field_validator('event_id', 'map_id', mode='before')
    @classmethod
    def parse_id(cls, value: Any) -> object:
        parsed = CardParameters.parse_id(value)
        return parsed

    event_id: Annotated[int | None, Field(ge=1)] = None
    map_id: Annotated[int | None, Field(ge=1)] = None


class DokkanQueryOutput(BaseModel):
    ok: bool
    data: dict[str, Any] | None = None
    service_error: bool = False
    error_code: str | None = None
    error_message: str | None = None


def _error_output(error: DokkanWebError) -> DokkanQueryOutput:
    # 业务校验失败不代表服务异常。
    service_error = error.code != "DOKKAN_BUSINESS_ERROR"
    output = DokkanQueryOutput(ok=False, service_error=service_error, error_code=error.code, error_message=error.message)
    return output


def create_dokkan_query_tools(client: DokkanWebClient) -> tuple[ExecutableTool, ...]:
    """创建 5 个只读业务查询工具；不暴露任何写入/同步接口。"""

    async def search_cards(parameters: SearchCardsParameters, context: RunContext) -> DokkanQueryOutput:
        """原样发送查询，兼容旧的 keyword 参数。"""
        filters = {
            'query': parameters.query or parameters.keyword,
            'propType': parameters.prop_type,
            'rarity': parameters.rarity,
            'categoryId': parameters.category_id,
            'includeTransformedForms': parameters.include_transformed_forms,
            'limit': parameters.page_size,
        }
        entries = filters.items()
        payload = {key: value for key, value in entries if value is not None}
        try:
            model = await client.post(RESOLVE_PATH, payload)
            summary = summarize_card_list(model)
        except DokkanWebError as error:
            failed = _error_output(error)
            return failed
        output = DokkanQueryOutput(ok=True, data=summary)
        return output

    async def get_card_detail(parameters: GetCardDetailParameters, context: RunContext) -> DokkanQueryOutput:
        """保留战斗档案的效果 ID、澄清条件和形态信息。"""
        payload: dict[str, Any] = {'cardId': parameters.card_id}
        if parameters.state_key is not None:
            payload['stateKey'] = parameters.state_key
        try:
            model = await client.post(PROFILE_PATH, payload)
        except DokkanWebError as error:
            failed = _error_output(error)
            return failed
        valid = isinstance(model, dict)
        if not valid or not model:
            missing = DokkanQueryOutput(ok=False, error_code="NOT_FOUND", error_message="未找到对应的卡片详情。")
            return missing
        output = DokkanQueryOutput(ok=True, data=model)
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

    tool_search_cards = FunctionTool(name="search_cards", description="按原始 query（兼容 keyword，支持黑话和变身形态）、属性（如 超技/极技）、稀有度或类别检索 Dokkan 卡片候选列表与 cardId。", parameters=SearchCardsParameters, output=DokkanQueryOutput, handler=search_cards)
    tool_card_detail = FunctionTool(name="get_card_detail", description="按 card_id 和可选 state_key 获取战斗档案、效果 ID、澄清条件、回合阶段、链接预设和形态。", parameters=GetCardDetailParameters, output=DokkanQueryOutput, handler=get_card_detail)
    tool_categories = FunctionTool(name="search_categories", description="按关键词查询 Dokkan 类别目录及 categoryId。", parameters=SearchCategoriesParameters, output=DokkanQueryOutput, handler=search_categories)
    tool_challenges = FunctionTool(name="search_challenges", description="检索高难挑战活动列表与 eventId。支持副本别名（红区=究极的危险地带、蓝区=至高的壮阔战役），可与 Boss 名组合检索，如「红区古拉」「蓝区沙鲁」。", parameters=SearchChallengesParameters, output=DokkanQueryOutput, handler=search_challenges)
    tool_boss_detail = FunctionTool(name="get_boss_detail", description="传 event_id 查询关卡和 mapId，传 map_id 查询 Boss 各阶段攻防、减伤与机制。", parameters=GetBossDetailParameters, output=DokkanQueryOutput, handler=get_boss_detail)
    return tool_search_cards, tool_card_detail, tool_categories, tool_challenges, tool_boss_detail
