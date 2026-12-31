---
name: code-audit
description: 每轮修改 Agent-org 的 Python 代码后、提交前，或用户要求排查死代码、孤岛、测试专用接口、依赖循环、越层访问或生成调用关系图时使用。支持只读指定模块、跨包核对和 Git 增量比较。
---

# 代码审计

从仓库根目录执行[入口](scripts/audit.py)。需要 Python 3.12、Git 和[开发依赖](requirements.txt)。首次使用可在忽略目录创建独立环境，已有环境可直接复用。不要把检查工具装进产品依赖。

```powershell
uv venv --python 3.12 var/code-audit-venv
uv pip install --python var/code-audit-venv/Scripts/python.exe -r .agents/skills/code-audit/requirements.txt
```

## 选择范围

每轮修改代码后运行增量检查。多次提交期间用本轮修改前的提交号作 `--base`。检查结束后若再修改代码，应重新检查。输出为 UTF-8，Windows 通过管道解析时应使用 UTF-8。以下命令在同一个 PowerShell 会话中使用。

```powershell
$python = 'var/code-audit-venv/Scripts/python.exe'
$audit = '.agents/skills/code-audit/scripts/audit.py'
& $python -B $audit --changed
```

- 指定文件、目录或包时用 `--scope agent_org.harness.capabilities.tools`，可重复。只读取指定的源码范围。不会查其他包和测试，也不执行全包边界检查。不能据此判定外部没有调用方。
- 用户允许核对其他模块时加 `--cross-check`，会读全仓分析范围，只列出目标的发现。增量检查同样读取两份完整快照，通过比较筛选新增项。如明确要求不查全局，直接用 `--scope`。
- 需要存量清单时用 `--all`。加 `--graph var/code-audit/calls.html` 生成离线调用图，可搜索限定名、追踪上下游、显示测试调用和筛选同组符号。图展示当前快照，增量模式也会包含既有符号。指定范围时仅画内部边。
- 用户要求排除测试文件时加 `--exclude-tests`。按文件名跳过所有 `test*.py`，对工作区、基线、报告和图同时生效。保留 `tests/helper.py` 这类其他文件，不删除磁盘内容。仅隐藏图中的测试调用不会改变审计结果。

```powershell
& $python -B $audit --scope agent_org.router
& $python -B $audit --all --exclude-tests --graph var/code-audit/calls-no-tests.html
& $python -B $audit --all --json --graph var/code-audit/calls.html
& $python -B $audit --changed --base HEAD~1 --json --fail-on-findings
& $python -B -m unittest discover -s .agents/skills/code-audit/tests -v
```

## 复核

1. 先看实际范围、跳过项和未解析关系。工具缺失、语法错误、基线无效等失败必须说明。没有新发现不能推断存量为零。
2. 按孤岛核对入口、直接调用方和被调用方。检查再导出、动态注册、回调、抽象接口、历史兼容约定和测试引用。结论附位置和证据。不要仅凭候选或置信度自动修复、删除或扩大改动范围。
3. 修改[项目配置](audit.toml)时说明依据。入口参与遍历，显式动态边只从可达调用方传播。豁免需要理由且仅隐藏对应候选。过期豁免应复核，不能用新增豁免掩盖问题。配置和报告字段见[开发与验收](../../../documents/development.md#代码审计)。
4. 汇报新增问题及影响，单列证据不足项和验证缺口。边界违规按已有规则处理。审计不能代替隔离回归。
