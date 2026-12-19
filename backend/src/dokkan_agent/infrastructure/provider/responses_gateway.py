import asyncio
import logging
import time
from collections.abc import AsyncGenerator

import httpx

from dokkan_agent.domain.agent.errors import ModelUnavailableError
from dokkan_agent.domain.agent.models import ModelEvent, ModelRequest
from dokkan_agent.infrastructure.provider.openai_compatible import ProviderOptions
from dokkan_agent.infrastructure.provider.responses_codec import (
    ResponsesDecoder,
    encode_responses_request,
)
from dokkan_agent.infrastructure.provider.sse_reader import read_sse_data

LOGGER = logging.getLogger(__name__)


def responses_endpoint(base_url: str) -> str:
    base = base_url.rstrip('/')
    complete = base.endswith(('/responses', '/response'))
    if complete:
        return base
    return f'{base}/responses'


class OpenAIResponsesGateway:
    def __init__(self, client: httpx.AsyncClient, options: ProviderOptions) -> None:
        self._client = client
        self._options = options

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelEvent, None]:
        options = self._options
        client = self._client
        endpoint = responses_endpoint(options.base_url)
        payload = encode_responses_request(request)
        headers = {
            'Authorization': f'Bearer {options.api_key}',
            'Accept': 'text/event-stream',
            'Content-Type': 'application/json',
        }
        emitted = False
        attempts = range(1, options.max_attempts + 1)
        for attempt in attempts:
            start = time.monotonic()
            try:
                manager = client.stream('POST', endpoint, json=payload, headers=headers)
                async with manager as response:
                    status = response.status_code
                    if status != 200:
                        LOGGER.warning('模型请求失败 model=%s status=%d endpoint=%s', request.model, status, endpoint)
                        transient = status == 429 or 500 <= status < 600
                        if emitted or not transient or attempt == options.max_attempts:
                            raise ModelUnavailableError('模型上游请求失败。')
                    else:
                        response_headers = response.headers
                        content_type = response_headers.get('content-type', '')
                        media_type, _, _ = content_type.partition(';')
                        stripped = media_type.strip()
                        normalized = stripped.lower()
                        if normalized != 'text/event-stream':
                            LOGGER.warning('模型响应非 SSE model=%s content_type=%s endpoint=%s', request.model, normalized, endpoint)
                            raise ModelUnavailableError('模型没有返回 SSE。')
                        decoder = ResponsesDecoder()
                        stream = read_sse_data(response)
                        async for data in stream:
                            events = decoder.accept(data)
                            for event in events:
                                emitted = True
                                yield event
                            if decoder.done:
                                break
                        decoder.complete_at_eof()
                        end = time.monotonic()
                        duration = int((end - start) * 1000)
                        LOGGER.info('模型流完成 model=%s attempt=%d duration_ms=%d', request.model, attempt, duration)
                        return
            except ModelUnavailableError as error:
                detail = str(error)
                LOGGER.warning('模型流失败 model=%s attempt=%d detail=%s', request.model, attempt, detail)
                raise
            except httpx.TransportError:
                if emitted or attempt == options.max_attempts:
                    raise ModelUnavailableError('模型连接失败或超时。') from None
            await asyncio.sleep(0.2 * attempt)
