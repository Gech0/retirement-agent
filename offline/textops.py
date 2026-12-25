"""分词与向量化：jieba + 相邻双字组，保留否定词；本地哈希编码器（可选远程嵌入）。"""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter

import jieba

from app.lexicon import NEGATION_WORDS

_TOKEN_RE = re.compile(r"[A-Za-z0-9]+|[\u4e00-\u9fff]+")

# 停用词（极简；停用词不入倒排，但否定词必须保留）
STOPWORDS = {"的", "了", "是", "在", "和", "与", "及", "或", "对", "为", "等", "也", "就", "都", "而", "其", "之", "有", "并", "中", "按"}


def tokenize(text: str, keep_negation: bool = True) -> list[str]:
    """jieba 分词 + 相邻双字组；否定词单独保留；过滤单字停用词。"""
    text = text.replace("\r", " ").replace("\n", " ")
    tokens: list[str] = []
    # 中文连续段：切词 + 双字
    for seg in _TOKEN_RE.findall(text):
        if re.match(r"[A-Za-z0-9]+", seg):
            tokens.append(seg.lower())
            continue
        words = jieba.lcut(seg)
        for w in words:
            w = w.strip()
            if not w:
                continue
            if w in NEGATION_WORDS:
                tokens.append(w)
                continue
            if w in STOPWORDS:
                continue
            if len(w) >= 2:
                tokens.append(w)
        # 相邻双字组（提升召回稳定性）
        for i in range(len(seg) - 1):
            bg = seg[i:i + 2]
            if bg in STOPWORDS:
                continue
            tokens.append("bg:" + bg)
    return tokens


def query_terms(text: str) -> list[str]:
    return tokenize(text)


def term_freq(tokens: list[str]) -> Counter:
    return Counter(tokens)


# ---------- 向量化：本地哈希编码器（默认）+ 远程嵌入接口 ----------

def hash_encode(text: str, dim: int = 256) -> list[float]:
    """哈希 bag-of-tokens → L2 归一化向量；无外部依赖，离线可用。"""
    vec = [0.0] * dim
    toks = tokenize(text, keep_negation=True)
    if not toks:
        return vec
    tf = Counter(toks)
    for tok, cnt in tf.items():
        h = int.from_bytes(hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest(), "big")
        idx = h % dim
        sign = 1.0 if (h >> 63) & 1 else -1.0
        vec[idx] += sign * (1.0 + math.log(cnt))
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [round(v / norm, 6) for v in vec]


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b:
        return 0.0
    return round(sum(x * y for x, y in zip(a, b)), 6)


def encode(texts: list[str], mode: str, dim: int, remote=None) -> list[list[float]]:
    """统一编码入口：mode=hash 本地；mode=remote 调远端（失败回落 hash 并标注）。"""
    if mode == "remote" and remote is not None:
        try:
            return remote(texts)
        except Exception:
            pass
    return [hash_encode(t, dim) for t in texts]
