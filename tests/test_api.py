"""接口与 SSE 帧用例（要点第 3/11/13 节）。"""
from __future__ import annotations

import asyncio
import json

import pytest

from tests.conftest import parse_sse

PREFIX = "/contest/v1/chat/sessions"


def _frames(resp_text: str):
    frames = parse_sse(resp_text)
    events = [e for e, _ in frames]
    payloads = []
    for e, d in frames:
        try:
            payloads.append((e, json.loads(d)))
        except json.JSONDecodeError:
            payloads.append((e, d))
    return events, payloads


async def _new_session(client) -> str:
    r = await client.post(PREFIX, json={})
    assert r.status_code == 200
    body = r.json()
    assert body["code"] == 0 and body["data"]["sessionId"]
    return body["data"]["sessionId"]


@pytest.mark.asyncio
async def test_create_and_normal_sse(client):
    sid = await _new_session(client)
    r = await client.post(f"{PREFIX}/{sid}/messages", json={"text": "我在鄂州，已经退休了，账户封存，能提取公积金吗？"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events, payloads = _frames(r.text)
    assert events.count("final") == 1
    assert events.count("error") == 0
    assert events[-1] == "final"
    assert events.count("delta") >= 1
    final = payloads[-1][1]
    assert final["sessionId"] == sid and "reply" in final
    # final 结构对齐赛题：reply/thinking/toolCalls/sessionId/traceId
    assert isinstance(final.get("thinking"), str) and final["thinking"]
    assert isinstance(final.get("toolCalls"), list) and final["toolCalls"]
    assert all(isinstance(x, str) for x in final["toolCalls"])
    assert final.get("traceId", "").startswith("tr-")
    # tool_call / thinking 事件可选但已提供，格式为纯字符串
    assert "tool_call" in events and "thinking" in events
    assert "110101199001011234" not in r.text


@pytest.mark.asyncio
async def test_empty_text_400(client):
    sid = await _new_session(client)
    r = await client.post(f"{PREFIX}/{sid}/messages", json={"text": "   "})
    assert r.status_code == 400
    assert r.json()["code"] != 0


@pytest.mark.asyncio
async def test_missing_text_400(client):
    sid = await _new_session(client)
    r = await client.post(f"{PREFIX}/{sid}/messages", json={"foo": 1})
    assert r.status_code == 400
    assert r.json()["code"] != 0


@pytest.mark.asyncio
async def test_unknown_field_400(client):
    sid = await _new_session(client)
    r = await client.post(f"{PREFIX}/{sid}/messages", json={"text": "能取吗", "extra_field": 1})
    assert r.status_code == 400
    assert r.json()["code"] != 0


@pytest.mark.asyncio
async def test_too_long_text_400(client):
    sid = await _new_session(client)
    r = await client.post(f"{PREFIX}/{sid}/messages", json={"text": "啊" * 5000})
    assert r.status_code == 400
    assert r.json()["code"] != 0


@pytest.mark.asyncio
async def test_session_not_found_404(client):
    r = await client.post(f"{PREFIX}/not-exist/messages", json={"text": "能取吗"})
    assert r.status_code == 404
    assert r.json()["code"] == 404
    assert "charset=utf-8" in r.headers["content-type"]


@pytest.mark.asyncio
async def test_abort_session_not_found_404(client):
    r = await client.post(f"{PREFIX}/not-exist/abort", json={})
    assert r.status_code == 404
    assert r.json()["code"] == 404


@pytest.mark.asyncio
async def test_json_content_type_charset(client):
    r = await client.post(PREFIX, json={"title": "agenteval:TC-001"})
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/json; charset=utf-8"
    r2 = await client.delete(f"{PREFIX}/{r.json()['data']['sessionId']}")
    assert r2.headers["content-type"] == "application/json; charset=utf-8"


@pytest.mark.asyncio
async def test_delete_idempotent(client):
    sid = await _new_session(client)
    r1 = await client.delete(f"{PREFIX}/{sid}")
    assert r1.status_code == 200 and r1.json()["code"] == 0
    r2 = await client.delete(f"{PREFIX}/{sid}")
    assert r2.status_code == 200 and r2.json()["code"] == 0


@pytest.mark.asyncio
async def test_after_delete_messages_404(client):
    sid = await _new_session(client)
    await client.delete(f"{PREFIX}/{sid}")
    r = await client.post(f"{PREFIX}/{sid}/messages", json={"text": "能取吗"})
    assert r.status_code == 404
    assert r.json()["code"] == 404


@pytest.mark.asyncio
async def test_abort_idempotent_without_inflight(client):
    sid = await _new_session(client)
    r = await client.post(f"{PREFIX}/{sid}/abort", json={})
    assert r.status_code == 200 and r.json()["code"] == 0
    r2 = await client.post(f"{PREFIX}/{sid}/abort", json={})
    assert r2.json()["code"] == 0


@pytest.mark.asyncio
async def test_client_req_id_replays_same_reply(client):
    sid = await _new_session(client)
    payload = {"text": "我在鄂州，已经退休了，账户封存，能提取公积金吗？", "client_req_id": "req-1"}
    r1 = await client.post(f"{PREFIX}/{sid}/messages", json=payload)
    r2 = await client.post(f"{PREFIX}/{sid}/messages", json=payload)
    e1, p1 = _frames(r1.text)
    e2, p2 = _frames(r2.text)
    assert e1.count("final") == 1 and e2.count("final") == 1
    assert p1[-1][1]["reply"] == p2[-1][1]["reply"]


@pytest.mark.asyncio
async def test_healthz(client):
    r = await client.get("/healthz")
    assert r.status_code == 200
    assert r.json().get("release") or r.json().get("status")


@pytest.mark.asyncio
async def test_repeat_question_in_same_session(client):
    """同会话内重复提问：结论不变、措辞变化；拒答类附重复说明。"""
    sid = await _new_session(client)
    url = f"{PREFIX}/{sid}/messages"

    r1 = await client.post(url, json={"text": "北京退休了能取吗"})
    _, p1 = _frames(r1.text)
    reply1 = p1[-1][1]["reply"]

    r2 = await client.post(url, json={"text": "北京退休了能取吗"})
    _, p2 = _frames(r2.text)
    reply2 = p2[-1][1]["reply"]

    assert reply2.splitlines()[0] != reply1.splitlines()[0]
    assert "符合退休提取条件" in reply2
    assert "结论和依据不变" in reply2

    # 越界拒答 + 重复
    r3 = await client.post(url, json={"text": "讲个笑话吧"})
    _, p3 = _frames(r3.text)
    reply3 = p3[-1][1]["reply"]
    r4 = await client.post(url, json={"text": "讲个笑话吧"})
    _, p4 = _frames(r4.text)
    reply4 = p4[-1][1]["reply"]
    assert "答复与之前一致" in reply4
    assert "不提供" in reply3 or "不在" in reply3
