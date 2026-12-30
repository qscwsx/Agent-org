"""同一运行域的组件唯一性、目录发布与在途登记。"""
from collections import Counter
from threading import RLock


class CapabilityDomain:
    """一套公共目录对应一个域。不同域不共享角色或调用计数。

    例如 domain = CapabilityDomain()，同一角色第二次 claim 时拒绝构造。
    域的寿命与公共目录相同，关闭后重新启动须建立新域。
    """

    def __init__(self) -> None:
        self.lock: RLock = RLock()
        self._roles: set[str] = set()
        self.inflight: Counter[str] = Counter()

    def claim(self, role: str) -> None:
        """原子占用必填的角色名 role。例如 claim('skills')，重复时抛出 ValueError。"""
        with self.lock:
            if role in self._roles:
                raise ValueError('DUPLICATE_CAPABILITY_COMPONENT: ' + role)
            self._roles.add(role)
