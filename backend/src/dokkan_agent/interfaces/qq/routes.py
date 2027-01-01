"""只在请求内验签和投递，计算不阻塞 OneBot 回调。"""

import json

from fastapi import APIRouter, HTTPException, Request, Response

from dokkan_agent.interfaces.qq.bridge import QqBridge

qq_router = APIRouter()


@qq_router.post('/api/qq/onebot/event', status_code=204)
async def onebot_event(request: Request) -> Response:
    bridge: QqBridge | None = request.app.state.qq_bridge
    if bridge is None:
        raise HTTPException(503, 'QQ 接入未启用')
    body = await request.body()
    headers = request.headers
    signature = headers.get('X-Signature')
    verified = bridge.verify_signature(body, signature)
    if not verified:
        raise HTTPException(401, '签名校验失败')
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as error:
        raise HTTPException(400, '无效事件') from error
    valid = isinstance(payload, dict)
    if not valid:
        raise HTTPException(400, '无效事件')
    bridge.submit_event(payload)
    response = Response(status_code=204)
    return response
