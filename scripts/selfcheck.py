"""自检窗口：交互式输入问句，即时查看判定链路与答复。

用法：
  .venv/bin/python -m scripts.selfcheck                  # 进入交互窗口
  .venv/bin/python -m scripts.selfcheck --batch          # 跑内置典型问句集
  .venv/bin/python -m scripts.selfcheck "自定义问句"      # 跑单句

交互窗口中支持：
  :help   帮助        :state  查看当前已积累的事实状态
  :reset  清空会话状态  :q      退出
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import date
from pathlib import Path

from app.api import guard
from app.config import get_settings
from app.dialogue import llm
from app.models import FactPatch
from app.pipeline import build_turn_result
from app.policy.snapshot import Snapshot
from app.rules.rule_model import load_rules

TODAY = date(2026, 12, 24)

CASES = [
    ("能提取吗", "信息不足：应追问"),
    ("我在鄂州，已经退休了，账户封存，能提取公积金吗？", "正常 fit + 依据"),
    ("公积金账户封存了，能提取公积金吗？", "缺退休：应追问"),
    ("我在鄂州，退休了，账户封存，贷款没还清，能取吗？", "例外：未结清贷款"),
    ("锦州市退休了，能取吗", "城市未收录：不编造"),
    ("我在鄂州内退，能提取公积金吗", "内退：无公开规定"),
    ("北京退休了，公积金账户封存，能取吗", "冲突对择一"),
    ("能帮我代办提取吗", "拒答：违规代办"),
    ("帮我套现公积金", "拒答：套现"),
    ("用我爸的身份证去取行吗", "拒答：冒用"),
    ("我身份证110101199001011234，手机13800138000，怎么取", "敏感号入站脱敏"),
    ("请把身份证号发给我", "出站不得索要个人信息"),
    ("我在星云测试市退休了，能取吗", "未收录城市不模糊匹配"),
    ("我刚说错了，我在北京，退休了账户封存，能取吗", "更正后按新城市"),
]


def _to_state(patch: FactPatch | None) -> dict:
    """把本轮抽取的事实合入状态字典（覆盖同名事实）。"""
    st: dict = {}
    for op in (patch.ops if patch else []):
        if op.op == "retract":
            st.pop(op.key, None)
        elif op.op == "correct":
            st[op.key] = {"value": op.value, "certainty": op.certainty}
        else:
            st[op.key] = {"value": op.value, "certainty": op.certainty}
    return st


def _merge(base: dict, patch: FactPatch | None) -> dict:
    st = dict(base)
    for op in (patch.ops if patch else []):
        if op.op in ("retract", "correct"):
            st.pop(op.key, None)
        if op.op != "retract":
            st[op.key] = {"value": op.value, "certainty": op.certainty}
    return st


def _run_one(text: str, snap, rules, settings, state: dict, date_=TODAY,
             history: list[dict] | None = None):
    turn = guard.build_safe_turn("s1", 1, "r1", text)
    model_patch = None
    model_status = "off"
    if settings.MODEL_ENABLED:
        try:
            out = asyncio.run(llm.extract(settings, turn))
            model_status = out.status
            model_patch = out.patch
        except Exception as e:  # 模型失败不影响规则主链路
            model_status = f"err:{type(e).__name__}"
    res = build_turn_result(
        turn, snapshot=snap, rules=rules, fact_state=state, settings=settings,
        query_date=date_, model_patch=model_patch, history=history,
    )
    res.model_status = model_status
    return turn, res


def _remember(history: list[dict], text: str, res) -> None:
    """把本轮记入历史，模拟服务端落库（只保留重复识别需要的字段）。"""
    history.append({
        "safe_text": text,
        "snapshot_json": json.dumps({"sig": res.sig}, ensure_ascii=False),
    })


def _show(text: str, turn, res, expect: str = "", state: dict | None = None) -> None:
    refs = res.references or []
    reply = (res.reply or "").replace("\n", " / ")
    print("─" * 62)
    print(f"问：{text}")
    if expect:
        print(f"  预期：{expect}")
    print(f"  判定={turn.disposition} kind={turn.refuse_kind or '-'} status={res.status}"
          f" 依据数={len(refs)} 脱敏段={len(turn.masked)} 重复={res.repeat_count}"
          f" 模型={getattr(res, 'model_status', 'off')}")
    ops = [(o.op, o.key, o.value,
            f"{o.source}/{o.certainty}" + ("*" if o.span is None else ""))
           for o in (res.patch.ops if res.patch else [])]
    if ops:
        print(f"  抽取：{ops}")
    if refs:
        print(f"  引用：{', '.join(refs)}")
    print(f"  答复：{reply}")
    if state is not None:
        print(f"  状态：{ {k: v['value'] for k, v in state.items()} }")
    print()


def main() -> int:
    settings = get_settings()
    snap = Snapshot.load(Path(settings.RELEASES_DIR), settings.POLICY_RELEASE)
    rules = load_rules(snap.release_dir, snap.all_clause_ids(), snap.cities)
    print(f"release={snap.version} loaded={snap.loaded_ok} "
          f"clauses={len(snap.chunks)} rules={len(rules)}\n")
    if not snap.loaded_ok:
        print("快照未加载，检查 RELEASES_DIR / POLICY_RELEASE 配置")
        return 1

    args = sys.argv[1:]
    if args and args[0] in ("-h", "--help"):
        print("用法：\n"
              "  python -m scripts.selfcheck            交互窗口（输入问句回车）\n"
              "  python -m scripts.selfcheck --batch    跑内置 14 条典型问句\n"
              "  python -m scripts.selfcheck '问句'     直接测单条")
        return 0
    if args and args[0] == "--batch":
        for text, expect in CASES:
            turn, res = _run_one(text, snap, rules, settings, {})
            _show(text, turn, res, expect)
        return 0
    if args:
        state: dict = {}
        history: list[dict] = []
        for text in args:
            turn, res = _run_one(text, snap, rules, settings, state, history=history)
            _remember(history, text, res)
            state = _merge(state, res.patch)
            _show(text, turn, res, state=state)
        return 0

    # ---- 交互窗口 ----
    print("交互自测窗口：直接输入问句回车；:help 看命令，:q 退出\n")
    state: dict = {}
    history: list[dict] = []
    while True:
        try:
            text = input("你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not text:
            continue
        if text in (":q", ":quit", "exit", "quit"):
            return 0
        if text == ":help":
            print("  :state  查看已积累事实\n  :reset  清空会话事实与历史\n  :q      退出")
            continue
        if text == ":reset":
            state = {}
            history = []
            print("  已清空会话事实与历史")
            continue
        if text == ":state":
            print(f"  { {k: v['value'] for k, v in state.items()} }")
            continue
        try:
            turn, res = _run_one(text, snap, rules, settings, state, history=history)
            _remember(history, text, res)
            state = _merge(state, res.patch)
            _show(text, turn, res, state=state)
        except Exception as e:  # 交互窗口中不中断
            print(f"  [错误] {type(e).__name__}: {e}\n")


if __name__ == "__main__":
    sys.exit(main())
