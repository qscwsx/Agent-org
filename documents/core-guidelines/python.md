# PY：Python 规范

[返回编码规范索引](README.md)

本规范补充[通用规范](general.md)中与 Python 语言机制有关的要求。示例按 [G.1](general.md#g1) 省略与所讨论行为无关的导入和初始化。

<a id="py1"></a>

## PY.1：明确标注参数、返回值、类属性和数据结构的类型

函数和方法必须标注参数类型与返回类型，包括 `__init__` 的 `-> None`。实例方法的 `self` 和类方法的 `cls` 无需重复标注。类属性和实例状态在声明或首次初始化时显式标注类型，类型可以直接推断的局部变量无需重复标注。

数据结构的类型应说明字段或元素的含义。动态输入、泛型接口及类型收窄按 [G.5](general.md#g5) 处理，不用无必要的 `Any` 或忽略标记绕过类型检查。外部输入的运行时校验见 [G.3](general.md#g3)。

### 原因

Python 不会自动按类型注解校验传入的值。缺失或过于宽泛的类型会使调用方难以判断接口接受什么数据，类型错误也可能直到运行时才暴露。

### 示例

```python
class Worker:
    """按接收顺序保存当前 Worker 的消息。"""

    def __init__(self) -> None:
        self.messages: list[str] = []

    def add_message(self, message: str) -> None:
        self.messages.append(message)
```

### 检查方式

核对参数、返回值、类属性和实例状态的声明，检查容器的元素类型是否与实际读写一致。标记缺失的注解、无必要的 `Any` 以及掩盖类型错误的忽略标记。

<a id="py2"></a>

## PY.2：在文件开头编写中文模块文档字符串

每个手写 Python 源文件都要在开头用中文说明模块用途和主要职责。模块文档字符串是文件中的第一条语句，位于所有导入之前。若有解释器声明或编码声明，保留它们在文件头的位置，文档字符串紧随其后。

模块、类、函数和方法的文档字符串统一使用三双引号 `"""说明"""`。类和重要接口的说明要求见 [G.7](general.md#g7) 和 [G.8](general.md#g8)。

### 原因

模块文档字符串便于读者和文档工具识别模块职责。放在导入语句之后的字符串不会成为模块文档字符串。

### 示例

下例展示同时存在解释器和编码声明时的顺序。无需为了编写文档字符串而添加这两项声明。

```python
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""启动宿主并管理应用程序的退出流程。"""

import sys
```

### 检查方式

确认模块说明位于文件头声明之后、所有导入之前，内容与模块实际职责一致。核对各处文档字符串是否使用三双引号。

<a id="py3"></a>

## PY.3：禁止使用可变对象作为函数默认参数

不得将列表、字典、集合或其他可变实例直接作为函数或方法的参数默认值。调用方省略参数时，在函数体内创建本次调用需要的对象。若 `None` 已有独立含义，用单独的标记区分省略参数和显式传入 `None`。

### 原因

默认值在定义函数时求值。多次调用共享同一个默认对象，后一次调用可能读到前一次留下的数据，也可能修改前一次已经返回的结果。

### 反例

假设每次省略 `items` 时都要从空列表开始，显式传入列表时则向原列表追加元素。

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

连续调用 `collect("甲")` 和 `collect("乙")`，两次返回的列表应分别保留 `["甲"]` 和 `["乙"]`。显式传入空列表时，返回值应是传入的同一个对象，原列表中应包含新增元素。

<a id="py4"></a>

## PY.4：明确区分实例状态与类级共享状态

属于单个对象的可变状态在实例中初始化。数据类用 `field(default_factory=...)` 为各实例创建独立的可变默认值。确需多个实例共享的状态用 `ClassVar` 明确声明。

框架要求在类定义中声明的元数据遵循框架约定。例如 `ctypes.Structure` 的 `_fields_` 描述整个类的内存布局，不能移入实例初始化方法。

### 原因

多个实例会读到同一个可变类属性。一个 Worker 向共享列表追加消息，其他 Worker 也会读到这条消息。

### 反例

假设每个 Worker 都有独立的消息列表。

```python
class Worker:
    """保存当前 Worker 的消息。"""

    messages: list[str] = []
```

### 示例

普通类在构造时创建列表。

```python
class Worker:
    """保存当前 Worker 的消息。"""

    def __init__(self) -> None:
        self.messages: list[str] = []
```

数据类可以用默认工厂在调用方省略 `messages` 时创建列表。

```python
@dataclass
class Worker:
    """保存当前 Worker 的消息。"""

    messages: list[str] = field(default_factory=list)
```

如果所有注册表实例按设计共用一份命令处理器映射，则在类上显式声明。

```python
class CommandRegistry:
    """为所有实例维护同一份命令处理器映射。"""

    handlers: ClassVar[dict[str, CommandHandler]] = {}
```

### 注解

`ClassVar` 表达类级共享的意图。共享状态的并发访问和清理仍由持有该状态的组件负责。

### 检查方式

分别用默认参数创建两个 Worker，向其中一个追加消息，另一个的列表应保持为空。对声明为共享的属性，确认共享范围符合需求，且各实例能够看到同一份更新。核对框架声明的用途，避免将类级元数据误当作实例状态。

<a id="py5"></a>

## PY.5：区分缺失值与合法的假值

判断参数或结果是否为 `None` 时，使用 `is None` 或 `is not None`。当 `0`、空字符串、空容器或 `False` 具有独立业务含义时，不得用隐式布尔判断或 `or` 将它们当作缺失值。

### 原因

多种值在布尔判断中都为假。用真假决定是否采用默认值，可能覆盖调用方明确指定的值。

### 反例

假设 `limit=None` 表示采用默认上限 20 条，`limit=0` 表示不读取任何记录，正整数表示调用方指定的上限。

```python
def resolve_limit(limit: int | None) -> int:
    return limit or 20
```

传入 `0` 时，反例会把读取上限改成 20 条。

### 示例

```python
def resolve_limit(limit: int | None) -> int:
    if limit is None:
        return 20
    return limit
```

### 检查方式

检查采用默认值的条件是否与参数含义一致。分别传入 `None`、`0` 和 `5`，结果应依次为 `20`、`0` 和 `5`。

<a id="py6"></a>

## PY.6：不得使用 assert 实施必要的运行时校验

参数验证、授权、状态一致性等必须在运行时生效的条件，应使用明确的条件判断及异常或失败结果。`assert` 可用于测试或允许在优化模式下省略的调试断言。程序正常运行所必需的状态更新、资源释放等操作不得依赖断言表达式求值。

### 原因

Python 启用优化时可以移除整条断言，连同表达式中的函数调用一起跳过。

### 反例

假设未经授权的会话必须在执行沙箱操作前被拒绝。

```python
assert session.is_authorized
```

### 示例

```python
if not session.is_authorized:
    raise PermissionError("沙箱会话未授权")
```

### 检查方式

确认省略全部调试断言后，必要操作仍会执行。普通模式和优化模式下，未授权会话都应被拒绝，已授权会话都应能通过该项检查。

<a id="py7"></a>

## PY.7：只捕获当前逻辑能够处理的异常

优先捕获具体的异常类型，`try` 块只包含需要这项处理的操作。避免裸 `except:` 或无明确理由捕获 `BaseException`。在任务隔离等场景确需捕获 `Exception` 时，明确由谁记录、转换或继续传播失败。清理时的控制流见 [PY.12](#py12)。

### 原因

捕获范围过大会把不同故障当成同一个可恢复条件。裸捕获还可能拦截退出、取消等控制信号。

### 反例

假设只有文件不存在时才允许返回 `None`。

```python
def read_optional(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except:
        return None
```

### 示例

```python
def read_optional(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
```

### 检查方式

核对每个捕获分支能处理的失败及其来源。示例中，文件不存在时应返回 `None`，空文件应返回空字符串，权限不足或解码失败时应将异常传给调用方。

<a id="py8"></a>

## PY.8：不得在导入模块时意外执行应用逻辑

可导入的模块不得在导入时启动服务、创建后台任务、读写外部业务数据或执行其他运行阶段的操作。将这些行为放入显式启动函数，由装配代码或程序入口调用。常量、类型定义和必要的模块注册可以保留在顶层，但不能借此触发上述操作。

### 原因

Python 导入模块时会执行顶层代码。测试、文档工具或其他模块仅为使用其中的定义而导入时，可能意外启动应用或修改业务数据。

### 反例

假设 `cli.py` 只在作为程序入口执行时启动宿主。

```python
start_host()
```

### 示例

```python
def main() -> None:
    start_host()


if __name__ == "__main__":
    main()
```

### 检查方式

检查模块顶层语句及其间接调用，包括类定义体、装饰器、默认参数表达式、对象初始化和注册函数。在隔离条件下，单独导入示例模块时不应调用 `start_host()`，作为入口执行时应调用一次。

<a id="py9"></a>

## PY.9：使用明确的导入，不使用通配符导入

导入模块或明确需要的名称，不使用 `from module import *`。包对外提供的名称应通过明确导入和公开接口约定表达，不依赖其他模块偶然导入的名称。

### 原因

通配符导入会让当前模块引入的名称随上游导出列表变化，可能造成命名冲突。依赖未公开的间接导入还会使上游清理内部依赖时破坏调用方。

### 反例

假设 `tools` 公开多个工具，当前模块只使用 `read_file`。

```python
from tools import *

content = read_file(path)
```

### 示例

```python
from tools import read_file

content = read_file(path)
```

### 检查方式

核对导入名称是否属于所依赖模块的公开接口。示例中读取同一路径应得到相同内容，`tools` 新增其他导出名称时不应将它们引入当前模块。

<a id="py10"></a>

## PY.10：明确 asyncio 协程和任务的执行、归属及取消行为

创建协程对象后，明确由谁负责执行。当前操作需要等待结果时使用 `await`，需要并发执行时将协程交给有明确归属的任务或任务组。也可以将协程返回或传给负责执行的调用方，不得创建后直接丢弃。

创建 `asyncio.Task` 时，明确由哪个调用方或组件保留引用、等待任务结束并处理结果或异常。长期后台任务由所属组件管理。组件关闭时，按约定向需要停止的任务发出取消请求，并等待所有归属该组件的任务完成清理并结束。协程收到取消信号后应完成必要清理，通常应继续传播 `CancelledError`。

需要共同结束、且一个任务失败时应取消同组其他任务的并发操作，优先使用 `asyncio.TaskGroup`。需要独立完成、独立失败的任务应分别管理，避免一个事项失败时取消无关事项。

### 原因

调用协程函数只会创建协程对象。若没有任何一方等待或调度它，协程体中的操作就不会执行。

未保留引用的任务可能在完成前被回收。调用方过早返回还可能导致失败无人处理，或让任务在所属组件关闭后继续使用已经释放的资源。

### 反例

假设 `Worker.stop()` 是协程函数，`shutdown()` 必须等 Worker 停止后才能正常返回。下面的代码丢弃了协程对象，停止逻辑没有执行。

```python
async def shutdown(worker: Worker) -> None:
    worker.stop()
```

假设 `Worker.run()` 成功时返回 `None`，失败时抛出普通异常。`run_batch()` 必须等待本批任务全部结束。若有子任务抛出普通异常，应取消其余未完成的任务，并将失败传给调用方。单个子任务被取消不触发同组取消。

```python
async def run_batch(workers: Sequence[Worker]) -> None:
    for worker in workers:
        asyncio.create_task(worker.run())
```

这里已经调度了任务，但函数返回时无法保证这一批任务已经结束。

### 示例

停止单个 Worker 时直接等待停止操作完成。

```python
async def shutdown(worker: Worker) -> None:
    await worker.stop()
```

批量执行时，由任务组等待本批任务结束。以下写法适用于 Python 3.11 及以上版本。

```python
async def run_batch(workers: Sequence[Worker]) -> None:
    async with asyncio.TaskGroup() as group:
        for worker in workers:
            group.create_task(worker.run())
```

### 替代方案

如果接口只负责创建待执行的操作，可以返回可等待对象，由调用方决定何时执行。例如，调用方通过 `await create_job(worker)` 等待这个 Worker 完成工作。

```python
def create_job(worker: Worker) -> Awaitable[None]:
    return worker.run()
```

### 注解

`TaskGroup` 会等待组内任务结束，并把子任务抛出的普通异常汇总到 `ExceptionGroup` 中。子任务单独以 `CancelledError` 结束或正常返回 `False`，都不会自动触发同组取消。如果业务用返回值表达失败，调用方必须明确处理该结果。

### 检查方式

沿调用路径确认每个协程最终由谁等待或调度。示例中，`shutdown()` 正常返回时 Worker 应已停止。调用 `create_job()` 后，接收方应接管返回的可等待对象，不能直接丢弃。

分别核对整批成功、子任务抛出普通异常、单个子任务被取消和调用方取消整批任务时的行为。确认失败按约定传播，需要取消的任务完成清理，独立任务仍可推进。组件关闭后不得遗留无人管理的后台任务。

<a id="py11"></a>

## PY.11：避免在 asyncio 事件循环线程中执行阻塞操作

协程和事件循环回调不得直接调用阻塞式休眠或等待，不得在事件循环线程中执行可能长时间阻塞的同步 I/O 或耗时计算。优先使用异步接口。确需同步操作时，根据工作性质选择合适的线程或进程执行。短时间的普通计算可以直接完成。

### 原因

`async def` 不会自动使同步调用变成异步操作。事件循环线程被占用时，其他任务、取消请求和超时处理也会被推迟。

### 反例

假设 `delay` 是重试前等待的非负秒数，等待期间其他任务应能继续运行。

```python
async def wait_before_retry(delay: float) -> None:
    time.sleep(delay)
```

### 示例

```python
async def wait_before_retry(delay: float) -> None:
    await asyncio.sleep(delay)
```

### 注解

取消等待线程结果的协程，不会自动停止线程中已经开始的操作。需要中止底层操作时，应明确相应的停止和资源释放方式。

### 检查方式

沿调用链核对同步 I/O、休眠、等待和计算是否占用事件循环线程。在一个任务等待重试期间，另一个已经就绪的任务应能继续执行，取消请求也应能得到处理。

<a id="py12"></a>

## PY.12：不得在 finally 中覆盖原有返回结果或异常

`finally` 用于执行清理。不得使用会跳出该 `finally` 块的 `return`、`break` 或 `continue`。仅在块内结束或继续内层循环的语句不属于这种情况。

### 原因

执行 `finally` 时，原代码可能已经准备返回结果，也可能有异常正在传播。跳出清理块的控制流可能替换返回值或丢弃尚未传播的异常。

### 反例

假设每次接收数据后都要关闭连接，成功时返回接收到的字节，失败时将异常传给调用方。下例假设 `close()` 正常完成。

```python
def receive(connection: Connection) -> bytes:
    try:
        return connection.receive()
    finally:
        connection.close()
        return b""
```

无论接收成功还是失败，反例都会返回空字节串。

### 示例

```python
def receive(connection: Connection) -> bytes:
    try:
        return connection.receive()
    finally:
        connection.close()
```

### 检查方式

沿正常返回和异常传播两条路径核对清理行为。接收到 `b"ok"` 时应原样返回，接收抛出 `TimeoutError` 时调用方应收到该异常。两种情况下都应恰好关闭一次连接。

<a id="py13"></a>

## PY.13：避免延迟执行的闭包意外捕获循环变量

在循环中创建可能跨越当前迭代执行的函数或回调时，如果它需要使用本次迭代的值，就在创建时绑定该值。可以使用 `functools.partial` 或函数工厂。仅在本次迭代内同步执行的函数，以及按设计需要读取最新状态的回调，无需固定当前值。

### 原因

闭包在调用时读取外层变量。循环的每次迭代都会给同一个变量重新赋值，延迟执行的多个回调因此可能全部操作最后一个对象。用 `def` 定义的内部函数和 `lambda` 都有这种行为。

### 反例

假设每个 Worker 的字符串 ID 唯一，`stop_worker(worker_id)` 是同步函数。注册结束后，调用任一无参数回调，只应停止对应的 Worker。

```python
def make_callbacks(worker_ids: Sequence[str]) -> dict[str, Callable[[], None]]:
    callbacks: dict[str, Callable[[], None]] = {}
    for worker_id in worker_ids:
        callbacks[worker_id] = lambda: stop_worker(worker_id)
    return callbacks
```

字典的键各不相同，但所有回调读取的都是同一个 `worker_id`。

### 示例

```python
from functools import partial


def make_callbacks(worker_ids: Sequence[str]) -> dict[str, Callable[[], None]]:
    callbacks: dict[str, Callable[[], None]] = {}
    for worker_id in worker_ids:
        callbacks[worker_id] = partial(stop_worker, worker_id)
    return callbacks
```

### 注解

`partial` 保存传入对象的引用。若回调需要保留可变对象在注册时的内容，应提取所需字段或复制相应数据。

### 检查方式

按 A、B、C 的顺序注册，等循环结束后按 B、A、C 的顺序触发回调。记录传给 `stop_worker` 的 ID，顺序应为 B、A、C。反例会连续三次传入 C。

<a id="py14"></a>

## PY.14：明确资源的释放责任和释放时机

获取文件、连接、锁或进程句柄等需要显式释放的资源时，明确由谁在何时释放。正常完成、提前返回、异常和取消等适用路径都要执行必要清理。初始化中途失败时，也要释放此前已经取得且仍由本次初始化负责的资源。

作用域明确的资源优先使用 `with`、`async with` 或 `try/finally` 管理。跨多次调用持有的资源由所属组件在关闭或卸载时释放。借用资源时遵守持有者的约定，只有明确接管释放责任后才由接收方关闭。清理时的控制流见 [PY.12](#py12)。

不得依赖垃圾回收或 `__del__` 完成必要的释放。即使提供了终结器作为补充，正常路径也应保证按时释放资源。

### 原因

对象不可达后，Python 不保证立即执行清理。等待垃圾回收可能让文件描述符长期占用，或让其他操作一直等不到锁。

### 反例

假设函数负责打开文件、读取第一行并在退出前关闭文件。调用方只接收读取结果，不接管文件。下例假设关闭操作正常完成。

```python
def read_first_line(path: Path) -> str:
    file = path.open(encoding="utf-8")
    return file.readline()
```

即使某次调用后文件恰好立即关闭，这段代码也没有保证关闭时机。

### 示例

```python
def read_first_line(path: Path) -> str:
    with path.open(encoding="utf-8") as file:
        return file.readline()
```

### 检查方式

用保留外部引用的模拟文件分别验证读取成功和读取抛出异常的路径。函数退出时文件都应已经关闭，调用方应收到原始首行或读取异常。对于长期持有的资源，核对初始化失败、组件关闭和任务取消时的释放责任，确认不会提前关闭借用的资源。

---

## 参考

- [Google Python Style Guide](https://google.github.io/styleguide/pyguide.html)
- [PEP 8](https://peps.python.org/pep-0008/)
- [PEP 257](https://peps.python.org/pep-0257/)
- [Python 类型系统规范](https://typing.python.org/en/latest/spec/)
- [Python 教程：默认参数](https://docs.python.org/3/tutorial/controlflow.html#default-argument-values)
- [Python 教程：类属性与实例属性](https://docs.python.org/3/tutorial/classes.html#class-and-instance-variables)
- [Python 文档：数据类的默认工厂](https://docs.python.org/3/library/dataclasses.html#default-factory-functions)
- [Python 文档：ctypes 结构体](https://docs.python.org/3/library/ctypes.html#ctypes.Structure)
- [Python 语言参考：assert](https://docs.python.org/3/reference/simple_stmts.html#the-assert-statement)
- [Python 教程：异常处理](https://docs.python.org/3/tutorial/errors.html)
- [Python 语言参考：finally](https://docs.python.org/3/reference/compound_stmts.html#finally-clause)
- [Python 文档：asyncio 任务](https://docs.python.org/3/library/asyncio-task.html)
- [Python 文档：asyncio 开发实践](https://docs.python.org/3/library/asyncio-dev.html)
- [Python 常见问题：循环中定义的函数为何返回相同结果](https://docs.python.org/3/faq/programming.html#why-do-lambdas-defined-in-a-loop-with-different-values-all-return-the-same-result)
- [Python 文档：functools.partial](https://docs.python.org/3/library/functools.html#functools.partial)
- [Python 数据模型：对象的生命周期和外部资源](https://docs.python.org/3/reference/datamodel.html#objects-values-and-types)
