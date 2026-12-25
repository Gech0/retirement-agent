"""会话存储：四张表、乐观锁、恢复、级联清理、channel 隔离（要点第 9 节）。"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

CST = timezone(timedelta(hours=8))

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation (
  sid TEXT PRIMARY KEY,
  channel TEXT NOT NULL,
  owner_ref TEXT,
  state TEXT NOT NULL DEFAULT 'active',
  revision INTEGER NOT NULL DEFAULT 0,
  expires_at TEXT
);
CREATE TABLE IF NOT EXISTS turn (
  sid TEXT NOT NULL,
  seq INTEGER NOT NULL,
  safe_text TEXT,
  safe_reply TEXT,
  status TEXT NOT NULL,
  snapshot_json TEXT,
  client_req_id TEXT,
  created_at TEXT,
  PRIMARY KEY (sid, seq)
);
CREATE TABLE IF NOT EXISTS fact_state (
  sid TEXT NOT NULL,
  subject TEXT NOT NULL,
  fund TEXT NOT NULL DEFAULT 'self',
  key TEXT NOT NULL,
  value TEXT,
  certainty TEXT,
  source_turn INTEGER,
  PRIMARY KEY (sid, subject, fund, key)
);
CREATE TABLE IF NOT EXISTS evidence_link (
  sid TEXT NOT NULL,
  seq INTEGER NOT NULL,
  claim_id TEXT NOT NULL,
  policy_version TEXT,
  clause_id TEXT,
  PRIMARY KEY (sid, seq, claim_id, clause_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_turn_req ON turn(sid, client_req_id)
  WHERE client_req_id IS NOT NULL;
"""


class Store:
    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- 会话 ----------
    def create_conversation(self, sid: str, channel: str = "contest",
                            ttl_hours: int = 24, owner_ref: str | None = None) -> None:
        now = datetime.now(CST)
        exp = now + timedelta(hours=ttl_hours)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO conversation(sid, channel, owner_ref, state, revision, expires_at)"
                " VALUES (?,?,?,?,?,?)",
                (sid, channel, owner_ref, "active", 0, exp.isoformat()),
            )

    def get_conversation(self, sid: str, channel: str | None = None) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM conversation WHERE sid=?", (sid,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        if d.get("expires_at") and d["expires_at"] <= datetime.now(CST).isoformat():
            self.delete_conversation(sid)
            return None
        if channel is not None and d["channel"] != channel:
            return None
        return d

    def bump_revision(self, sid: str, expected: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE conversation SET revision=revision+1 WHERE sid=? AND revision=?",
                (sid, expected),
            )
            return cur.rowcount > 0

    def touch_expiry(self, sid: str, ttl_hours: int) -> None:
        exp = (datetime.now(CST) + timedelta(hours=ttl_hours)).isoformat()
        with self._lock, self._conn:
            self._conn.execute("UPDATE conversation SET expires_at=? WHERE sid=?", (exp, sid))

    def delete_conversation(self, sid: str) -> bool:
        """级联删除；重复删除返回 False 但对调用方等同成功（幂等）。"""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM evidence_link WHERE sid=?", (sid,))
            self._conn.execute("DELETE FROM fact_state WHERE sid=?", (sid,))
            self._conn.execute("DELETE FROM turn WHERE sid=?", (sid,))
            cur = self._conn.execute("DELETE FROM conversation WHERE sid=?", (sid,))
            return cur.rowcount > 0

    def purge_expired(self) -> int:
        now = datetime.now(CST).isoformat()
        with self._lock:
            rows = self._conn.execute(
                "SELECT sid FROM conversation WHERE expires_at IS NOT NULL AND expires_at < ?",
                (now,),
            ).fetchall()
        n = 0
        for r in rows:
            self.delete_conversation(r["sid"])
            n += 1
        return n

    # ---------- 轮次 ----------
    def next_seq(self, sid: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM turn WHERE sid=?", (sid,)
            ).fetchone()
        return int(row["m"]) + 1

    def find_turn_by_req(self, sid: str, client_req_id: str | None) -> dict | None:
        if not client_req_id:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM turn WHERE sid=? AND client_req_id=?", (sid, client_req_id)
            ).fetchone()
        return dict(row) if row else None

    def begin_turn(self, sid: str, seq: int, safe_text: str,
                   client_req_id: str | None = None) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO turn(sid, seq, safe_text, status, client_req_id, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (sid, seq, safe_text, "generating", client_req_id,
                 datetime.now(CST).isoformat()),
            )

    def finish_turn(self, sid: str, seq: int, *, status: str, safe_reply: str,
                    snapshot_json: dict | None,
                    fact_ops: list[dict] | None,
                    evidence: list[dict] | None,
                    policy_version: str | None,
                    expected_revision: int) -> bool:
        """单事务：turn 完成态 + FactPatch + evidence_link + revision+1。影响 0 行则放弃。"""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE conversation SET revision=revision+1 WHERE sid=? AND revision=?",
                (sid, expected_revision),
            )
            if cur.rowcount == 0:
                return False
            self._conn.execute(
                "UPDATE turn SET status=?, safe_reply=?, snapshot_json=? WHERE sid=? AND seq=?",
                (status, safe_reply, json.dumps(snapshot_json, ensure_ascii=False) if snapshot_json else None,
                 sid, seq),
            )
            for op in fact_ops or []:
                subject = op.get("subject", "self")
                fund = op.get("fund", "self")
                key = op["key"]
                if op.get("op") == "retract":
                    self._conn.execute(
                        "DELETE FROM fact_state WHERE sid=? AND subject=? AND fund=? AND key=?",
                        (sid, subject, fund, key),
                    )
                else:
                    self._conn.execute(
                        "INSERT INTO fact_state(sid, subject, fund, key, value, certainty, source_turn)"
                        " VALUES (?,?,?,?,?,?,?)"
                        " ON CONFLICT(sid, subject, fund, key) DO UPDATE SET"
                        " value=excluded.value, certainty=excluded.certainty, source_turn=excluded.source_turn",
                        (sid, subject, fund, key,
                         json.dumps(op.get("value"), ensure_ascii=False),
                         op.get("certainty", "confirmed"), seq),
                    )
            for ev in evidence or []:
                self._conn.execute(
                    "INSERT OR IGNORE INTO evidence_link(sid, seq, claim_id, policy_version, clause_id)"
                    " VALUES (?,?,?,?,?)",
                    (sid, seq, ev.get("claim_id", "0"), policy_version, ev.get("clause_id")),
                )
            return True

    def mark_turn(self, sid: str, seq: int, status: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE turn SET status=? WHERE sid=? AND seq=? AND status='generating'", (status, sid, seq)
            )

    def get_fact_state(self, sid: str) -> dict[str, dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT subject, fund, key, value, certainty, source_turn FROM fact_state WHERE sid=?",
                (sid,),
            ).fetchall()
        out: dict[str, dict] = {}
        for r in rows:
            try:
                val = json.loads(r["value"]) if r["value"] is not None else None
            except json.JSONDecodeError:
                val = r["value"]
            out[r["key"]] = {"value": val, "certainty": r["certainty"] or "unknown",
                             "source": "fact_state", "subject": r["subject"], "fund": r["fund"]}
        return out

    def clear_fact_keys(self, sid: str, keys: list[str]) -> None:
        if not keys:
            return
        with self._lock, self._conn:
            for k in keys:
                self._conn.execute(
                    "DELETE FROM fact_state WHERE sid=? AND key=?", (sid, k)
                )
            # Historical evidence remains associated with its original completed turn.

    def last_done_turn(self, sid: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM turn WHERE sid=? AND status='done' ORDER BY seq DESC LIMIT 1",
                (sid,),
            ).fetchone()
        return dict(row) if row else None

    def list_turns(self, sid: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM turn WHERE sid=? ORDER BY seq", (sid,)
            ).fetchall()
        return [dict(r) for r in rows]

    def recover_interrupted(self) -> int:
        """进程启动恢复：generating → interrupted，回落到上一个 done。"""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE turn SET status='interrupted' WHERE status='generating'"
            )
            return cur.rowcount
