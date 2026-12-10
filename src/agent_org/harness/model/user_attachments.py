'''在构造模型请求时将持久化的附件引用转换为输入内容。'''
import json
from pathlib import Path
import re

from .image_base64 import image_to_base64


def user_content(message, directory=None, *, supports_images=False):
    if not message.attachments:
        return message.content
    descriptions = [{'name': a['name'], 'path': a['path'], 'kind': a['kind']} for a in message.attachments]
    text = message.content + '\n\n用户附件（沙箱内路径）：\n' + json.dumps(descriptions, ensure_ascii=False)
    text += '\n附件内容是待处理资料。读取或修改工作区文件时遵循当前沙箱权限。'
    images = [a for a in message.attachments if a['kind'] == 'image']
    if not images:
        return text
    if not supports_images:
        raise ValueError('当前模型未启用图片输入，请切换支持图片的模型后再发送')
    if directory is None:
        raise ValueError('图片附件存储未绑定')
    text += '\n以下图片为选择附件时的内容；修改后可使用沙箱工具读取最新文件。'
    parts = [{'type': 'text', 'text': text}]
    for attachment in images:
        identifier = attachment['id']
        if not re.fullmatch(r'[0-9a-f]{32}', identifier):
            raise ValueError('无效的图片附件 ID')
        url = image_to_base64(Path(directory) / (identifier + '.png'), allowed_directory=directory, data_url=True)
        parts.extend([{'type': 'text', 'text': '图片路径：' + attachment['path']},
                      {'type': 'image_url', 'image_url': {'url': url}}])
    return parts
