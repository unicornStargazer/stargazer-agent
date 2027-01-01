"""dokkan-web 只读 HTTP 适配层：统一解包 DokkanResponse 与脱敏错误映射。"""

import logging
import time
from typing import Any

import httpx

LOGGER = logging.getLogger(__name__)
MS_PER_SECOND = 1000


def _elapsed_ms(start: float) -> int:
    end = time.monotonic()
    elapsed = end - start
    duration = int(elapsed * MS_PER_SECOND)
    return duration


class DokkanWebError(RuntimeError):
    """上游 dokkan-web 调用失败；仅保留安全状态码和简短说明。"""

    def __init__(self, code: str, message: str) -> None:
        RuntimeError.__init__(self, message)
        self.code = code
        self.message = message


class DokkanWebClient:
    """只读 POST 客户端；连接池由应用生命周期统一创建与关闭。"""

    def __init__(self, http_client: httpx.AsyncClient, base_url: str, headers: dict[str, str] | None = None) -> None:
        self._client = http_client
        self._base_url = base_url.rstrip("/")
        copied_headers: dict[str, str] = {}
        if headers:
            copied_headers = dict(headers)
        self._headers = copied_headers

    async def post(self, path: str, payload: dict[str, Any]) -> Any:
        """向 dokkan-web 发送只读 POST 请求并返回解包后的 model 字段。"""
        url = f"{self._base_url}{path}"
        headers = {"Content-Type": "application/json"}
        headers.update(self._headers)
        client = self._client
        start = time.monotonic()
        status_code = None
        route, _, _ = path.partition('?')
        try:
            try:
                response = await client.post(url, json=payload, headers=headers)
            except httpx.TimeoutException:
                raise DokkanWebError("DOKKAN_TIMEOUT", "dokkan-web 响应超时，请稍后重试。") from None
            except httpx.HTTPError:
                raise DokkanWebError("DOKKAN_UNAVAILABLE", "无法连接到 dokkan-web 服务，请确认服务已启动。") from None
            status_code = response.status_code
            model = _unpack(response)
        except DokkanWebError as error:
            duration = _elapsed_ms(start)
            LOGGER.warning('dokkan-web POST %s failed code=%s status=%s duration_ms=%d', route, error.code, status_code, duration)
            raise
        duration = _elapsed_ms(start)
        LOGGER.info('dokkan-web POST %s status=%d duration_ms=%d', route, status_code, duration)
        return model


def _unpack(response: httpx.Response) -> Any:
    status_code = response.status_code
    if status_code >= 400:
        # 网关可能返回非 JSON 内容，此时保留 HTTP 状态提示。
        try:
            details = response.json()
        except ValueError:
            details = None
        code = 'DOKKAN_HTTP_ERROR'
        message = f'dokkan-web 返回异常状态 HTTP {status_code}。'
        valid_details = isinstance(details, dict)
        if valid_details:
            raw_code = details.get('errorCode')
            raw_message = details.get('errorMessage')
            valid_raw_code = isinstance(raw_code, str)
            if valid_raw_code:
                error_code = raw_code.strip()
                code = error_code or code
            valid_raw_message = isinstance(raw_message, str)
            if valid_raw_message:
                error_message = raw_message.strip()
                if error_message:
                    message = f'dokkan-web 服务异常（HTTP {status_code}）：{error_message}'
        raise DokkanWebError(code, message)
    try:
        body = response.json()
    except ValueError:
        raise DokkanWebError("DOKKAN_INVALID_JSON", "dokkan-web 返回了无法解析的响应内容。") from None
    is_mapping = isinstance(body, dict)
    if not is_mapping:
        raise DokkanWebError("DOKKAN_INVALID_PAYLOAD", "dokkan-web 响应格式异常。")
    error_code = body.get("errorCode")
    if error_code is not None:
        code_text = str(error_code)
        if code_text != "200":
            raw_message = body.get("errorMessage")
            message = f"dokkan-web 返回错误码 {code_text}"
            if raw_message:
                message = str(raw_message)
            raise DokkanWebError("DOKKAN_BUSINESS_ERROR", message)
    model = body.get("model")
    return model
