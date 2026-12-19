"""按请求选择供应商，未指定时使用默认配置。"""

from collections.abc import AsyncGenerator

from dokkan_agent.domain.agent.errors import ModelUnavailableError
from dokkan_agent.domain.agent.models import ModelEvent, ModelRequest
from dokkan_agent.domain.agent.ports import ModelGateway


class MultiProviderGateway(ModelGateway):
    def __init__(self, gateways: dict[str, ModelGateway], default_provider_id: str) -> None:
        self._gateways = gateways.copy()
        self._default_provider_id = default_provider_id

    def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent, None]:
        provider_id = request.provider_id or self._default_provider_id
        gateways = self._gateways
        gateway = gateways.get(provider_id)
        if gateway is None:
            raise ModelUnavailableError(f"未配置模型供应商：{provider_id}")
        stream = gateway.stream(request)
        return stream
