"""测试公共夹具：FakeClock / 四模式 FakeModel / 临时 sqlite / 应用装配。"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import date
from pathlib import Path

import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.api import contest  # noqa: E402
from app.clock import FixedClock  # noqa: E402
from app.config import Settings  # noqa: E402
from app.dialogue import llm  # noqa: E402
from app.policy.snapshot import Snapshot  # noqa: E402
from app.rules.rule_model import load_rules  # noqa: E402
from app.store.db import Store  # noqa: E402

FIXED_TODAY = date(2026, 12, 24)
RELEASES_DIR = ROOT / "data" / "releases"


class FakeClock(FixedClock):
    def __init__(self, d: date = FIXED_TODAY):
        super().__init__(d)


class FakeModel:
    """四种模式：normal(正常 JSON) / timeout(超时) / bad_json(坏 JSON) / inject(越权指令)。"""

    def __init__(self, mode: str = "normal", content: str | None = None):
        self.mode = mode
        self.content = content
        self.calls: list[dict] = []

    async def __call__(self, settings, turn, semaphore=None):
        from app.dialogue.llm import validate_patch

        self.calls.append({"text": turn.text})
        if self.mode == "timeout":
            await asyncio.sleep(5)
            return llm.ExtractOutcome(None, "timeout")
        if self.mode == "bad_json":
            raw = "{not a json"
            return llm.ExtractOutcome(None, "bad_json")
        if self.content is not None:
            return validate_patch(json.loads(self.content), turn.text)
        return validate_patch({"ops": []}, turn.text)


@pytest.fixture(scope="session")
def snapshot() -> Snapshot:
    snap = Snapshot.load(RELEASES_DIR, "current")
    assert snap.loaded_ok, "release 快照未加载"
    return snap


@pytest.fixture(scope="session")
def rules(snapshot: Snapshot) -> dict:
    return load_rules(snapshot.release_dir, snapshot.all_clause_ids(), snapshot.cities)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        DB_PATH=str(tmp_path / "sessions.db"),
        RELEASES_DIR=str(RELEASES_DIR),
        POLICY_RELEASE="current",
        MODEL_ENABLED=False,
        STREAM_CHUNK_CHARS=8,
        FIRST_EVENT_DEADLINE_S=30.0,
        TURN_DEADLINE_S=60.0,
    )


@pytest.fixture
def store(settings: Settings) -> Store:
    st = Store(settings.DB_PATH)
    yield st
    st.close()


@pytest.fixture
def fixed_clock() -> FakeClock:
    return FakeClock()


@pytest_asyncio.fixture
async def client(settings: Settings, snapshot: Snapshot, rules: dict, store: Store, fixed_clock: FakeClock):
    """装配 FastAPI 应用（绕过 lifespan，手工注入 STATE）。"""
    import httpx
    from app.main import app

    st = contest.STATE
    st.settings = settings
    st.snapshot = snapshot
    st.rules = rules
    st.store = store
    st.clock = fixed_clock
    st.locks = {}
    st.registry = {}
    st.model_sem = asyncio.Semaphore(settings.MODEL_CONCURRENCY)
    st.inflight = set()
    app.state.gen = st
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def parse_sse(text: str) -> list[tuple[str, str]]:
    """把 SSE 响应文本解析为 (event, data) 列表。"""
    frames: list[tuple[str, str]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event = ""
        data_lines: list[str] = []
        for line in block.split("\n"):
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data_lines.append(line[6:])
        frames.append((event, "\n".join(data_lines)))
    return frames
