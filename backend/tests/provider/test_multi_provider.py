"""验证供应商配置、运行配置与流式路由。"""

from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from dokkan_agent.bootstrap.services import create_http_services
from dokkan_agent.bootstrap.settings import Settings
from dokkan_agent.domain.agent.errors import ModelUnavailableError
from dokkan_agent.domain.agent.models import ContentDelta, ModelEvent, ModelRequest
from dokkan_agent.domain.agent.ports import ModelGateway
from dokkan_agent.infrastructure.provider.router import MultiProviderGateway


@pytest.fixture
def multi(configuration: dict[str, Any]) -> dict[str, Any]:
    provider = configuration.pop('provider')
    configuration['providers'] = {'first': provider, 'second': provider}
    return configuration


def test_single_provider(configuration: dict[str, Any]) -> None:
    settings = Settings.model_validate(configuration)
    providers = settings.resolved_providers()
    default = settings.resolved_default_provider_id()
    assert providers == {'default': settings.provider}
    assert default == 'default'
    configuration['defaultProviderId'] = 'default'
    configuration['agents']['profiles'][0]['providerId'] = 'default'
    Settings.model_validate(configuration)
    configuration['defaultProviderId'] = 'other'
    error = pytest.raises(ValidationError, match='defaultProviderId')
    with error:
        Settings.model_validate(configuration)


def test_exclusive_configuration(configuration: dict[str, Any]) -> None:
    configuration['providers'] = {'first': configuration['provider']}
    error = pytest.raises(ValidationError, match='必须且只能')
    with error:
        Settings.model_validate(configuration)
    del configuration['provider']
    configuration['providers'] = {}
    error = pytest.raises(ValidationError, match='providers 不能为空')
    with error:
        Settings.model_validate(configuration)
    del configuration['providers']
    error = pytest.raises(ValidationError, match='必须且只能')
    with error:
        Settings.model_validate(configuration)


def test_invalid_references(multi: dict[str, Any]) -> None:
    multi['defaultProviderId'] = 'missing'
    error = pytest.raises(ValidationError, match='defaultProviderId')
    with error:
        Settings.model_validate(multi)
    del multi['defaultProviderId']
    profile = multi['agents']['profiles'][0]
    for invalid in ('missing', None):
        profile['providerId'] = invalid
        error = pytest.raises(ValidationError, match='providerId')
        with error:
            Settings.model_validate(multi)


def test_run_profiles(multi: dict[str, Any]) -> None:
    settings = Settings.model_validate(multi)
    default = settings.resolved_default_provider_id()
    assert default == 'first'
    multi['defaultProviderId'] = 'second'
    agents = multi['agents']
    profile = agents['profiles'][0]
    override = dict(profile, id='override', providerId='first')
    agents['profiles'] = [profile, override]
    agents['defaultProfileId'] = profile['id']
    settings = Settings.model_validate(multi)
    repository = Mock()
    runner = Mock()
    services = create_http_services(settings, repository, runner)
    profiles = services.conversations.profiles.profiles
    ids = [item.provider_id for item in profiles]
    assert ids == ['second', 'first']


class StubGateway:
    def __init__(self, name: str) -> None:
        self.name = name

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent, None]:
        event = ContentDelta(self.name)
        yield event


async def test_route_by_provider() -> None:
    first = StubGateway('first')
    second = StubGateway('second')
    gateways: dict[str, ModelGateway] = {'first': first, 'second': second}
    router = MultiProviderGateway(gateways, 'second')
    gateways.clear()
    cases = [('first', 'first'), ('second', 'second'), (None, 'second')]
    for provider_id, expected in cases:
        request = ModelRequest('shared', (), provider_id=provider_id)
        stream = router.stream(request)
        events = [event async for event in stream]
        delta = ContentDelta(expected)
        assert events == [delta]
    unknown = ModelRequest('shared', (), provider_id='unknown')
    error = pytest.raises(ModelUnavailableError, match='未配置模型供应商：unknown')
    with error:
        router.stream(unknown)
