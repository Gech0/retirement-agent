"""离线管道公共工具：md5、编码探测、jsonl、路径安全、版本号。"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Iterable

SCRIPT_VERSION = "1.0"
MAX_FILE_BYTES = 5 * 1024 * 1024  # 单文件 5MB 上限，异常体积直接隔离
ENCODINGS = ("utf-8-sig", "utf-8", "gb18030", "gbk")


def md5_bytes(b: bytes) -> str:
    return hashlib.md5(b).hexdigest()


def md5_text(s: str) -> str:
    return md5_bytes(s.encode("utf-8"))


def md5_file(p: Path) -> str:
    h = hashlib.md5()
    with p.open("rb") as f:
        for blk in iter(lambda: f.read(65536), b""):
            h.update(blk)
    return h.hexdigest()


def compute_version(files_md5: str) -> str:
    """版本号 = 输入 files.jsonl 的 md5 + 构建脚本版本（构建时间不入版本号）。"""
    return f"{files_md5[:10]}-v{SCRIPT_VERSION}"


def write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")


def read_jsonl(path: Path) -> list[dict]:
    out: list[dict] = []
    with Path(path).open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def detect_decode(raw: bytes) -> tuple[str | None, str | None]:
    """依次试编码；解码失败返回 (None, error)。"""
    for enc in ENCODINGS:
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return None, "undecodable"


def safe_rel(root: Path, p: Path) -> str | None:
    """相对路径安全检查：拒绝 ..、符号链接跳出根目录。"""
    root = root.resolve()
    try:
        rp = p.resolve()
    except OSError:
        return None
    try:
        rel_path = rp.relative_to(root)
    except ValueError:
        return None
    rel = rel_path.as_posix()
    if ".." in Path(rel).parts:
        return None
    return rel


def safe_within(root: Path, p: Path) -> bool:
    try:
        p.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def ensure_parent(p: Path) -> None:
    Path(p).parent.mkdir(parents=True, exist_ok=True)


def normalize_text(s: str) -> str:
    return "".join(s.split())


def json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def list_files(root: Path, suffix: str = ".md") -> list[Path]:
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for fn in sorted(filenames):
            if fn.lower().endswith(suffix):
                out.append(Path(dirpath) / fn)
    return out
