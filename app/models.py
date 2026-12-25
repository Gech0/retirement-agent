"""核心对象（Pydantic v2），对应要点第 2 节。"""
from __future__ import annotations

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Certainty = Literal["confirmed", "hint", "unknown", "pending"]
Op = Literal["add", "correct", "infer", "retract"]
Disposition = Literal["answer", "partial", "refuse"]
DecisionStatus = Literal["fit", "not_fit", "insufficient"]
Level = Literal["国家", "省", "市"]
Channel = Literal["online", "offline", "cross_province"]

LEVEL_RANK = {"市": 3, "省": 2, "国家": 1}


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MaskedSpan(StrictModel):
    type: str
    span: tuple[int, int]


class SafeTurn(StrictModel):
    sid: str
    seq: int
    request_id: str
    text: str
    masked: list[MaskedSpan] = Field(default_factory=list)
    risk: bool = False
    risk_kind: str | None = None
    disposition: Disposition = "answer"
    refuse_kind: str | None = None
    refuse_parts: list[str] = Field(default_factory=list)
    segments: list[str] = Field(default_factory=list)


class FactOp(StrictModel):
    op: Op
    subject: str = "self"
    fund: str = "self"
    key: str
    value: Any = None
    certainty: Certainty = "confirmed"
    span: str | None = None
    source: str = "rule"


class FactPatch(StrictModel):
    ops: list[FactOp] = Field(default_factory=list)


class Scope(StrictModel):
    subject: str = "self"
    fund_city: str | None = None
    query_date: date
    business: str = "retire_withdraw"
    question_type: str = "general"
    dual_city: bool = False
    clarify: list[str] = Field(default_factory=list)
    hints: dict[str, Any] = Field(default_factory=dict)
    city_known: bool = True


class Clause(StrictModel):
    clause_id: str
    version: str
    level: Level
    city: str | None = None
    eff_from: date | None = None
    eff_to: date | str | None = None   # None=持续有效，"unknown"=未知
    text: str
    heading_path: list[str] = Field(default_factory=list)
    exceptions: list[str] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list)
    source_urls: list[str] = Field(default_factory=list)
    title: str = ""
    clause_no: str = ""


class EvidenceSet(StrictModel):
    clauses: list[Clause] = Field(default_factory=list)
    must_clauses: list[Clause] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    conflicts: list[dict] = Field(default_factory=list)
    dropped: list[dict] = Field(default_factory=list)


class Reason(StrictModel):
    code: str
    text: str
    source_ids: list[str] = Field(default_factory=list)


class PathInfo(StrictModel):
    channel: Channel
    applies_when: str = ""
    materials: list[str] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)
    timeline: str = "以受理中心告知为准"
    after_close_note: str = ""


class Decision(StrictModel):
    status: DecisionStatus
    reasons: list[Reason] = Field(default_factory=list)
    missing_facts: list[str] = Field(default_factory=list)
    next_steps: list[PathInfo] = Field(default_factory=list)
    allowed_numbers: list[str] = Field(default_factory=list)
    template_id: str = "default"
    rule_id: str | None = None
    conflicts: list[dict] = Field(default_factory=list)
    no_public_rule: bool = False
    city_unknown: bool = False


class AnswerSections(StrictModel):
    conclusion: str = ""
    basis: str = ""
    next_steps: str = ""
    pending: str = ""


class AnswerPlan(StrictModel):
    sections: dict[str, str] = Field(default_factory=dict)
    text: str = ""
    checks: dict[str, Any] = Field(default_factory=dict)


class DeltaEvent(StrictModel):
    type: Literal["delta"] = "delta"
    text: str


class FinalEvent(StrictModel):
    type: Literal["final"] = "final"
    sessionId: str


class ErrorEvent(StrictModel):
    type: Literal["error"] = "error"
    code: str
    message: str
