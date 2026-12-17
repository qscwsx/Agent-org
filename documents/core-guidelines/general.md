# G：通用规范

[返回编码规范索引](README.md)

本规范适用于仓库中的全部代码和编码准则本身，包括源代码、测试、脚本以及各分组的规则和示例。开始修改前先读本页和相关分组，完成后逐条核对新增或改动的内容。无需顺带重构未涉及的存量代码或重排其他规则。

手写源码遵循各语言的编写要求。自动生成的文件从生成器修改，原样引入的第三方代码和必须逐字保留的测试样本维持原格式。项目自行编写的生成器、适配代码和测试逻辑仍按本规范审查。

下文示例用于说明规则，可以假设接口存在并省略无关细节。编号用于稳定引用，阅读顺序可以调整。

<a id="g9"></a>

## G.9：每条编码规则使用统一格式和稳定编号

每条规则用一句明确的要求作标题，正文写清适用对象、触发条件和应采取的做法。新增规则使用该分组历史最大序号加一，已分配或废止的编号不得复用。调整顺序或措辞时保留原编号和锚点。新要求若改变了原规则的主题，另分配编号。

编号由分组代号、点和正整数构成，例如 `PY.2`。二级标题前写小写、去掉点号的锚点，例如 `<a id="py2"></a>`。在同一次变更中更新[索引](README.md)的标题、链接和相关引用。

| 组成部分 | 要求 |
| --- | --- |
| 原因 | 必需。指出具体故障、误用或维护成本 |
| 反例、示例 | 至少提供一项。需要对比行为时同时提供两项 |
| 替代方案 | 可选。说明其他可行的写法及选择条件 |
| 例外 | 可选。说明允许偏离规则的具体场景、理由和限度 |
| 注解 | 可选。解释必要的术语和容易误解的细节 |
| 检查方式 | 必需。给出检查命令或具体的人工判断条件，说明什么情况需要纠正 |

各部分按表中顺序使用三级标题。没有实际内容的小节直接省略。

**选择示例时**，优先使用开发中常见、读者无需掌握复杂背景就能理解的问题。允许虚构接口、简化类型或省略无关的导入和初始化。交代影响结论的假设，确保代码在这些前提下成立。标为可执行的示例必须给出运行条件和预期结果。

正反例尽量使用相同的场景、数据、接口和预期行为。只改变规则关注的部分。若修复本身必须改变行为，明确指出哪个输入会产生不同结果以及为什么。避免为制造违规而刻意拼凑代码。

**编写例外前**，确认该场景本来受规则约束，严格执行会妨碍另一项明确需求，且能说清何时、为何、允许偏离到什么程度。适用范围之外的情况写进正文，其他合规做法写进替代方案，术语和背景写进注解。不能仅为统一版式添加例外。

### 原因

稳定编号让审查意见在规则移动后仍能定位原文。明确的示例和检查条件让不同审查者可以对同一段代码作出一致判断。

### 反例

```markdown
## 函数参数

注意默认参数的使用，尽量写得合理。
```

读者无法判断具体风险，也无法用编号引用这条要求。

### 示例

下面展示一条完整的示范规则。`EX.1` 仅用于演示格式，不占用正式编号。

````markdown
<a id="ex1"></a>

## EX.1：为每次调用分别创建默认的可变列表

调用方未提供列表时，在函数体内创建新列表。

### 原因

默认列表在定义函数时创建。连续两次省略列表参数，第二次调用会读到第一次留下的数据。

### 反例

```python
def collect(value: str, items: list[str] = []) -> list[str]:
    items.append(value)
    return items
```

### 示例

```python
def collect(value: str, items: list[str] | None = None) -> list[str]:
    if items is None:
        items = []
    items.append(value)
    return items
```

### 检查方式

运行 `ruff check --select B006 example.py`。连续调用 `collect("甲")` 和 `collect("乙")`，
第二次应只返回 `["乙"]`。显式传入空列表时，返回值应仍是传入的那个列表。
````

### 检查方式

核对编号、锚点、索引和标题是否一一对应，检查原因、至少一个正例或反例、检查方式是否齐全。检查时跳过围栏代码块中的示范标题。对照变更前的索引检查旧编号是否被改派。逐项核对示例的前提和结果，删除不满足上述条件的例外。

<a id="g1"></a>

## G.1：复用已有实现，按需修改

优先复用职责、语义和适用条件符合当前需求的已有组件及公开接口。不得为了复用而破坏模块边界，也不得为尚未出现的需求引入通用抽象。改动范围应与本次任务一致。职责、约束或变化原因不同的操作，即使写法相似，也不必合并。

### 原因

重复实现会使同一规则分散在不同位置，造成行为不一致。复用错误的抽象则会引入不必要的依赖，使局部改动影响其他模块。

### 反例

```python
def resolve_attachment(workspace: Path, name: str) -> Path:
    return workspace / name
```

假设工作区已有统一的路径解析接口，负责校验名称和访问范围。自行拼接路径会绕过这些检查。

### 示例

```python
def resolve_attachment(resolver: WorkspacePathResolver, name: str) -> Path:
    return resolver.resolve(name)
```

复用已有公开接口，路径解析规则仍由其所属模块维护。

### 检查方式

标记重复实现已有能力、跨模块使用内部实现、为假设性需求添加抽象或超出本次任务的重构。

<a id="g2"></a>

## G.2：根据明确的风险和接口约束实施必要防护

每项防护都应能说明可能出现的失败、需要保护的条件以及负责处理的模块。没有依据时，不堆叠重复校验、兜底分支和通用封装。输入校验、授权、状态一致性和资源清理可以依据明确的风险提前实施，无需等待事故发生。

同一次操作中，已经校验且不会改变的条件可以沿用。数据跨越信任边界时，由接收方验证所需条件。权限、绑定、版本等可能变化的事实，由执行方在操作前复核。通过格式校验不能代替授权。

### 原因

重复检查会分散同一项约束。吞掉异常并返回成功会让调用者根据错误的信息继续执行。

### 反例

假设 `ReadRequest` 在构造时已拒绝空路径，且构造后不可修改。转发层再次检查同一条件。

```python
def forward_read(request: ReadRequest) -> ToolResult:
    if not request.path:
        raise ValueError("路径为空")
    return reader.read(request)
```

另一个常见问题是把配置读取失败当作空配置。这里约定由调用方处理加载失败。

```python
def load_settings(path: Path) -> Settings:
    try:
        return load_config(path)
    except Exception:
        return Settings()
```

### 示例

转发层沿用已校验的路径，读取端仍须按当前权限决定能否读取。配置加载失败时，错误继续传给负责处理它的调用方。

```python
def forward_read(request: ReadRequest) -> ToolResult:
    return reader.read(request)


def load_settings(path: Path) -> Settings:
    return load_config(path)
```

### 检查方式

逐项核对校验保护的条件、已有保证和条件可能变化的时机。检查权限撤销后操作是否被拒绝，读取失败或结果未知时调用方是否能识别失败。标记没有明确风险依据的重复判断和把失败变为成功的兜底。

<a id="g3"></a>

## G.3：按实际需求选择数据比较与摘要方式

普通状态比较、缓存失效和变更检测优先使用直接比较、版本号或已有标识。需要密码学摘要、完整性校验，或协议明确规定内容摘要时，选择满足要求的算法。仅要求标识稳定，不足以说明需要 SHA-256。

### 原因

序列化结果可能包含与业务无关的字段，也可能遗漏关键差异。额外编码和散列增加开销，还会让读者难以看出比较的对象。

### 反例

假设 `Config` 是数据类，其相等比较已覆盖需要比较的全部字段，字段均可序列化为 JSON。

```python
def config_changed(old: Config, new: Config) -> bool:
    old_data = json.dumps(asdict(old), sort_keys=True)
    new_data = json.dumps(asdict(new), sort_keys=True)
    return (
        hashlib.sha256(old_data.encode()).digest()
        != hashlib.sha256(new_data.encode()).digest()
    )
```

### 示例

```python
def config_changed(old: Config, new: Config) -> bool:
    return old != new
```

如果文件传输协议明确要求对原始字节计算 SHA-256 并返回小写十六进制字符串，则按协议计算。

```python
def content_digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()
```

校验内容还需要可信的预期摘要。若内容和摘要都能被同时替换，单独比较二者无法验证来源。

### 检查方式

核对哪些差异应触发变更。对普通比较，检查是否引入了无用的序列化或散列。对必须计算的摘要，核对算法、输入范围、编码、输出格式和预期摘要来源。

<a id="g4"></a>

## G.4：明确接口类型和数据语义

接口类型应明确表达参数、返回值及数据结构的语义。使用能够表达实际约束的具体类型，不得使用宽泛类型、不加说明的类型转换或无必要的忽略标记绕过类型设计。

Python 函数和方法的类型声明要求见 [PY.1](python.md#py1)，其他支持类型声明的语言采用相应的类型机制。未解析的外部输入、泛型接口或动态扩展可以使用与其语义相符的开放类型。能够确定类型时及时校验并收窄，避免把不确定性传给所有调用方。

### 原因

类型是可检查的接口契约。过于宽泛的类型会将本应在接口处明确的约束分散给所有调用方。

### 反例

```python
def execute(request: dict[str, Any]) -> dict[str, Any]:
    ...
```

无法通过签名判断调用所需字段、返回结构以及字段类型。

### 示例

```python
@dataclass(frozen=True)
class ToolRequest:
    tool_name: str
    arguments: Mapping[str, object]


@dataclass(frozen=True)
class ToolResponse:
    content: str


def execute(request: ToolRequest) -> ToolResponse:
    ...
```

工具参数本身可以随工具定义变化。其值由对应工具 Schema 校验，而公共请求和结果具有明确的结构。

### 检查方式

标记缺失接口类型、无必要的 `Any`、未经验证便强制转换为内部类型以及不合理的类型忽略。配置了静态类型检查的语言应同时通过对应检查。

<a id="g5"></a>

## G.5：在源文件开头说明用途

手写源文件开头必须使用该语言支持的注释或文档字符串，说明文件用途和主要职责。保留解释器声明、编码声明等必须位于文件前部的内容。Python 文件按 [PY.2](python.md#py2) 编写模块文档字符串。C 和 TypeScript 可以使用 `/* ... */`，Vue 可以使用 `<!-- ... -->`。

### 原因

文件说明帮助读者判断应从哪里开始修改。重复文件名没有提供职责信息，罗列全部函数又容易过时。

### 反例

```typescript
// jobManager.ts

export class JobManager {
    // 省略实现
}
```

### 示例

```typescript
/* 管理后台作业的登记、运行状态和资源回收。 */

export class JobManager {
    // 省略实现
}
```

### 检查方式

检查文件头是否位于合法位置、语法是否正确、说明是否与实际职责相符。只有文件名、作者或修改日期的注释不能代替用途说明。

<a id="g6"></a>

## G.6：用中文说明代码并保持注释准确

新增和修改的注释、文档字符串及示例说明使用中文，技术名称和标识符保留原名。每个类说明自己的职责。较大的函数和方法说明职责、主要流程、输入输出及必要的副作用。重要接口的调用说明按 [G.7](#g7) 编写。

在权限、并发、状态转换、异常恢复和不直观的算法处，说明关键决定的原因及必须保证的条件。不要逐行复述代码，也不能以“代码自解释”为由省略必要说明。实现改变时同步修订受影响的注释。

### 原因

代码展示了调用顺序，却未必能说明为什么不能调换顺序。失效的注释会误导后续修改。

### 反例

假设 `session.append(event)` 成功返回时，事件已持久化。以下注释没有解释两次调用的先后关系。

```python
# 追加事件
session.append(event)

# 发送通知
notify(event)
```

### 示例

```python
# 先持久化再通知，避免订阅者观察到重启后无法恢复的状态。
session.append(event)
notify(event)
```

### 例外

编译器、类型检查器或其他工具读取的固定指令必须保留原始语法，例如 `# type: ignore[assignment]`。仅指令本身免于翻译，附加的理由仍用中文说明。是否允许忽略类型错误按 [G.4](#g4) 判断。

### 检查方式

核对类、接口和关键逻辑的中文说明。检查修改执行顺序、失败处理或资源归属后，原注释是否还成立。删除没有提供额外信息的复述。

<a id="g7"></a>

## G.7：在重要接口的定义处写明参数和调用示例

公开接口、主要类，以及调用顺序复杂、具有重要副作用或特殊使用约束的函数和方法，必须在定义处写中文多行说明。Python 把文档字符串放在类、函数或方法签名下方，作为定义体的第一条语句。其他语言使用紧邻声明、能与接口关联的文档注释，例如 TypeScript 的 JSDoc。

- 首先说明用途、调用前提和必要的调用顺序。类的说明包含如何实例化和调用主要方法，重要方法在自身定义处说明如何调用。构造参数在类或构造方法的说明中逐项写清。
- 对调用者传入的每个参数，按签名顺序使用原参数名，说明含义和是否必填。可选参数写明默认值及省略后的行为。涉及单位、范围、格式、特殊取值、参数间约束或仅限关键字传参时，明确写出。
- 说明返回值及其含义、可能的失败及触发条件。存在副作用或需要释放资源时，说明影响范围、负责人和释放时机。
- 至少提供一个最小调用示例，展示必要参数和可核对的预期结果。抽象类和协议用具体实现或工厂演示。简单且无特殊约束的内部辅助函数、纯属性访问器无需重复写示例。
- 开发文档和测试可补充复杂场景，不能代替重要接口定义处的说明。接口签名、参数含义或默认值、返回结果、异常、调用顺序或资源归属发生变化时，必须在同一次变更中同步修改受影响的文档字符串、多行注释、调用示例、开发文档和测试。

### 原因

调用者查阅定义时需要知道参数怎样影响结果。仅有类型无法说明下标起点、空值语义或资源归属。过时的示例还会让调用者沿用旧接口。

### 反例

以下声明省略了实现。即使能看见签名，调用者也无法判断 `start` 从几开始、`limit` 是行数还是结束位置。

```python
class LineReader:
    def __init__(self, lines: tuple[str, ...]) -> None:
        ...

    def read(self, start: int, *, limit: int | None = None) -> tuple[str, ...]:
        ...
```

### 示例

类的说明展示构造和首次调用，方法的说明展示每个参数的作用和边界行为。下例使用内存数据，可用 Python 3.10 及以上版本的 `doctest` 验证。

```python
class LineReader:
    '''按原顺序读取内存中的文本行。

    构造参数
        lines（必填）：按读取顺序排列的字符串元组，每个元素代表一行。

    调用示例
        >>> reader = LineReader(("甲", "乙", "丙"))
        >>> reader.read(1, limit=1)
        ('乙',)
    '''

    def __init__(self, lines: tuple[str, ...]) -> None:
        self._lines: tuple[str, ...] = lines

    def read(self, start: int, *, limit: int | None = None) -> tuple[str, ...]:
        '''从指定下标开始读取，包含起始行。

        参数
            start（必填）：从 0 开始的行下标，必须为非负整数。
            limit（可选，仅限关键字）：最多读取的行数，单位为行。
                默认值 None 表示读到末尾，0 表示不读取任何行。

        返回
            按原顺序组成的字符串元组。剩余行数不足时返回剩余部分，
            起始下标超出末尾时返回空元组。

        异常
            start 或 limit 为负数时抛出 ValueError。

        调用示例
            >>> reader = LineReader(("甲", "乙", "丙"))
            >>> reader.read(1)
            ('乙', '丙')
            >>> reader.read(1, limit=0)
            ()
        '''
        if start < 0 or (limit is not None and limit < 0):
            raise ValueError("起始下标和读取行数必须非负")
        end = None if limit is None else start + limit
        return self._lines[start:end]
```

### 检查方式

逐项对照签名、实现和定义处的说明，检查参数是否遗漏、改名或改变含义，默认值、返回值和失败条件是否一致。核对调用示例使用的新签名和预期结果。涉及接口变更时搜索旧名称和旧调用方式，检查同一变更是否同步更新了相关说明、示例及测试。可执行示例使用隔离数据验证。

<a id="g8"></a>

## G.8：每行最多 100 个字符，按结构换行和缩进

手写源代码的每个物理行最多 **100 个字符**。正好 100 个字符可以保留。除本条列出的例外，写入第 101 个字符前必须换行。编辑器的自动折行不会改变源文件，不能代替实际换行。

- 从行首开始计数，缩进、空格、标点、代码、行尾注释和文档字符串都计入。每个 Unicode 码点计 1 个字符，中文和英文字母各计 1 个。行尾的换行符（`LF` 或 `CRLF`）不计入。
- 上限同样适用于规范中的代码示例。项目格式化配置规定更短的行长时遵循更短的限制。格式化工具没有主动拆行时，仍须手动调整。
- 每条独立语句、分支、函数和样式规则按结构分行。即使未达到 100 个字符，也不要将它们挤在同一行。
- 长参数列表、对象、条件表达式、模板属性和样式声明在语法允许的位置换行，续行按相应语言的格式缩进。不要为了压缩行长而改成难懂的缩写。

### 原因

明确上限能让不同编辑器和检查工具给出一致判断。按结构分行便于逐项核对分支、参数和副作用。

### 反例

下面这行没有超限，但把一个条件和两条独立语句挤在了一起。

```python
if is_ready: summary = build_summary(task); summaries.append(summary)
```

### 示例

把条件和操作分行。下面的 `ToolRequest` 若按示例中的空格写在一行，且省略尾随逗号，共 121 个字符，必须拆分。

```python
if is_ready:
    summary = build_summary(task)
    summaries.append(summary)

request = ToolRequest(
    tool_name="read_file",
    arguments={
        "path": report_path,
        "offset": start_offset,
        "limit": page_size,
    },
)
```

### 例外

URL、字符串字面量和模板字面量可以超过 100 个字符。为保持内容完整、便于阅读和复制，无需仅为满足行长限制而拆分、拼接或插入换行。

例外只适用于这些内容本身。同一行中的参数列表、调用链、模板插值中的代码和其他语句仍须按结构换行。上述示例中的短字符串不影响整个调用的换行要求。

### 检查方式

运行 `rg -n '^[^\r\n]{101}' example.py` 列出超过 100 个字符的候选行。逐行确认超长原因，允许保留完整的 URL、字符串字面量和模板字面量，其他超长代码必须换行。用普通代码的 100 和 101 个字符样本分别验证放行和拒绝，再核对三类例外。普通功能修改不附带无关的整文件重排。

<a id="g10"></a>

## G.10：为可以自动判定的新增规则配套检查

新增规则时，将无需理解业务语义就能可靠判断的部分接入项目的验证流程，并在规则的“检查方式”中写明检查项或命令。优先复用静态分析、格式化、类型检查和依赖检查工具，现有工具不能满足时再编写脚本。

模块职责是否合理、示例是否典型、性能是否值得引入缓存等问题由审查者判断。对于部分可以自动检查的规则，写明哪些条件仍需人工核对。

### 原因

仅靠人工记忆容易漏掉重复出现的违规。配置了工具却没有执行检查，新增违规仍能通过验证。

### 反例

要求禁止通配符导入，却只提醒审查者留意下面的写法。

```python
from tools import *
```

### 示例

假设项目使用 Ruff，在现有检查中启用 `F403`，并让验证流程执行相应命令。可用下面的命令单独验证这一项。

```shell
ruff check --select F403 src tests
```

用上面的通配符导入验证检查失败，改为 `from tools import read_file` 后应通过该项检查。

### 注解

引入检查时若已有存量违规，记录基线或分阶段处理。限制豁免范围，移除已经修复的条目，不得将新增违规补进历史基线或整体关闭检查。

### 检查方式

确认检查命令确实由验证流程执行。用一对只相差目标违规的样本验证拒绝和通过，核对新增忽略项的理由和范围。

<a id="g11"></a>

## G.11：只存储必要状态，通过计算获得派生值

一个值若始终可以从已有状态计算得到，优先通过函数、方法或属性计算，避免额外维护副本。历史快照、审计记录和独立产生的事实需要保留当时的信息，不能用当前状态的计算结果替代。

### 原因

重复存储要求所有写入路径同步更新多份数据。重试、取消、恢复或异常中断都可能让它们不一致。

### 反例

每个调用只登记一次，完成通知可能重复送达。下面的计数会把第二次完成通知也算进去。

```python
class ToolCalls:
    def __init__(self) -> None:
        self._finished: dict[str, bool] = {}
        self._pending: int = 0

    def start(self, call_id: str) -> None:
        self._finished[call_id] = False
        self._pending += 1

    def finish(self, call_id: str) -> None:
        self._finished[call_id] = True
        self._pending -= 1

    @property
    def pending_count(self) -> int:
        return self._pending
```

### 示例

保持登记和完成的写入语义，只改变剩余数量的获取方式。

```python
class ToolCalls:
    def __init__(self) -> None:
        self._finished: dict[str, bool] = {}

    def start(self, call_id: str) -> None:
        self._finished[call_id] = False

    def finish(self, call_id: str) -> None:
        self._finished[call_id] = True

    @property
    def pending_count(self) -> int:
        return sum(not done for done in self._finished.values())
```

调用 `start("A")` 后连续两次调用 `finish("A")`。反例返回 `-1`，示例返回 `0`，与当前没有待处理调用的事实一致。

### 例外

反复计算确实无法满足性能要求时，可以缓存派生值。写明性能依据、负责维护缓存的模块、更新或失效条件，以及读者如何确认缓存对应当前输入。避免让多个调用者自行同步同一份缓存。

### 检查方式

逐项判断新增字段能否从其他状态推导。用重复通知、取消和恢复检查结果。对缓存核对输入变化、失效和读取的时机，确认读者不会把过期结果当作当前值。

<a id="g12"></a>

## G.12：基础设施不得实现特定业务或插件的专用逻辑

共享基础设施提供调度、取消、错误传播和资源管理等通用机制。具体能力通过公开的注册接口、扩展点、策略或事件接入。装配入口可以选择并注册具体实现，核心流程不按业务名、插件名或后端类型添加专用分支。

### 原因

每增加一个专用分支，基础设施就多依赖一个具体实现。新增、禁用或移除能力时都要修改公共流程。

### 反例

假设每个后端只在批次包含其工具时准备一次，准备时需要看到整个批次。

```python
def before_tool_batch(batch: ToolBatch) -> None:
    if any(call.name == "powershell" for call in batch.calls):
        sandbox.prepare(batch)

    if any(call.name == "remote_query" for call in batch.calls):
        mcp_backend.prepare(batch)
```

### 示例

把匹配条件和准备操作交给对应扩展。装配入口按原顺序分别注册沙箱和远程查询扩展，每个扩展只注册一次。下例中 `matches` 是无副作用的判断。

```python
class ShellExtension:
    def matches(self, batch: ToolBatch) -> bool:
        return any(call.name == "powershell" for call in batch.calls)

    def prepare(self, batch: ToolBatch) -> None:
        sandbox.prepare(batch)


def before_tool_batch(
    batch: ToolBatch,
    extensions: Sequence[BatchExtension],
) -> None:
    for extension in extensions:
        if extension.matches(batch):
            extension.prepare(batch)
```

远程查询扩展以同样方式匹配 `remote_query`。普通工具不触发这两个扩展，同一批次包含两次 Shell 调用也只准备一次沙箱。两种工具都出现时，按注册顺序各准备一次。

### 检查方式

检查公共流程是否直接依赖某项业务的名称、实现或专用开关。分别验证无匹配、单个匹配、重复调用和多个扩展匹配时的执行次数、顺序和输入。增删扩展时，公共流程应保持不变。

<a id="g13"></a>

## G.13：在系统集成处转换外部数据

对接模型供应商、远程服务或插件协议时，由对应适配器完成必要的校验、转换和错误映射。内部业务使用统一的领域类型。向外部写入时由适配器转换为目标格式。

可以为诊断、转发或审计保留原始数据，业务判断只使用转换后的字段。只有一个来源时，简单的转换函数通常就足够。

### 原因

外部系统使用不同的字段和状态值。如果业务代码分别解释这些差异，供应商调整协议时就要逐处修改。

### 反例

假设两个供应商都区分正常完成和长度受限。遇到未知的结束原因时，两者都要求报告错误。

```python
def ended_normally(provider: str, value: str) -> bool:
    if provider == "A":
        if value in ("end_turn", "max_tokens"):
            return value == "end_turn"
    elif provider == "B":
        if value in ("stop", "length"):
            return value == "stop"
    raise ValueError("未知供应商或结束原因")
```

所有需要判断结束原因的业务模块都要认识供应商和对应的协议值。

### 示例

连接配置选择对应的适配器，未知供应商在选择时拒绝。每个适配器将本协议的结束原因转换成同一组内部值。

```python
class FinishReason(Enum):
    COMPLETED = "completed"
    LENGTH_LIMIT = "length_limit"


def from_provider_a(value: str) -> FinishReason:
    if value == "end_turn":
        return FinishReason.COMPLETED
    if value == "max_tokens":
        return FinishReason.LENGTH_LIMIT
    raise ValueError("未知供应商或结束原因")


def from_provider_b(value: str) -> FinishReason:
    if value == "stop":
        return FinishReason.COMPLETED
    if value == "length":
        return FinishReason.LENGTH_LIMIT
    raise ValueError("未知供应商或结束原因")


def ended_normally(reason: FinishReason) -> bool:
    return reason is FinishReason.COMPLETED
```

### 检查方式

核对两个来源的正常完成、长度受限和未知值。检查业务层是否仍直接判断供应商字段，未知值是否被静默解释为成功，写回外部系统时是否采用相应的协议格式。

<a id="g14"></a>

## G.14：用类型排除无效的状态组合

通过枚举、互斥类型变体、参数约束和数据结构表达必须成立的关系。存在运行时才能判断的约束时，应在构造、解析或状态转换边界验证，不能依赖每个消费方都重新识别无效组合。

相互独立的事实分别表示，不要强行合并成互斥状态。外部输入或旧数据在解析时可以包含非法组合，进入业务流程前必须转换或拒绝。

### 原因

允许非法状态出现在普通对象中，会迫使所有使用者知道哪些字段组合属于异常情况，并造成重复判断和遗漏。

### 反例

```python
@dataclass
class JobState:
    phase: Literal["pending", "running"]
    process_id: int | None = None
```

假设等待中的任务尚未分配进程，运行中的任务必须有进程 ID。上述类型却同时允许运行中缺少进程 ID 和等待中携带进程 ID。

### 示例

```python
@dataclass(frozen=True)
class PendingJob:
    phase: Literal["pending"] = field(default="pending", init=False)


@dataclass(frozen=True)
class RunningJob:
    process_id: int
    phase: Literal["running"] = field(default="running", init=False)


JobState = PendingJob | RunningJob
```

静态类型检查可以发现 `RunningJob(None)` 传错了类型。Python 运行时不会自动执行类型注解中的检查。解析外部输入时要验证进程 ID，状态转换时先检查当前阶段能否转换，再构造完整的下一状态。进程是否仍存活由负责进程管理的模块判断。

### 检查方式

标记不合理的可选字段组合、同时表示多个互斥状态的布尔标志和分散在消费方的重复状态判断。检查非法转换是否被拒绝，合法状态是否能由类型表达。

<a id="g15"></a>

## G.15：禁止嵌套条件表达式，保持分支清晰

单个条件表达式只用于容易直接理解的二选一计算。条件表达式的判断部分和两个分支中都不得嵌套另一个条件表达式。多种情况用独立分支、提前返回或明确的映射关系表达。

### 原因

嵌套条件表达式隐藏判断顺序和剩余情况，维护者难以确定某个值由哪一项条件产生。

### 反例

假设一次操作可以同时记录多个独立信号，对外报告时按取消、拒绝、失败的顺序选择最优先的一项。

```python
def error_kind(result: OutcomeSignals) -> str:
    return (
        "cancelled" if result.cancelled
        else "denied" if result.denied
        else "failed" if result.failed
        else "ok"
    )
```

多层分支虽然写成一个表达式，但不便逐项核对判断优先级。

### 示例

```python
def error_kind(result: OutcomeSignals) -> str:
    if result.cancelled:
        return "cancelled"
    if result.denied:
        return "denied"
    if result.failed:
        return "failed"
    return "ok"
```

分支按原有优先顺序独立表达。单个简单二选一表达式仍然允许。

```python
label = "已启用" if enabled else "已禁用"
```

### 检查方式

静态检查条件表达式的判断和分支是否再次包含条件表达式。Python 可用 `ast.parse` 解析源码，在每个 `ast.IfExp` 的 `test`、`body` 和 `orelse` 中查找嵌套的 `ast.IfExp`。对照改写前后的短路行为及优先级。示例中三个布尔信号共有八种组合，逐一核对结果。

<a id="g16"></a>

## G.16：变更外部输入时按旧值的实际影响处理

当已发布的接口、配置或持久化数据存在无法同步升级的写入方时，先按旧版本的规则解释输入，再判断忽略旧值会造成什么影响。字段缺失时采用的旧默认值也要纳入比较。能够用新字段保留原行为时，优先在读取处转换。

从未支持过的错误输入按正常校验拒绝。能够同步修改的内部调用方在同一变更中更新。持久化版本、权限决定和迁移另有专门要求时，同时遵循对应子系统的规则。

### 原因

仅按字段是否出现决定拒绝或忽略，既可能使无害的旧配置无法加载，也可能让旧版本明确禁止的操作实际发生。

### 反例

旧版导出配置中，`dry_run` 默认为 `False`，为 `True` 时只预览。`notify` 默认为空列表，非空时发送可选的完成通知。新版移除这两项功能，真实写入是唯一的导出方式。

```python
def upgrade_config(old: LegacyExportConfig) -> ExportConfig:
    return ExportConfig(target=old.target)
```

直接丢弃 `dry_run=True` 会让原本只预览的任务写入真实目标。

### 示例

解析器已按旧默认值补齐缺失字段。调用方负责向配置使用者展示返回的提示，遇到 `ConfigError` 时停止该项导出并展示原因。

| 旧值 | 忽略后的影响 | 处理方式 |
| --- | --- | --- |
| `dry_run=False` 或 `notify=[]` | 无行为变化 | 继续，不提示 |
| `notify` 非空 | 丢失可选通知，导出仍可正确执行 | 继续并告知使用者 |
| `dry_run=True` | 发生原来禁止的真实写入 | 阻止该项导出，说明原因和替代办法 |

```python
def upgrade_config(
    old: LegacyExportConfig,
) -> tuple[ExportConfig, tuple[str, ...]]:
    if old.dry_run:
        raise ConfigError("已停止导出。新版不支持只预览，请改用支持预览的版本。")

    notices: tuple[str, ...] = ()
    if old.notify:
        notices = ("新版不再发送完成通知，请手动核对导出结果。",)

    return ExportConfig(target=old.target), notices
```

两项同时启用时，优先阻止写入。若旧版本默认只预览，即使用户从未显式写出 `dry_run`，也必须保留这项限制。

### 检查方式

检查删除字段、调整默认值、收窄输入范围和改变行为的影响。覆盖缺失字段、显式默认值、非默认值和多个旧值并存的情况。验证通知确实送达对应使用者，受限制的操作没有发生。对外可感知的破坏性变更写入升级说明。

---

## 参考

- [DeepSeek Harness 核心准则](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/core-guidelines/README.zh.md)
- [DeepSeek Harness 通用准则](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/core-guidelines/general.zh.md)
- [C++ Core Guidelines](https://isocpp.github.io/CppCoreGuidelines/CppCoreGuidelines)
- [Google Python Style Guide](https://google.github.io/styleguide/pyguide.html)
- [Python PEP 8](https://peps.python.org/pep-0008/)
- [OWASP Input Validation Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Input_Validation_Cheat_Sheet.html)
