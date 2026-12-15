"""Agent 内核装配：向领域端口注入实际实现；不会主动发送模型请求。"""

from dokkan_agent.application.runtime.context_builder import ContextBuilder
from dokkan_agent.application.runtime.runner import AgentRunner
from dokkan_agent.application.skill.service import SkillService
from dokkan_agent.application.tool.function_tool import ExecutableTool
from dokkan_agent.application.tool.registry import ToolRegistry
from dokkan_agent.bootstrap.settings import RuntimeSettings
from dokkan_agent.domain.agent.budget import RunLimits
from dokkan_agent.domain.agent.ports import ModelGateway
from dokkan_agent.domain.skill.ports import SkillCatalog
from dokkan_agent.infrastructure.dokkan.client import DokkanWebClient
from dokkan_agent.infrastructure.tool.clarification_tool import create_clarification_tool
from dokkan_agent.infrastructure.tool.dokkan_calc_tools import create_dokkan_calc_tools
from dokkan_agent.infrastructure.tool.dokkan_tools import create_dokkan_query_tools
from dokkan_agent.infrastructure.tool.skill_tools import create_skill_tools


def create_agent_runner(model: ModelGateway, catalog: SkillCatalog, dokkan_client: DokkanWebClient | None = None) -> AgentRunner:
    """正式集合注册 Skill 工具；配置了 dokkanWeb 时同时注册 Dokkan 查询/计算工具与主动澄清工具。"""
    skills = SkillService(catalog)
    skill_tools = create_skill_tools(skills)
    registered: list[ExecutableTool] = list(skill_tools)
    if dokkan_client is not None:
        query_tools = create_dokkan_query_tools(dokkan_client)
        calc_tools = create_dokkan_calc_tools(dokkan_client)
        clarification_tool = create_clarification_tool()
        registered.extend(query_tools)
        registered.extend(calc_tools)
        registered.append(clarification_tool)
    tools = ToolRegistry(registered)
    builder = ContextBuilder(skills, tools)
    runner = AgentRunner(model, tools, builder)
    return runner


def create_run_limits(settings: RuntimeSettings) -> RunLimits:
    """配置 DTO 到纯领域对象的显式边界，不让运行器依赖 Pydantic 配置。"""
    values = settings.model_dump()
    limits = RunLimits(**values)
    return limits
