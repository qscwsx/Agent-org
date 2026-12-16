'''项目启动入口。通过 python -m agent_org 先启动宿主，再按需打开 Worker。'''

from argparse import ArgumentParser
from collections.abc import Sequence
from pathlib import Path

from .host import Host
from .host.application import DEFAULT_SANDBOX_DIRECTORY


def main(argv: Sequence[str] | None = None) -> int:
    '''创建宿主并等待退出，所有退出路径均通过宿主释放组件。

    例如 main(["--sandbox-directory", private_dir, "--check"]) 验证启动后返回 0。
    重复传入 --worker 可预先打开多个运行时，不触发模型调用。
    '''
    parser = ArgumentParser(description="启动 Agent-org 宿主")
    parser.add_argument(
        "--sandbox-directory",
        type=Path,
        default=DEFAULT_SANDBOX_DIRECTORY,
        help="宿主私有沙箱状态目录，需与工作区分开",
    )
    parser.add_argument("--worker", action="append", default=[], help="预先打开的 Worker ID")
    parser.add_argument("--check", action="store_true", help="启动完成后立即关闭")
    args = parser.parse_args(argv)
    with Host(sandbox_directory=args.sandbox_directory) as host:
        for worker_id in args.worker:
            host.open_worker(worker_id)
        print(f"Host 已启动，能力目录、沙箱和 Router 已就绪，已打开 {len(args.worker)} 个 Worker。")
        if not args.check:
            try:
                input("按回车退出宿主。")
            except (EOFError, KeyboardInterrupt):
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
