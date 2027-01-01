"""资源装配与关闭：显式配置的存储、Skill 快照和 HTTP 连接池只在启动时建立。"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

import httpx
from fastapi import FastAPI
from starlette.types import Lifespan

from dokkan_agent.bootstrap.logging_config import configure_logging
from dokkan_agent.bootstrap.runtime import create_agent_runner
from dokkan_agent.bootstrap.services import create_http_services
from dokkan_agent.bootstrap.settings import DokkanWebSettings, LoadedSettings
from dokkan_agent.domain.agent.ports import ModelGateway
from dokkan_agent.infrastructure.dokkan.client import DokkanWebClient
from dokkan_agent.infrastructure.memory.migration import migrate_database
from dokkan_agent.infrastructure.memory.sqlite_repository import SqliteConversationRepository
from dokkan_agent.infrastructure.provider.openai_compatible import (
    OpenAICompatibleGateway,
    ProviderOptions,
)
from dokkan_agent.infrastructure.provider.responses_gateway import OpenAIResponsesGateway
from dokkan_agent.infrastructure.provider.router import MultiProviderGateway
from dokkan_agent.infrastructure.qq.onebot_client import OneBotClient
from dokkan_agent.infrastructure.skill.filesystem_catalog import FilesystemSkillCatalog
from dokkan_agent.interfaces.qq.bridge import QqBridge

LOGGER = logging.getLogger(__name__)


def _build_dokkan_headers(config: DokkanWebSettings) -> dict[str, str]:
    headers: dict[str, str] = {}
    if config.auth_header_name and config.auth_token:
        secret = config.auth_token
        token_value = secret.get_secret_value()
        headers[config.auth_header_name] = token_value
    return headers


def create_lifespan(loaded: LoadedSettings, transport: httpx.AsyncBaseTransport | None) -> Lifespan[FastAPI]:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging()
        settings = loaded.settings
        # 先校验 Skill 再打开库，错误部署不应留下数据库迁移副作用。
        if loaded.skills_directory:
            catalog = await asyncio.to_thread(FilesystemSkillCatalog.discover, loaded.skills_directory)
        else:
            catalog = FilesystemSkillCatalog(())
        database_directory = loaded.database_path.parent
        await asyncio.to_thread(database_directory.mkdir, parents=True, exist_ok=True)
        await migrate_database(loaded.database_path)
        repository = SqliteConversationRepository(loaded.database_path)
        recovered = await repository.recover_interrupted()
        LOGGER.info("会话存储就绪 interrupted_requests=%d", recovered)
        providers = settings.resolved_providers()
        default_provider_id = settings.resolved_default_provider_id()
        provider_count = len(providers)
        limits = httpx.Limits(max_connections=32, max_keepalive_connections=16)
        stack = AsyncExitStack()
        async with stack:
            gateways: dict[str, ModelGateway] = {}
            provider_items = providers.items()
            for provider_id, provider in provider_items:
                timeout = httpx.Timeout(provider.read_timeout_seconds, connect=provider.connect_timeout_seconds)
                http_client = httpx.AsyncClient(timeout=timeout, limits=limits, transport=transport, trust_env=False, follow_redirects=False)
                client = await stack.enter_async_context(http_client)
                secret = provider.api_key
                api_key = secret.get_secret_value()
                options = ProviderOptions(provider.base_url, api_key, provider.include_stream_usage, provider.max_attempts)
                if provider.wire_api == "responses":
                    gateways[provider_id] = OpenAIResponsesGateway(client, options)
                else:
                    gateways[provider_id] = OpenAICompatibleGateway(client, options)
            gateway = MultiProviderGateway(gateways, default_provider_id)
            dokkan_client: DokkanWebClient | None = None
            dokkan_cfg = settings.dokkan_web
            if dokkan_cfg is not None:
                dokkan_timeout = httpx.Timeout(dokkan_cfg.read_timeout_seconds, connect=dokkan_cfg.connect_timeout_seconds)
                dokkan_http = httpx.AsyncClient(timeout=dokkan_timeout, limits=limits, trust_env=False, follow_redirects=False)
                managed_dokkan_http = await stack.enter_async_context(dokkan_http)
                dokkan_headers = _build_dokkan_headers(dokkan_cfg)
                dokkan_client = DokkanWebClient(managed_dokkan_http, dokkan_cfg.base_url, dokkan_headers)
            runner = create_agent_runner(gateway, catalog, dokkan_client)
            services = create_http_services(settings, repository, runner)
            app.state.services = services
            qq = settings.qq
            app.state.qq_bridge = None
            if qq is not None and qq.enabled:
                qq_http = httpx.AsyncClient(timeout=qq.request_timeout_seconds, limits=limits, trust_env=False, follow_redirects=False)
                managed_http = await stack.enter_async_context(qq_http)
                access = qq.onebot_access_token
                token = None
                if access is not None:
                    token = access.get_secret_value()
                onebot = OneBotClient(managed_http, qq.onebot_api_base_url, token)
                bridge = QqBridge(services.conversations, onebot, qq, repository)
                stack.push_async_callback(bridge.aclose)
                app.state.qq_bridge = bridge
            descriptors = catalog.descriptors()
            count = len(descriptors)
            server = settings.server
            LOGGER.info('Agent 启动就绪 host=%s port=%d skills=%d dokkan_web=%s db=%s providers=%d default_provider=%s', server.host, server.port, count, dokkan_client is not None, loaded.database_path, provider_count, default_provider_id)
            app.state.started = True
            try:
                yield
            finally:
                app.state.started = False
                app.state.qq_bridge = None
                del app.state.services

    return lifespan
