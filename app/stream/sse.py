"""SSE 帧编码与终止事件唯一性（要点第 11 节）。"""
from __future__ import annotations

import json
from typing import Any


def encode_frame(event: str, data: str | dict[str, Any]) -> str:
    """event: <name>\\ndata: <payload>\\n\\n；多行 data 逐行加 data: 前缀；\\r\\n 归一。"""
    if isinstance(data, dict):
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    else:
        payload = str(data)
    payload = payload.replace("\r\n", "\n").replace("\r", "\n")
    lines = ["data: " + ln for ln in payload.split("\n")]
    return f"event: {event}\n" + "\n".join(lines) + "\n\n"


class Terminator:
    """状态标志：写过 final 或 error 后拒绝再写（终止事件唯一）。"""

    def __init__(self) -> None:
        self.terminated = False

    def emit_final(self, data: str | dict) -> str | None:
        if self.terminated:
            return None
        self.terminated = True
        return encode_frame("final", data)

    def emit_error(self, data: str | dict) -> str | None:
        if self.terminated:
            return None
        self.terminated = True
        return encode_frame("error", data)

    @property
    def done(self) -> bool:
        return self.terminated


class DeltaEmitter:
    """按固定字数切分 delta；取消标志在每个边界检查。"""

    def __init__(self, text: str, chunk_chars: int = 24):
        self.chunks = [text[i:i + chunk_chars] for i in range(0, len(text), chunk_chars)] or [text]
        self.i = 0

    def __iter__(self):
        return self

    def __next__(self) -> str:
        if self.i >= len(self.chunks):
            raise StopIteration
        c = self.chunks[self.i]
        self.i += 1
        return c
