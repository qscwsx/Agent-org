'''从宿主指定的可信工具目录启动 stdio 服务。示例：python -m agent_org.mcp。'''

import argparse
import asyncio
from contextlib import redirect_stdout
from pathlib import Path
import sys

from agent_org.harness.mcp.server import AdapterMCPServer
from agent_org.harness.tools.adapter import DEFAULT_SKILLS_DIRECTORY, ToolAdapter


def main() -> None:
    '''解析工具目录，保留标准输出给 MCP 协议。示例：python -m agent_org.mcp --help。'''
    parser = argparse.ArgumentParser(description="通过 MCP stdio 提供 Agent-org 会话工具")
    parser.add_argument(
        "--tools-dir",
        type=Path,
        default=DEFAULT_SKILLS_DIRECTORY,
        help="宿主信任的插件目录，默认使用项目根目录下的 tools",
    )
    args = parser.parse_args()
    output = sys.stdout
    output.reconfigure(encoding="utf-8")
    with redirect_stdout(sys.stderr):
        adapter = ToolAdapter(args.tools_dir)
        asyncio.run(AdapterMCPServer(adapter).run_stdio(output))


if __name__ == "__main__":
    main()
