"""对照函数签名、工具调用和严格模式示例，确认省略、空值和假值的含义。"""
from typing import Annotated, Literal
from unittest import TestCase

from jsonschema import Draft7Validator

from agent_org.host import Host
from agent_org.harness.capabilities.tools import tool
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

    def test_invalid_defaults_rejected_before_publication(self) -> None:
        """公共、私有和独立目录都在登记时拒绝错误声明，整组失败不能留下半组工具。"""
        def invalid(limit: Annotated[int | None, {'minimum': 0}] = -1) -> int | None:
            return limit

        reason = r'INVALID_TOOL_DEFAULT: invalid\.limit.*minimum'
        with self.assertRaisesRegex(ValueError, reason):
            ToolAdapter([invalid])
        with self.assertRaisesRegex(ValueError, reason):
            Host(sandbox_directory=None, functions=[invalid])
        with Host(sandbox_directory=None) as host:
            state = host.open_worker('例子')
            before = host.tools.snapshot(state=state)
            with self.assertRaisesRegex(ValueError, reason):
                state.register_tools([search, invalid])
            self.assertEqual(host.tools.snapshot(state=state).schemas(), before.schemas())
            state.register_tools([search])
            result, = host.tools.execute_tool_calls([ToolCall('有效', 'search', {})], state=state)
            self.assertEqual(result.content, {'limit': 10, 'offset': 0})

    def test_default_types_and_constraints(self) -> None:
        @tool(backend='sandbox')
        def wrong_type(count: int = 1.0) -> int:
            return count

        def wrong_option(mode: Literal['all', 'any'] = 'unknown') -> str:
            return mode

        def invalid_text(text: Annotated[str, {'minLength': 1}] = '') -> str:
            return text

        for entry, rule in ((wrong_type, 'type'), (wrong_option, 'enum'),
                            (invalid_text, 'minLength')):
            with self.subTest(entry=entry.__name__):
                with self.assertRaisesRegex(ValueError, 'INVALID_TOOL_DEFAULT: .*' + rule):
                    ToolAdapter([entry])

    def test_valid_falsy_defaults(self) -> None:
        def valid(limit: Annotated[int | None, {'minimum': 0}] = 0,
                  prefix: str = '', exact: bool = False, suffix: str | None = None) -> dict:
            return {'limit': limit, 'prefix': prefix, 'exact': exact, 'suffix': suffix}

        adapter = ToolAdapter([valid])
        schema = adapter.snapshot().model_tools()[0]['function']['parameters']
        encoded = encode_arguments({}, schema)
        Draft7Validator(_compile(schema, schema)).validate(encoded)
        self.assertEqual(valid(**decode_arguments(encoded, schema)), valid())
        self.assertEqual(adapter.execute_tool_calls([ToolCall('a', 'valid', {})])[0].content,
                         valid())

    def test_unserializable_and_false_defaults(self) -> None:
        marker = object()

        def probe(flag: bool | None = False, value: object = marker) -> bool:
            """只验证可传输默认值的发布。"""
            return value is marker and flag is False

        schema = ToolAdapter([probe]).snapshot().model_tools()[0]['function']['parameters']
        self.assertNotIn('default', schema['properties']['value'])
        self.assertIs(encode_arguments({}, schema)['flag'], False)
        self.assertIsNone(encode_arguments({'flag': None}, schema)['flag'])
