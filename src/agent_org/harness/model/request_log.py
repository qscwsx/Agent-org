'''记录请求建立状态，分离原生请求快照与协议无关送达回执。'''
from uuid import uuid4

import openai

from agent_org.harness.log import record


def without_blobs(value):
    if isinstance(value, dict):
        if value.get('type') == 'base64' and isinstance(value.get('data'), str):
            return {**value, 'data': '[BINARY OMITTED]'}
        return {key: ('[BINARY OMITTED]' if key in {'file_data', 'b64_json'} else without_blobs(item))
                for key, item in value.items()}
    if isinstance(value, list):
        return [without_blobs(item) for item in value]
    if isinstance(value, str) and value.startswith('data:'):
        return value.split(',', 1)[0] + ',[BINARY OMITTED]'
    return value


def observe_request(model, request):
    """Return an observer for response establishment, preserving existing callbacks."""
    identifier = uuid4().hex
    model.last_request_id = identifier
    body = {key: value for key, value in request.items() if key != 'extra_body'}
    body.update(request.get('extra_body') or {})
    base_url = getattr(model.client, 'base_url', None)
    fields = {'model_request_id': identifier,
              'purpose': getattr(model, 'diagnostic_purpose', 'conversation'),
              'turn_id': getattr(model, 'diagnostic_turn_id', None),
              'stream_attempt': getattr(model, 'diagnostic_stream_attempt', None),
              'tool_count': len(body.get('tools') or [])}
    record('model.request.prepared', component='model', reason='已构造交给 SDK 的规范化请求；尚未确认服务端响应',
           **fields, sdk_version=openai.__version__, base_url=str(base_url) if base_url is not None else None,
           model=body.get('model'), message_count=len(body.get('messages') or []),
           max_tokens=body.get('max_tokens'), stream=body.get('stream'))
    downstream = getattr(model, 'on_request_sent', None)
    on_accepted = getattr(model, 'on_request_accepted', None)

    def accepted(sent_request):
        record('model.request.accepted', component='model', reason='SDK 已返回响应对象；流式正文可能尚未接收完成', **fields)
        if on_accepted is not None:
            on_accepted(sent_request)
        if downstream is not None:
            project = getattr(model, 'delivery_receipt', None)
            downstream(project(sent_request) if project is not None else sent_request)
    return accepted


def create_response(model, request):
    try:
        return model.client.chat.completions.create(**request)
    except Exception as exc:
        record_request_failure(model, exc)
        raise


def record_request_failure(model, exc):
    record('model.request.failed', component='model', level='ERROR',
           reason='SDK 请求或响应流抛出异常；是否已建立响应见同请求 ID 的 accepted 事件', exception=exc,
           model_request_id=getattr(model, 'last_request_id', None),
           turn_id=getattr(model, 'diagnostic_turn_id', None),
           status_code=getattr(exc, 'status_code', None),
           provider_request_id=getattr(exc, 'request_id', None))
