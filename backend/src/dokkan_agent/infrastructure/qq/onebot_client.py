"""OneBot v11 HTTP 消息发送；始终使用数组段，避免把回复解释为 CQ 码。"""

import base64
from typing import Any

import httpx

type Segment = dict[str, Any]


def text_segment(text: str) -> Segment:
    return {'type': 'text', 'data': {'text': text}}


def at_segment(user_id: int) -> Segment:
    return {'type': 'at', 'data': {'qq': f'{user_id}'}}


def reply_segment(message_id: int) -> Segment:
    return {'type': 'reply', 'data': {'id': f'{message_id}'}}


def image_base64_segment(png_bytes: bytes) -> Segment:
    raw = base64.b64encode(png_bytes)
    encoded = raw.decode('ascii')
    return {'type': 'image', 'data': {'file': f'base64://{encoded}'}}


class OneBotClient:
    def __init__(self, http_client: httpx.AsyncClient, base_url: str, access_token: str | None = None) -> None:
        self._http = http_client
        self._base = base_url.rstrip('/')
        self._headers = {'Authorization': f'Bearer {access_token}'} if access_token else {}

    async def send_group_message(self, group_id: int, segments: list[Segment]) -> None:
        payload = {'group_id': group_id, 'message': segments}
        await self._send('send_group_msg', payload)

    async def send_private_message(self, user_id: int, segments: list[Segment]) -> None:
        payload = {'user_id': user_id, 'message': segments}
        await self._send('send_private_msg', payload)

    async def _send(self, action: str, payload: dict[str, Any]) -> None:
        client = self._http
        response = await client.post(f'{self._base}/{action}', json=payload, headers=self._headers)
        response.raise_for_status()
        if response.content:
            result = response.json()
            status = result.get('status')
            code = result.get('retcode', 0)
            if status == 'failed' or code != 0:
                raise RuntimeError('OneBot 发送失败')
