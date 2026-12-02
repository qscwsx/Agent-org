'''将实际已发送的协议消息投影为统一送达回执，业务模块无需识别厂商字段。'''

from .common import JsonObject


def delivery_receipt(body: JsonObject, protocol: str) -> JsonObject:
    """仅投影真实请求中的系统通知与工具结果；示例：delivery_receipt(body, 'anthropic-messages')。"""
    if protocol == 'openai-completions':
        return body
    messages: list[JsonObject] = []
    if protocol == 'anthropic-messages':
        system = body.get('system', [])
        if isinstance(system, str):
            messages.append({'role': 'system', 'content': system})
        else:
            messages.extend(
                {'role': 'system', 'content': part['text']}
                for part in system
                if part.get('type') == 'text'
            )
        for message in body.get('messages', []):
            for part in message.get('content', []):
                if part.get('type') == 'tool_result':
                    messages.append(
                        {
                            'role': 'tool',
                            'content': part.get('content', ''),
                            'tool_call_id': part['tool_use_id'],
                        }
                    )
                elif message['role'] == 'system' and part.get('type') == 'text':
                    messages.append({'role': 'system', 'content': part['text']})
    else:
        for item in body.get('input', []):
            if item.get('type') == 'function_call_output':
                messages.append(
                    {
                        'role': 'tool',
                        'content': item.get('output', ''),
                        'tool_call_id': item['call_id'],
                    }
                )
            elif item.get('role') == 'system':
                for part in item.get('content', []):
                    if part.get('type') == 'input_text':
                        messages.append({'role': 'system', 'content': part['text']})
    return {'model': body.get('model'), 'messages': messages}
