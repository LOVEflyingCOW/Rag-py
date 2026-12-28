"""文本的词法工具: 分词 (BM25 用) 和关键词覆盖率 (不依赖向量的相关性证据)

单独成模块, 不依赖数据库和模型: 检索服务和 mock LLM 共用同一套口径 ——
「这段内容和这个问题有多相关」在整个项目里只有这一种算法。
"""

from __future__ import annotations

import re

from typing import List


_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9\-']+|[0-9]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fa5]+")
_SINGLE_LETTER_RE = re.compile(r"[A-Za-z]")

_STOPWORDS = frozenset(
    {
        "的",
        "了",
        "是",
        "在",
        "和",
        "有",
        "也",
        "就",
        "这",
        "那",
        "吗",
        "呢",
        "吧",
        "and",
        "the",
        "a",
        "an",
        "is",
        "are",
        "of",
        "to",
        "for",
        # 疑问句 / 口语里的功能词: 不带信息量, 留着会稀释关键词覆盖率
        # ("what is the refund policy" 应该只算 refund + policy 两个关键词)
        "what",
        "which",
        "who",
        "whom",
        "whose",
        "when",
        "where",
        "why",
        "how",
        "do",
        "does",
        "did",
        "can",
        "could",
        "should",
        "would",
        "will",
        "shall",
        "may",
        "might",
        "must",
        "am",
        "was",
        "were",
        "be",
        "been",
        "being",
        "have",
        "has",
        "had",
        "about",
        "into",
        "on",
        "in",
        "at",
        "by",
        "with",
        "from",
        "as",
        "or",
        "not",
        "no",
        "it",
        "its",
        "this",
        "that",
        "these",
        "those",
        "there",
        "here",
        "me",
        "my",
        "we",
        "our",
        "you",
        "your",
        "he",
        "she",
        "they",
        "them",
        "their",
        "please",
        "tell",
        "explain",
        "describe",
        "show",
        "get",
    }
)


def word_tokens(text: str) -> List[str]:
    """英文 / 数字词 (小写; 去停用词和单个字母)"""
    words = [match.group(0).lower() for match in _WORD_RE.finditer(text or "")]
    return [word for word in words if word not in _STOPWORDS and not _SINGLE_LETTER_RE.fullmatch(word)]


def tokenize(text: str) -> List[str]:
    """英文按词、数字串, 中文按相邻两个字; 去掉停用词。

    中文没有分词器, 双字组合能在不引入依赖的前提下匹配大部分词。
    """
    if not text:
        return []
    tokens: List[str] = word_tokens(text)
    for segment in _CJK_RE.findall(text):
        if len(segment) == 1:
            tokens.append(segment)
        else:
            tokens.extend(segment[i : i + 2] for i in range(len(segment) - 1))
            if 3 <= len(segment) <= 4:
                tokens.append(segment)  # 短句整体再算一个词: 整段命中比两个散字各命中一次更有区分度
    return [token for token in tokens if token not in _STOPWORDS]


def contains_word(haystack: str, word: str) -> bool:
    """整词匹配 (避免 'ai' 命中 'said' 这种子串误判)"""
    return re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(word), haystack) is not None


def lexical_coverage(query: str, content: str) -> float:
    """查询内容有多大比例出现在片段里 (0 ~ 1) —— 不依赖向量的相关性证据。

    - 英文 / 数字: 去掉停用词后的词, 整词匹配。
    - 中文: 按字计。一个字算「出现」的条件是它和相邻一个字组成的双字组合出现在片段里
      (单个汉字信息量太低, 不单独算; 没有分词器, 双字组合是最稳妥的近似)。

    返回值就是 RetrievedHit.keyword_score。达到 RAG_KEYWORD_MIN_COVERAGE 的片段视为和查询有关,
    不受向量相似度下限的约束 —— 内置的本地哈希向量在中文上的余弦相似度只有 0.2 左右,
    只靠下限的话中文查询几乎都会被过滤掉。
    """
    if not query or not content:
        return 0.0
    haystack = content.lower()
    matched = 0
    total = 0
    for word in set(word_tokens(query)):
        total += 1
        if contains_word(haystack, word):
            matched += 1
    for run in _CJK_RE.findall(query):
        size = len(run)
        if size == 1:
            total += 1
            matched += 1 if run in haystack else 0
            continue
        pair_present = [run[i : i + 2] in haystack for i in range(size - 1)]
        for i in range(size):
            total += 1
            if (i > 0 and pair_present[i - 1]) or (i < size - 1 and pair_present[i]):
                matched += 1
    return matched / total if total else 0.0


__all__ = ["word_tokens", "tokenize", "contains_word", "lexical_coverage"]
