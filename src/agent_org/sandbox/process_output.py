'''保存两路文本的有界历史，用稳定字符游标报告输出页和已缺失区间。'''

from collections import deque
from dataclasses import dataclass


@dataclass(slots=True)
class _Chunk:
    '''记录同一流的一段文本和全局起点，示例 _Chunk(0, 'stdout', '报价')。'''

    start: int
    stream: str
    text: str


class OutputBuffer:
    '''以全局字符偏移分页并保留各流名称。示例 buf = OutputBuffer(100, 20)，
    buf.append('stdout', '报价') 后 buf.page(0)['next_cursor'] 为 2。
    调用方用作业状态锁保护追加与查询。
    '''

    def __init__(self, capacity: int, page_size: int) -> None:
        '''设置保留字符数与单页字符数，示例 OutputBuffer(100, 20)。'''
        if capacity < 1 or page_size < 1:
            raise ValueError('输出预算应为正数')
        self.capacity: int = capacity
        self.page_size: int = page_size
        self.end: int = 0
        self.chunks: deque[_Chunk] = deque()

    def append(self, stream: str, text: str) -> None:
        '''追加已解码的一段输出，示例 buf.append('stderr', '提示')。'''
        if not text:
            return
        self.chunks.append(_Chunk(self.end, stream, text))
        self.end += len(text)
        floor = max(0, self.end - self.capacity)
        while self.chunks and self.chunks[0].start < floor:
            chunk = self.chunks[0]
            skip = floor - chunk.start
            if skip < len(chunk.text):
                chunk.text = chunk.text[skip:]
                chunk.start = floor
                break
            self.chunks.popleft()

    def page(self, cursor: int) -> dict[str, object]:
        '''按两个流共同的字符位置分页，示例 buf.page(0)['stdout']。

        报告半开区间；请求起点已被淘汰时，保留真实缺口，后续页沿用原编号。
        '''
        if type(cursor) is not int or not 0 <= cursor <= self.end:
            raise ValueError('INVALID_OUTPUT_CURSOR')
        earliest = self.chunks[0].start if self.chunks else self.end
        start = max(cursor, earliest)
        stop = min(self.end, start + self.page_size)
        outputs: dict[str, list[str]] = {'stdout': [], 'stderr': []}
        for chunk in self.chunks:
            if chunk.start >= stop:
                break
            first = max(0, start - chunk.start)
            last = stop - chunk.start
            if first < len(chunk.text):
                outputs[chunk.stream].append(chunk.text[first:last])
        return {
            'stdout': ''.join(outputs['stdout']), 'stderr': ''.join(outputs['stderr']),
            'earliest_cursor': earliest, 'start_cursor': start, 'next_cursor': stop,
            'output_cursor': self.end, 'has_more': stop < self.end,
            'output_truncated': cursor < earliest,
            'missing_range': [cursor, earliest] if cursor < earliest else None,
        }
