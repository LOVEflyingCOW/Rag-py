"""P1-O-1.5 · Snapshot 比对工具（通用，不依赖 RAG 项目）

设计目标:
  1. **稳定可复现**: 同样的输入两次跑 → 完全相同的 snapshot
     - 移除 latency_ms 等不稳定字段
     - 浮点数 round 到 6 位小数（避免浮点精度抖动）
     - 列表顺序固定（按 query 排序）
  2. **diff 友好**: snapshot 文件用 JSON indent=2, ensure_ascii=False，
     方便 git diff / code review
  3. **首次运行**: snapshot 文件不存在时，第一次跑自动生成基线
  4. **更新基线**: 用 `--update-golden-snapshots` CLI 选项强制覆盖

通用化说明:
  - 本模块完全不依赖 RAG 项目，任何「跑一组输入 → 期望稳定输出」的测试都能用
  - 调用方负责把业务结果转成 List[Dict]（key 都是基本类型），
    本模块负责 normalize + hash + save/load + compare
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Dict, List, Tuple


# ============================================================
#  1. normalize: 把 RAG 结果转成「稳定可序列化」的字典
# ============================================================
# 这些字段在每次跑里都可能不同（耗时、时间戳、内存地址），必须剔除
_UNSTABLE_FIELDS = frozenset({
    "latency_ms",
    "start_time",
    "end_time",
    "timestamp",
    "created_at",
    "updated_at",
    "id",  # 自增 ID / 随机 chunk_id
    "chunk_id",
    "document_id",
    "vector_index",
    "index",
})

# 浮点精度：round 到 6 位小数（足够区分，又避免浮点抖动）
_FLOAT_PRECISION = 6


def _normalize_value(value: Any) -> Any:
    """递归规范化单个值：
    - float → round 6 位
    - dict → 删不稳定字段 + 递归
    - list → 递归 + 排序（如果元素是 dict 按 json 字符串排序）
    - str/int/bool/None → 原样
    """
    if isinstance(value, bool):
        # bool 必须在 int 之前判断（isinstance(True, int) == True）
        return value
    if isinstance(value, (int, str)) or value is None:
        return value
    if isinstance(value, float):
        # 处理 NaN/Inf（json 不支持）
        if value != value:  # NaN
            return "NaN"
        if value in (float("inf"), float("-inf")):
            return "Inf" if value > 0 else "-Inf"
        return round(value, _FLOAT_PRECISION)
    if isinstance(value, dict):
        return {k: _normalize_value(v) for k, v in value.items() if k not in _UNSTABLE_FIELDS}
    if isinstance(value, (list, tuple)):
        items = [_normalize_value(v) for v in value]
        # 如果元素是 dict，按 json 字符串排序保证顺序稳定
        if items and all(isinstance(x, dict) for x in items):
            try:
                items.sort(key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True))
            except (TypeError, ValueError):
                pass  # 不可排序就保持原顺序
        return items
    # 其他类型（set / bytes / object）→ str 兜底
    return str(value)


def normalize_result(result: Dict) -> Dict:
    """规范化单个 RAG 结果，输出稳定可序列化的 dict。"""
    return _normalize_value(result)  # type: ignore[return-value]


def normalize_results(results: List[Dict]) -> List[Dict]:
    """规范化结果列表：每个元素规范化 + 按 query 字段排序（保证顺序稳定）。"""
    normalized = [_normalize_value(r) for r in results]
    # 按 query 排序（如果有的话），保证列表顺序稳定
    try:
        normalized.sort(key=lambda x: x.get("query", "") if isinstance(x, dict) else "")
    except (TypeError, ValueError):
        pass
    return normalized  # type: ignore[return-value]


# ============================================================
#  2. compute_hash: 计算稳定 hash（用于快速对比 + 报告展示）
# ============================================================
def compute_hash(data: Any) -> str:
    """计算规范化后数据的 SHA256 hash（前 16 位）。

    用途:
      - snapshot 文件里记录 hash，CI 日志一眼看出有没有变化
      - 测试报告里展示 hash 方便对比
    """
    normalized = _normalize_value(data)
    # sort_keys=True 保证 dict key 顺序不影响 hash
    payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# ============================================================
#  3. save / load: snapshot 文件 IO
# ============================================================
def save_snapshot(path: str, results: List[Dict], meta: Dict = None) -> str:
    """保存 snapshot 到 JSON 文件。

    文件结构:
      {
        "meta": {
          "version": "1.0",
          "hash": "<16位hash>",
          "created_at": "<ISO时间>",
          "provider_config": {...},  # 业务侧传入的配置快照
          ...
        },
        "results": [<normalized result>, ...]
      }

    返回: 计算出的 hash
    """
    normalized = normalize_results(results)
    snap_hash = compute_hash(normalized)

    payload: Dict[str, Any] = {
        "meta": {
            "version": "1.0",
            "hash": snap_hash,
            "tool": "snapshot_utils.save_snapshot",
            "note": "Golden Set RAG snapshot. 用 --update-golden-snapshots 重新生成。",
        },
        "results": normalized,
    }
    if meta:
        payload["meta"].update(_normalize_value(meta))

    # 确保目录存在
    dir_path = os.path.dirname(path)
    if dir_path:
        os.makedirs(dir_path, exist_ok=True)

    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2, sort_keys=False)
        f.write("\n")  # 末尾换行（POSIX 习惯，git diff 友好）

    return snap_hash


def load_snapshot(path: str) -> Dict:
    """加载 snapshot 文件。

    返回结构: {"meta": {...}, "results": [...]}
    文件不存在时抛 FileNotFoundError（调用方决定怎么处理）。
    """
    if not os.path.isfile(path):
        raise FileNotFoundError("Snapshot 文件不存在: %s（首次运行请用 --update-golden-snapshots 生成）" % path)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# ============================================================
#  4. compare: 对比 expected vs actual
# ============================================================
def compare(expected: List[Dict], actual: List[Dict]) -> Tuple[bool, str]:
    """对比两组结果是否等价（规范化后）。

    返回: (is_match, diff_message)
      - is_match=True 时 diff_message=""
      - is_match=False 时 diff_message 包含人类可读的差异描述
    """
    norm_expected = normalize_results(expected)
    norm_actual = normalize_results(actual)

    if norm_expected == norm_actual:
        return True, ""

    # 构造 diff 信息
    hash_expected = compute_hash(norm_expected)
    hash_actual = compute_hash(norm_actual)

    # 找出第一个不同的 query
    diff_lines = [
        "Snapshot 不匹配！",
        "  expected hash: %s" % hash_expected,
        "  actual   hash: %s" % hash_actual,
        "",
    ]

    # 按 query 对齐逐条对比
    exp_by_q = {r.get("query", ""): r for r in norm_expected if isinstance(r, dict)}
    act_by_q = {r.get("query", ""): r for r in norm_actual if isinstance(r, dict)}

    all_queries = list(dict.fromkeys(list(exp_by_q.keys()) + list(act_by_q.keys())))
    for q in all_queries:
        e = exp_by_q.get(q)
        a = act_by_q.get(q)
        if e == a:
            continue
        if e is None:
            diff_lines.append("  [+] 多出 query: %s" % q)
        elif a is None:
            diff_lines.append("  [-] 缺少 query: %s" % q)
        else:
            diff_lines.append("  [~] query 不一致: %s" % q)
            # 找出具体字段差异
            all_keys = set(e.keys()) | set(a.keys())
            for k in sorted(all_keys):
                ev = e.get(k, "<missing>")
                av = a.get(k, "<missing>")
                if ev != av:
                    diff_lines.append("       %s:" % k)
                    # 截断超长值，避免日志爆炸
                    ev_str = json.dumps(ev, ensure_ascii=False, default=str)
                    av_str = json.dumps(av, ensure_ascii=False, default=str)
                    if len(ev_str) > 200:
                        ev_str = ev_str[:200] + "..."
                    if len(av_str) > 200:
                        av_str = av_str[:200] + "..."
                    diff_lines.append("         expected: %s" % ev_str)
                    diff_lines.append("         actual  : %s" % av_str)

    return False, "\n".join(diff_lines)
