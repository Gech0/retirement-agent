"""赛题四端点 + SSE（要点第 3/11 节）。"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app.api import guard
from app.config import Settings
from app.dialogue import llm, repeat
from app.pipeline import build_turn_result
from app.router.route import build_scope
from app.stream.sse import DeltaEmitter, Terminator, encode_frame

log = logging.getLogger("api.contest")

PREFIX = "/contest/v1/chat/sessions"
JSON_CT = "application/json; charset=utf-8"
SSE_CT = "text/event-stream; charset=utf-8"


class AppState:
    """进程内装配：快照、规则、存储、并发原语。"""

    def __init__(self) -> None:
        self.settings: Settings | None = None
        self.snapshot = None
        self.rules: dict = {}
        self.store = None
        self.clock = None
        self.locks: dict[str, asyncio.Lock] = {}
        self.registry: dict[str, asyncio.Event] = {}
        self.model_sem: asyncio.Semaphore | None = None
        self.inflight: set[str] = set()

    def lock_for(self, sid: str) -> asyncio.Lock:
        if sid not in self.locks:
            self.locks[sid] = asyncio.Lock()
        return self.locks[sid]

    def event_for(self, sid: str) -> asyncio.Event:
        if sid not in self.registry:
            self.registry[sid] = asyncio.Event()
        return self.registry[sid]


STATE = AppState()
router = APIRouter()


# ---------------------------------------------------------------- 响应工具

def _json(payload: dict, status_code: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status_code, media_type=JSON_CT)


def _ok(data: dict | None = None) -> JSONResponse:
    return _json({"code": 0, "message": "ok", "data": data or {}})


def _err(message: str, biz_code: int = 400, http_status: int = 200) -> JSONResponse:
    """同步业务错误：默认 HTTP 200 + 非零 code；会话不存在按协议用 HTTP 404。"""
    return _json({"code": biz_code, "message": message, "data": {}},
                 status_code=http_status)


def _sse_headers() -> dict:
    return {"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
            "Connection": "keep-alive"}


def _new_trace_id() -> str:
    clock = STATE.clock
    day = clock.now().strftime("%Y%m%d") if clock is not None else time.strftime("%Y%m%d")
    return f"tr-{day}-{uuid.uuid4().hex[:8]}"


# ---------------------------------------------------------------- 思考/工具轨迹

def _thinking_refuse(kind: str | None) -> str:
    return f"安全分流命中（{kind or 'off_topic'}），走固定拒答模板，不检索政策条款。"


def _thinking_answer(status: str, n_refs: int, checks_ok: bool) -> str:
    verdict = {"fit": "符合退休提取条件", "not_fit": "不符合退休提取条件",
               "insufficient": "信息不足暂不判定"}.get(status, "按模板答复")
    tail = "出站校验通过" if checks_ok else "出站校验未通过，已降级为模板答复"
    return f"识别要素并检索政策条款，判定为{verdict}，引用依据 {n_refs} 条，{tail}。"


TOOLS_REFUSE = ["guard_classify"]
TOOLS_REPLAY = ["replay_turn"]


def _tools_for(has_refs: bool, model_used: bool) -> list[str]:
    calls = ["guard_classify", "rule_annotate"]
    if model_used:
        calls.append("llm_extract")
    if has_refs:
        calls.append("search_policy")
    calls += ["rule_decide", "answer_assemble", "verify_checks"]
    return calls


def _final_payload(sid: str, reply: str, thinking: str, tool_calls: list[str],
                   trace_id: str) -> dict:
    return {"sessionId": sid, "reply": reply, "thinking": thinking,
            "toolCalls": list(tool_calls), "traceId": trace_id}


def _biz_code_for(code: str) -> int:
    return {
        "SESSION_NOT_FOUND": 404,
        "EMPTY_TEXT": 400, "TEXT_TOO_LONG": 400, "BAD_JSON": 400,
        "UNKNOWN_FIELD": 400, "MISSING_TEXT": 400, "BAD_PARAM": 400,
        "TOO_MANY_SESSIONS": 429, "INTERNAL": 500,
    }.get(code, 400)


async def _parse_json(request: Request, settings: Settings) -> Any:
    raw = await request.body()
    if len(raw) > settings.MAX_BODY_BYTES:
        raise guard.BadRequest("BAD_JSON", "请求体过大")
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception:
        raise guard.BadRequest("BAD_JSON", "请求体不是合法 JSON")


# ---------------------------------------------------------------- 端点

@router.post(PREFIX)
async def create_session(request: Request) -> JSONResponse:
    st = STATE
    settings = st.settings
    try:
        body = await _parse_json(request, settings)
        if not isinstance(body, dict):
            raise guard.BadRequest("BAD_JSON", "请求体必须是 JSON 对象")
        extra = set(body) - {"title"}
        if extra:
            raise guard.BadRequest("UNKNOWN_FIELD", f"不允许的字段: {sorted(extra)}")
        title = body.get("title")
        if title is not None and (not isinstance(title, str) or len(title) > 100):
            raise guard.BadRequest("BAD_PARAM", "title 必须是不超过 100 字的字符串")
    except guard.BadRequest as e:
        return _err(e.message, biz_code=_biz_code_for(e.code))

    sid = uuid.uuid4().hex
    st.store.create_conversation(sid, channel="contest", ttl_hours=settings.SESSION_TTL_H)
    if title:
        # title 仅登记，不落安全敏感内容
        with st.store._lock, st.store._conn:
            st.store._conn.execute(
                "UPDATE conversation SET owner_ref=? WHERE sid=?", (guard.scrub_for_log(title), sid)
            )
    return _ok({"sessionId": sid})


@router.post(PREFIX + "/{sid}/messages")
async def post_message(sid: str, request: Request):
    st = STATE
    settings = st.settings
    conv = st.store.get_conversation(sid, channel="contest")
    if conv is None:
        return _err("sessionId 不存在", biz_code=404, http_status=404)

    try:
        body = await _parse_json(request, settings)
        body = guard.validate_body(body)
        if "text" not in body:
            raise guard.BadRequest("MISSING_TEXT", "缺少 text 字段")
        client_req_id = body.get("client_req_id")
        if client_req_id is not None and not isinstance(client_req_id, str):
            raise guard.BadRequest("BAD_PARAM", "client_req_id 必须是字符串")
    except guard.BadRequest as e:
        # 流建立前：直接 HTTP 400 + 业务码
        return _json({"code": _biz_code_for(e.code), "message": e.message, "data": {}},
                     status_code=400)

    # 幂等：同 client_req_id 已 done → 直接回放，不重复生成、不新增轮次
    if client_req_id:
        prev = st.store.find_turn_by_req(sid, client_req_id)
        if prev is not None and prev.get("status") == "done":
            reply = prev.get("safe_reply") or ""
            trace_id = _new_trace_id()
            thinking = "同一 client_req_id 的轮次已完成，直接回放原答复，未重新生成。"
            tool_calls = list(TOOLS_REPLAY)

            async def replay_stream():
                term = Terminator()
                yield encode_frame("thinking", thinking)
                for tc in tool_calls:
                    yield encode_frame("tool_call", tc)
                for ch in DeltaEmitter(reply, settings.STREAM_CHUNK_CHARS):
                    yield encode_frame("delta", ch)
                final_frame = term.emit_final(
                    _final_payload(sid, reply, thinking, tool_calls, trace_id))
                if final_frame:
                    yield final_frame

            return StreamingResponse(replay_stream(), media_type=SSE_CT,
                                     headers=_sse_headers())

    seq = 0  # assigned only after acquiring the session lock
    safe_text = ""
    try:
        turn = guard.build_safe_turn(sid, seq, uuid.uuid4().hex, body.get("text"),
                                    max_chars=settings.MAX_INPUT_CHARS)
        safe_text = turn.text
    except guard.BadRequest as e:
        return _json({"code": _biz_code_for(e.code), "message": e.message, "data": {}},
                     status_code=400)

    # 并发：每会话一把锁只护生成；全局在途上限
    if len(st.inflight) >= settings.MODEL_CONCURRENCY * 4:
        return _json({"code": 429, "message": "too many inflight turns", "data": {}},
                     status_code=429)

    async def event_stream():
        term = Terminator()
        t0 = time.monotonic()
        trace_id = _new_trace_id()
        lock = st.lock_for(sid)
        cancel = asyncio.Event()
        st.inflight.add(trace_id)
        turn_written = False
        seq = 0
        try:
            if lock.locked():
                # 同会话已有生成在跑：等待（可被取消）
                try:
                    await asyncio.wait_for(lock.acquire(), timeout=settings.TURN_DEADLINE_S)
                except asyncio.TimeoutError:
                    frame = term.emit_error({"code": 429, "message": "本轮超时，请稍后再试"})
                    if frame:
                        yield frame
                    return
            else:
                await lock.acquire()
            try:
                if cancel.is_set() or await request.is_disconnected():
                    return
                conv_now = st.store.get_conversation(sid, channel="contest")
                if conv_now is None:
                    frame = term.emit_error({"code": 404, "message": "会话已删除"})
                    if frame:
                        yield frame
                    return
                st.registry[sid] = cancel
                seq = st.store.next_seq(sid)
                turn.seq = seq
                if client_req_id:
                    prior = st.store.find_turn_by_req(sid, client_req_id)
                    if prior is not None:
                        if prior.get("status") == "done":
                            replay_reply = prior.get("safe_reply") or ""
                            for ch in DeltaEmitter(replay_reply, settings.STREAM_CHUNK_CHARS):
                                yield encode_frame("delta", ch)
                            yield term.emit_final(_final_payload(sid, replay_reply, "", [], trace_id))
                        else:
                            yield term.emit_error({"code": 409, "message": "该请求尚未成功完成，请使用新的请求编号重试"})
                        return
                st.store.begin_turn(sid, seq, safe_text, client_req_id)
                turn_written = True
                st.store.touch_expiry(sid, settings.SESSION_TTL_H)
                fact_state = st.store.get_fact_state(sid)
                query_date = st.clock.today()

                history = [t for t in st.store.list_turns(sid) if t.get("status") == "done"]

                # 安全分流直接出答复（不调模型、不检索）
                if turn.disposition == "refuse":
                    reply = guard.refuse_reply(turn.refuse_kind)
                    sig_refuse = {"status": "refuse", "kind": turn.refuse_kind or ""}
                    rpt = repeat.count_repeat(history, turn.text, sig_refuse)
                    if rpt > 0:
                        reply = "您又问了一次同样的问题，答复与之前一致：\n" + reply
                    thinking = _thinking_refuse(turn.refuse_kind)
                    tool_calls = list(TOOLS_REFUSE)
                    yield encode_frame("thinking", thinking)
                    for tc in tool_calls:
                        yield encode_frame("tool_call", tc)
                    for ch in DeltaEmitter(reply, settings.STREAM_CHUNK_CHARS):
                        if cancel.is_set() or await request.is_disconnected():
                            return
                        yield encode_frame("delta", ch)
                    if term.done:
                        return
                    committed = st.store.finish_turn(sid, seq, status="done", safe_reply=reply,
                                         snapshot_json={"reply_sections": {"结论": reply},
                                                        "sig": sig_refuse,
                                                        "thinking": thinking,
                                                        "toolCalls": tool_calls,
                                                        "traceId": trace_id},
                                         fact_ops=[], evidence=[],
                                         policy_version=st.snapshot.version,
                                         expected_revision=conv_now["revision"])
                    if not committed:
                        yield term.emit_error({"code": 409, "message": "会话状态已变化，请重试"})
                        return
                    final_frame = term.emit_final(
                        _final_payload(sid, reply, thinking, tool_calls, trace_id))
                    if final_frame:
                        yield final_frame
                    return

                # 理解：模型抽取（可关；超时 min(timeout,3s) 退回规则）
                model_patch = None
                model_used = False
                if settings.MODEL_ENABLED:
                    try:
                        out = await asyncio.wait_for(
                            llm.extract(settings, turn, st.model_sem),
                            timeout=min(settings.MODEL_TIMEOUT_S, 3.0),
                        )
                        model_patch = out.patch
                        model_used = model_patch is not None
                    except asyncio.TimeoutError:
                        log.info("llm_extract_timeout sid=%s", sid)
                        model_patch = None

                if cancel.is_set():
                    st.store.mark_turn(sid, seq, "aborted")
                    frame = term.emit_error({"code": 499, "message": "已中止"})
                    if frame:
                        yield frame
                    return

                result = build_turn_result(
                    turn, snapshot=st.snapshot, rules=st.rules,
                    fact_state=fact_state, settings=settings,
                    query_date=query_date, model_patch=model_patch,
                    history=history,
                )

                # 首事件/单轮时限检查
                if time.monotonic() - t0 > settings.FIRST_EVENT_DEADLINE_S:
                    yield term.emit_error({"code": 504, "message": "响应超时，请重试"})
                    return

                reply = result.reply
                # 敏感信息再检（答复不含原文）
                reply, _ = guard.mask_text(reply)

                status_val = (result.decision.status if result.decision is not None
                              else result.status)
                thinking = _thinking_answer(
                    status_val, len(result.references or []),
                    bool((result.checks or {}).get("ok")))
                tool_calls = _tools_for(bool(result.references), model_used)

                yield encode_frame("thinking", thinking)
                for tc in tool_calls:
                    yield encode_frame("tool_call", tc)

                for ch in DeltaEmitter(reply, settings.STREAM_CHUNK_CHARS):
                    if cancel.is_set():
                        st.store.mark_turn(sid, seq, "aborted")
                        frame = term.emit_error({"code": 499, "message": "已中止"})
                        if frame:
                            yield frame
                        return
                    if await request.is_disconnected():
                        # 断连：不写半成品 turn，释放锁
                        st.store.mark_turn(sid, seq, "interrupted")
                        return
                    if time.monotonic() - t0 > settings.TURN_DEADLINE_S:
                        yield term.emit_error({"code": 504, "message": "本轮超时，请重试"})
                        return
                    yield encode_frame("delta", ch)

                if cancel.is_set():
                    st.store.mark_turn(sid, seq, "aborted")
                    frame = term.emit_error({"code": 499, "message": "已中止"})
                    if frame:
                        yield frame
                    return

                # 单事务提交：写 turn + 应用 FactPatch + evidence_link + revision+1
                patch = result.patch
                ops = []
                if patch is not None:
                    for op in patch.ops:
                        ops.append({"op": op.op, "subject": op.subject, "fund": op.fund,
                                    "key": op.key, "value": op.value,
                                    "certainty": op.certainty})
                evidence_rows = [{"claim_id": str(i), "clause_id": cid}
                                 for i, cid in enumerate(result.references)]
                committed = st.store.finish_turn(
                    sid, seq, status="done", safe_reply=reply,
                    snapshot_json={"reply_sections": result.reply_sections,
                                   "checks": result.checks,
                                   "sig": result.sig,
                                   "decision": result.decision.model_dump() if result.decision else None,
                                   "thinking": thinking,
                                   "toolCalls": tool_calls,
                                   "traceId": trace_id},
                    fact_ops=ops, evidence=evidence_rows,
                    policy_version=st.snapshot.version,
                    expected_revision=conv_now["revision"],
                )
                if not committed:
                    st.store.mark_turn(sid, seq, "failed")
                    frame = term.emit_error({"code": 409, "message": "会话状态已变化，请重试"})
                    if frame:
                        yield frame
                    return

                final_frame = term.emit_final(
                    _final_payload(sid, reply, thinking, tool_calls, trace_id))
                if final_frame:
                    yield final_frame
            finally:
                try:
                    lock.release()
                except RuntimeError:
                    pass
        except Exception as e:  # noqa: BLE001
            log.exception("turn_failed sid=%s err=%s", sid, type(e).__name__)
            frame = term.emit_error({"code": 500, "message": "服务处理异常，请稍后再试"})
            if frame:
                yield frame
        finally:
            st.inflight.discard(trace_id)
            if st.registry.get(sid) is cancel:
                st.registry.pop(sid, None)
            if turn_written:
                try:
                    st.store.mark_turn(sid, seq, "failed")
                except Exception:
                    pass

    return StreamingResponse(event_stream(), media_type=SSE_CT, headers=_sse_headers())


@router.post(PREFIX + "/{sid}/abort")
async def abort(sid: str, request: Request) -> JSONResponse:
    """abort 走独立控制路径，不等生成锁；会话不作废。"""
    st = STATE
    conv = st.store.get_conversation(sid, channel="contest")
    if conv is None:
        return _err("sessionId 不存在", biz_code=404, http_status=404)
    ev = st.registry.get(sid)
    if ev:
        ev.set()
    # 即使没有在途生成也返回成功（幂等）
    return _ok({})


@router.delete(PREFIX + "/{sid}")
async def delete_session(sid: str) -> JSONResponse:
    """DELETE 幂等：不存在也返回成功。"""
    st = STATE
    st.store.delete_conversation(sid)
    ev = st.registry.pop(sid, None)
    if ev:
        ev.set()
    st.locks.pop(sid, None)
    return _ok({})
