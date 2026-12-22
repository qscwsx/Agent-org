"""对照函数签名、工具调用和严格模式示例，确认省略、空值和假值的含义。"""
from typing import Annotated
from unittest import TestCase

from jsonschema import Draft7Validator

from agent_org.harness.capabilities.tools.adapter import ToolAdapter
from agent_org.harness.capabilities.tools.documentation import render_documentation
from agent_org.harness.capabilities.tools.strict_codec import (
    _compile, decode_arguments, encode_arguments,
)
from agent_org.harness.context.messages import ToolCall


def search(limit: int | None = 10, offset: Annotated[int, {'minimum': 0}] = 0) -> dict:
    """按指定条数查询，limit 为空表示不限制。"""
    return {'limit': limit, 'offset': offset}


class ToolDefaultsTest(TestCase):
    """用普通同步函数检查发布、示例和实际执行采用相同的值。"""

    def test_nullable_default(self) -> None:
        tools = ToolAdapter([search])
        snapshot = tools.snapshot()
        schema = snapshot.model_tools()[0]['function']['parameters']
        self.assertEqual(schema['properties']['limit']['default'], 10)
        self.assertEqual(schema['properties']['offset']['default'], 0)
        wire = _compile(schema, schema)
        self.assertIn('10', wire['properties']['limit']['description'])
        for args, expected in (({}, 10), ({'limit': None}, None), ({'limit': 0}, 0),
                               ({'limit': 5}, 5)):
            with self.subTest(args=args):
                encoded = encode_arguments(args, schema)
                Draft7Validator(wire).validate(encoded)
                self.assertEqual(encoded, {'limit': expected, 'offset': None})
                decoded = decode_arguments(encoded, schema)
                results = tools.execute_tool_calls([
                    ToolCall('普通', 'search', args), ToolCall('严格', 'search', decoded),
                ], snapshot=snapshot)
                for message in results:
                    self.assertEqual(message.content, search(**args))
        for value in (None, -1):
            failure = snapshot.validate(ToolCall('无效', 'search', {'offset': value}))
            self.assertEqual(failure['error']['code'], 'INVALID_TOOL_ARGUMENTS')

    def test_examples(self) -> None:
        schema = ToolAdapter([search]).snapshot().model_tools()[0]['function']['parameters']
        text = '```tool-example\n{"tool":"search","intent":"查询","arguments":{}}\n```'
        example = render_documentation(text, {'search': schema}, strict=True)
        self.assertIn('"limit":10', example)
        self.assertIn('"offset":null', example)

    def test_unserializable_and_false_defaults(self) -> None:
        marker = object()

        def probe(flag: bool | None = False, value: object = marker) -> bool:
            """只验证可传输默认值的发布。"""
            return value is marker and flag is False

        schema = ToolAdapter([probe]).snapshot().model_tools()[0]['function']['parameters']
        self.assertNotIn('default', schema['properties']['value'])
        self.assertIs(encode_arguments({}, schema)['flag'], False)
        self.assertIsNone(encode_arguments({'flag': None}, schema)['flag'])
