"""供 Worker 发现并调用第三方 MCP 工具。示例见 documents/subsystems/mcp-client.md。"""

TOOL_PREFIX: str = 'mcp__'


def unknown_result(code: str, reason: str, *, rpc_code: int | None = None) -> dict[str, object]:
    '''生成原调用的待核实反馈。例如 unknown_result('MCP_CALL_UNCONFIRMED', '连接断开')。'''
    error: dict[str, object] = {'code': code, 'message': reason}
    if rpc_code is not None:
        error['rpc_code'] = rpc_code
    return {
        'success': False,
        'outcome': 'unknown',
        'error': error,
        'message': (
            '远端执行结果未知。可用已授权的只读查询工具按回执号或业务编号核实原操作。'
            '无法核实时请告知用户结果待确认，避免重复发送或写入。'
        ),
    }
