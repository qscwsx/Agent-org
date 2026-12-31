"""按审计范围读取工作区和 Git 快照，禁止从被检查目录加载 Python 模块。"""

from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
import os
from pathlib import Path, PurePosixPath
import subprocess
import tomllib


SKILL = Path(__file__).resolve().parents[1]
CONFIG = ".agents/skills/code-audit/audit.toml"
ROOTS = ("src", "tests", ".agents/skills/code-audit/scripts", ".agents/skills/code-audit/tests")
IGNORED = {".git", ".venv", "venv", "__pycache__", "build", "dist", "node_modules", "site-packages"}


@dataclass(frozen=True)
class Settings:
    """保存已验证的审计策略。用 Settings.parse(text) 读取 TOML，空表表示无额外入口。"""

    entries: list[str]
    test_entries: list[str]
    public: list[str]
    decorators: list[str]
    exclude: list[str]
    dynamic: list[tuple[str, str]]
    exemptions: dict[str, str]

    def without_tests(self) -> "Settings":
        """只在本次分析中追加文件名过滤，例 cfg.without_tests() 不修改原配置。"""
        return replace(self, exclude=[*self.exclude, "test*.py"])

    @classmethod
    def parse(cls, text: str) -> "Settings":
        """解析必填的配置文本 text，未知字段和无理由的豁免会引发 ValueError。

        例如 Settings.parse('entries=["main.start"]').entries 得到单个函数入口。
        """
        data = tomllib.loads(text)
        keys = ("entries", "test_entries", "public", "decorators", "exclude")
        for key in keys:
            items = data.setdefault(key, [])
            if not isinstance(items, list) or not all(
                isinstance(i, str) and i.strip() for i in items
            ):
                raise ValueError(f"{key} 应为非空字符串组成的数组")
        dynamic = data.pop("dynamic", [])
        if not isinstance(dynamic, list) or not all(
            isinstance(edge, list) and len(edge) == 2
            and all(isinstance(i, str) and i.strip() for i in edge) for edge in dynamic
        ):
            raise ValueError("dynamic 每项应为调用方与目标的限定名对")
        exemptions = data.pop("exemptions", {})
        if not isinstance(exemptions, dict) or not all(
            k.strip() and isinstance(v, str) and v.strip() for k, v in exemptions.items()
        ):
            raise ValueError("exemptions 应按限定名填写非空理由")
        if unknown := data.keys() - set(keys):
            raise ValueError(f"未知配置项 {sorted(unknown)}")
        return cls(**data, dynamic=[(a, b) for a, b in dynamic], exemptions=exemptions)


@dataclass(frozen=True)
class Source:
    """保存一份源码的仓库相对路径、模块身份、测试归属和原文。"""

    path: str
    module: str
    test: bool
    text: str


def source(path: str, text: str) -> Source:
    base = next(folder for folder in ROOTS if path.startswith(folder + "/"))
    parts = PurePosixPath(path).relative_to(base).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    test = base.endswith("tests")
    if test:
        parts = ("tests", *parts)
    return Source(path, ".".join(parts), test, text)


def excluded(path: str, cfg: Settings) -> bool:
    parts = PurePosixPath(path).parts
    if IGNORED.intersection(parts):
        return True
    for rule in cfg.exclude:
        # fnmatch 的星号能跨越斜线，test*.py 只应与单个文件名匹配。
        if "/" in rule:
            if fnmatchcase(path, rule) or path.startswith(rule.rstrip("/") + "/"):
                return True
        elif any(fnmatchcase(part, rule) for part in parts):
            return True
    return False


def _allowed(root: Path, item: Path, cfg: Settings) -> bool:
    for path in (item, *item.parents):
        if path == root:
            break
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            return False
        if excluded(path.relative_to(root).as_posix(), cfg):
            return False
    return True


def targets(root: Path, scopes: list[str], cfg: Settings) -> list[Path]:
    """直接解析指定的文件或包，不用遍历仓库来筛选局部路径。"""
    if not scopes:
        return [root / base for base in ROOTS if (root / base).is_dir()]
    result: list[Path] = []
    for scope in scopes:
        path = Path(scope)
        if not scope or ".." in path.parts:
            raise ValueError(f"非法范围 {scope}")
        item = root / path
        if not any(item.is_relative_to(root / base) for base in ROOTS):
            if not all(part.isidentifier() for part in scope.split(".")):
                raise ValueError(f"不在源码目录内 {scope}")
            item = root.joinpath("src", *scope.split("."))
            if not item.is_dir():
                item = item.with_suffix(".py")
        if not _allowed(root, item, cfg) or not item.exists():
            raise ValueError(f"目标不存在或已排除 {scope}")
        result.append(item)
    return result


def _raise(error: OSError) -> None:
    raise error


def working(root: Path, cfg: Settings, scopes: list[str]) -> dict[str, str]:
    """读取 root 下的 Python 文件和清单，按 cfg 排除，scopes 为空时遍历各源码根。

    例如 working(root, cfg, ["agent_org.host"]) 只返回该包的文本。无匹配项时报错。
    """
    files: dict[str, str] = {}
    for start in targets(root, scopes, cfg):
        if not _allowed(root, start, cfg):
            continue
        if start.is_file():
            paths = [start]
        else:
            paths = []
            for directory, folders, names in os.walk(start, onerror=_raise):
                here = Path(directory)
                if "pyvenv.cfg" in names:
                    folders.clear()
                    continue
                folders[:] = [f for f in folders if _allowed(root, here / f, cfg)]
                paths.extend(here / name for name in names)
        matched = False
        for path in paths:
            if path.suffix != ".py" and path.name != "manifest.json":
                continue
            if _allowed(root, path, cfg):
                matched = True
                files[path.relative_to(root).as_posix()] = path.read_text(encoding="utf-8-sig")
        if scopes and not matched:
            raise ValueError(f"范围内没有可分析文件 {start}")
    return files


def _git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    proc = subprocess.run(
        ["git", *args], cwd=root, input=data, capture_output=True, check=False
    )
    if proc.returncode:
        raise ValueError(proc.stderr.decode(errors="replace").strip() or "Git 读取失败")
    return proc.stdout


def baseline(
    root: Path, ref: str, cfg: Settings, custom: bool, exclude_tests: bool = False
) -> tuple[dict[str, str], Settings, str]:
    """批量读取 root 仓库的 ref 版本，返回文件、配置和提交号，不检出或执行历史代码。

    custom 为真时两个快照共用指定的 cfg。否则优先读取对应提交的项目配置。
    exclude_tests 默认关闭，开启时也从历史输入中去掉以 test 开头的文件。
    例如 baseline(root, "HEAD", cfg, False) 读取本轮提交前的基线。无效引用报错。
    """
    commit = _git(root, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    rev = commit.decode().strip()
    listing = _git(root, "ls-tree", "-rz", rev, "--", *ROOTS, CONFIG)
    blobs: dict[str, bytes] = {}
    for row in listing.split(b"\0"):
        if not row:
            continue
        info, name = row.split(b"\t", 1)
        mode, _, oid = info.split()
        if mode.startswith(b"100"):
            blobs[name.decode()] = oid
    if not custom and CONFIG in blobs:
        cfg = Settings.parse(_git(root, "cat-file", "blob", blobs[CONFIG].decode()).decode())
        if exclude_tests:
            cfg = cfg.without_tests()
    venvs = [n.removesuffix("pyvenv.cfg") for n in blobs if n.endswith("/pyvenv.cfg")]
    paths = [
        n for n in blobs if n.endswith((".py", "/manifest.json"))
        and not excluded(n, cfg) and not n.startswith(tuple(venvs))
    ]
    batch = b"".join(blobs[n] + b"\n" for n in paths)
    content = _git(root, "cat-file", "--batch", data=batch)
    files: dict[str, str] = {}
    offset = 0
    for name in paths:
        end = content.index(b"\n", offset)
        size = int(content[offset:end].split()[-1])
        files[name] = content[end + 1:end + 1 + size].decode("utf-8-sig").replace("\r\n", "\n")
        offset = end + size + 2
    return files, cfg, rev
