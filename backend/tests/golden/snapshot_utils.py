"""Snapshot 比对工具（通用，不依赖 RAG 项目）

设计目标:
  1. **稳定可复现**: 序列化时 key 排序、固定缩进、LF 换行、UTF-8、保留中文
     → 同样的数据在任何机器上写出逐字节相同的文件，git diff 里只有真实的变化
  2. **hash**: 对规范化 JSON 求 SHA256（取前 16 位），日志里一眼看出基线有没有变
  3. **diff 友好**: 基线和实际输出不一致时，先列出哪些条目变了，再给逐行的 unified diff
  4. **更新基线**: 调用方在带 --update-golden-snapshots 时用 save_snapshot 覆盖文件，否则比对

调用方负责:
  - 把业务结果整理成只含基本类型（dict / list / str / int / float / bool / None）的结构
  - 不把不稳定的东西（时间戳、自增 id）放进结果
  - 在生成结果时就把浮点数 round 到稳定精度
  本模块不做字段剔除，也不改任何数值。

通用化说明: 任何「跑一组输入 → 期望稳定输出」的测试都能直接用；
snapshot 的结构约定是 {"meta": {...配置信息...}, "<items_key>": {条目名: 结果}}。
"""

from __future__ import annotations

import difflib
import hashlib
import json

from pathlib import Path
from typing import Any, Dict, List


_INDENT = 2
_UNIFIED_DIFF_CONTEXT = 3
# diff 太长会把真正的差异淹掉，也会刷爆 CI 日志
_DIFF_MAX_LINES = 150
_MAX_DETAIL_LINES_PER_ITEM = 8
_VALUE_PREVIEW_LENGTH = 200


# ============================================================
#  1. 序列化: 稳定、可读
# ============================================================
def stable_json(data: Any) -> str:
    """规范化序列化: key 排序 + 固定缩进 + 保留非 ASCII 字符（中文 query 可读）+ 末尾换行

    同样的数据无论 key 是什么顺序、在哪台机器上，输出都逐字节相同。
    """
    return json.dumps(data, ensure_ascii=False, indent=_INDENT, sort_keys=True) + "\n"


# ============================================================
#  2. hash
# ============================================================
def compute_hash(data: Any) -> str:
    """规范化后数据的 SHA256（前 16 位）。key 顺序不影响结果。"""
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# ============================================================
#  3. 文件 IO
# ============================================================
def save_snapshot(path, payload: Dict[str, Any]) -> None:
    """把 snapshot 写成 JSON 文件（LF 换行，覆盖已有文件）"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(stable_json(payload), encoding="utf-8", newline="\n")


def load_snapshot(path) -> Dict[str, Any]:
    """读取 snapshot 文件；文件不存在时抛 FileNotFoundError（调用方决定怎么处理）"""
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError("Snapshot 文件不存在: %s（用 --update-golden-snapshots 生成）" % source)
    loaded: Dict[str, Any] = json.loads(source.read_text(encoding="utf-8"))
    return loaded


# ============================================================
#  4. diff
# ============================================================
def _preview(value: Any) -> str:
    """diff 里怎么展示一个值: 字符串原样给出（换行转义，保持「一个字段一行」），其它按 JSON 写法"""
    if isinstance(value, str):
        text = value.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    else:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    if len(text) > _VALUE_PREVIEW_LENGTH:
        return text[:_VALUE_PREVIEW_LENGTH] + "...(共 %d 字符)" % len(text)
    return text


def _changed_paths(expected: Any, actual: Any, prefix: str) -> List[str]:
    """逐个列出两边不一样的字段，路径形如 meta.retrieval.top_k / queries['…'].hits[0].filename

    两边都是映射 → 按 key 往下找; 两边是等长的列表 → 按下标往下找; 其它情况直接给出两边的值。
    """
    if isinstance(expected, dict) and isinstance(actual, dict):
        lines: List[str] = []
        for name in sorted(set(expected) | set(actual)):
            if expected.get(name) != actual.get(name):
                lines.extend(_changed_paths(expected.get(name), actual.get(name), "%s.%s" % (prefix, name)))
        return lines
    if isinstance(expected, list) and isinstance(actual, list) and len(expected) == len(actual):
        lines = []
        for index, (expected_item, actual_item) in enumerate(zip(expected, actual)):
            if expected_item != actual_item:
                lines.extend(_changed_paths(expected_item, actual_item, "%s[%d]" % (prefix, index)))
        return lines
    return ["%s: snapshot=%s actual=%s" % (prefix, _preview(expected), _preview(actual))]


def _detail_lines(expected: Any, actual: Any, prefix: str) -> List[str]:
    """一个条目的字段级差异（缩进后、条数有上限，结构整个变了时不会刷屏）"""
    lines = _changed_paths(expected, actual, prefix)
    if len(lines) > _MAX_DETAIL_LINES_PER_ITEM:
        lines = lines[:_MAX_DETAIL_LINES_PER_ITEM] + ["…还有 %d 处不同" % (len(lines) - _MAX_DETAIL_LINES_PER_ITEM)]
    return ["        " + line for line in lines]


def diff_snapshots(expected: Dict[str, Any], actual: Dict[str, Any], *, items_key: str = "queries") -> str:
    """对比基线和实际输出，返回人类可读的差异说明（一致时返回空串）。

    结构:
      1. 一行一条列出哪些条目变了 / 多了 / 少了，以及 meta 之类的其它顶层字段哪里不一致
      2. 每个变化的条目下面缩进列出具体是哪个字段（分数、文件名、回答……）变了
      3. 最后附上整个文件的 unified diff（- 基线 / + 实际），带上下文
    """
    if expected == actual:
        return ""

    lines: List[str] = ["Snapshot 不匹配!"]
    for key in sorted(set(expected) | set(actual)):
        if key == items_key or expected.get(key) == actual.get(key):
            continue
        lines.append("  [~] %s 不一致" % key)
        lines.extend(_detail_lines(expected.get(key), actual.get(key), key))

    expected_items = expected.get(items_key)
    actual_items = actual.get(items_key)
    if isinstance(expected_items, dict) and isinstance(actual_items, dict):
        for name in sorted(set(expected_items) | set(actual_items)):
            if name not in actual_items:
                lines.append("  [-] 缺少 %s: %s" % (items_key, name))
            elif name not in expected_items:
                lines.append("  [+] 多出 %s: %s" % (items_key, name))
            elif expected_items[name] != actual_items[name]:
                lines.append("  [~] %s 结果变化: %s" % (items_key, name))
                lines.extend(_detail_lines(expected_items[name], actual_items[name], "%s[%r]" % (items_key, name)))

    lines.append("")
    lines.extend(
        difflib.unified_diff(
            stable_json(expected).splitlines(),
            stable_json(actual).splitlines(),
            fromfile="snapshot",
            tofile="actual",
            lineterm="",
            n=_UNIFIED_DIFF_CONTEXT,
        )
    )
    if len(lines) > _DIFF_MAX_LINES:
        omitted = len(lines) - _DIFF_MAX_LINES
        lines = lines[:_DIFF_MAX_LINES] + ["... (省略 %d 行; 完整差异见上面的条目列表)" % omitted]
    return "\n".join(lines)
