'''定义协调助手的启动与停止边界，业务路由和模型回合留给后续实现。'''


class Router:
    '''宿主拥有的协调助手。例如 router = Router()，router.start()，退出时 router.close()。'''

    def __init__(self) -> None:
        '''构造尚未启动的 Router。例如 Router().running 为 False。'''
        self.running: bool = False

    def start(self) -> None:
        '''在宿主的共享服务就绪后启动。例如 router.start() 后 running 为 True。'''
        self.running = True

    def close(self) -> None:
        '''在宿主回收各个 Worker 前停止接收工作。例如 router.close() 后 running 为 False。'''
        self.running = False
