"""Document Processor - 文本提取与分块

- .txt / .md / .log: 直接读取 (UTF-8, 退回 GBK)
- .pdf:  pypdf (或 pdfplumber)
- .docx: python-docx
- .html / .htm, .json, .csv: 去标签 / 格式化后当文本
- 其它后缀: 不接受 (见 SUPPORTED_EXTENSIONS)

提取不出来的时候明确报错 (DocumentExtractionError), 不再把原始字节或一句占位话当成正文 ——
以前解析不了的 PDF 会把二进制垃圾、Word 会把「[Word 文档 - 请先转换…]」这句话拿去分块、建索引。
"""

from __future__ import annotations

import csv
import json
import os
import re

from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


SUPPORTED_EXTENSIONS = {
    ".txt",
    ".text",
    ".md",
    ".markdown",
    ".pdf",
    ".docx",
    ".rtf",
    ".html",
    ".htm",
    ".json",
    ".csv",
    ".log",
}

# 正文里「可读字符」至少要占这个比例, 否则认为提取出来的是乱码 / 二进制垃圾
_MIN_READABLE_RATIO = 0.6

_TYPE_BY_EXTENSION = {
    ".txt": "text",
    ".text": "text",
    ".md": "markdown",
    ".markdown": "markdown",
    ".log": "log",
    ".pdf": "pdf",
    ".docx": "word",
    ".rtf": "rich_text",
    ".html": "html",
    ".htm": "html",
    ".json": "json",
    ".csv": "csv",
}


class DocumentExtractionError(ValueError):
    """无法从文件里提取出可用的文本 (缺解析库、扫描件、二进制内容、不支持的类型)"""


class DocumentProcessor:
    """文档处理器 - 负责文本提取和分块"""

    def __init__(self, chunk_size: int = 500, chunk_overlap: int = 50):
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    # ============================================================
    # 文件类型检测
    # ============================================================
    @staticmethod
    def detect_file_type(filepath: str) -> str:
        """根据扩展名检测文件类型; 不支持的类型返回 "unknown" """
        return _TYPE_BY_EXTENSION.get(Path(filepath).suffix.lower(), "unknown")

    @staticmethod
    def is_supported(filepath: str) -> bool:
        """检查文件是否支持处理"""
        return Path(filepath).suffix.lower() in SUPPORTED_EXTENSIONS

    @staticmethod
    def unsupported_reason(filename: str) -> Optional[str]:
        """文件名对应的后缀不支持时返回说明; 支持时返回 None (没有后缀的当 .txt)"""
        suffix = Path(filename or "").suffix.lower()
        if not suffix:
            return None
        if suffix in SUPPORTED_EXTENSIONS:
            return None
        return "不支持的文件类型 '%s'，支持的类型: %s" % (suffix, " ".join(sorted(SUPPORTED_EXTENSIONS)))

    # ============================================================
    # 文本提取
    # ============================================================
    def extract_text(self, filepath: str, file_type: Optional[str] = None) -> str:
        """从文件中提取纯文本内容

        Raises:
            FileNotFoundError: 文件不存在
            DocumentExtractionError: 类型不支持、缺解析库、提取不出可读文本
        """
        if not os.path.isfile(filepath):
            raise FileNotFoundError("文件不存在: %s" % filepath)

        if file_type is None:
            file_type = self.detect_file_type(filepath)

        extractors: Dict[str, Callable[[str], str]] = {
            "text": self._extract_text_plain,
            "markdown": self._extract_text_plain,
            "log": self._extract_text_plain,
            "pdf": self._extract_text_pdf,
            "word": self._extract_text_word,
            "rich_text": self._extract_text_plain,
            "html": self._extract_text_html,
            "json": self._extract_text_json,
            "csv": self._extract_text_csv,
        }
        extractor = extractors.get(file_type)
        if extractor is None:
            raise DocumentExtractionError(
                "不支持的文件类型 '%s'，支持的类型: %s" % (file_type, " ".join(sorted(SUPPORTED_EXTENSIONS)))
            )
        return self._assert_readable(self._clean_text(extractor(filepath)), filepath)

    def _extract_text_plain(self, filepath: str) -> str:
        """处理纯文本文件 (也用于 .rtf 等没有专用解析器的文本类格式)"""
        try:
            with open(filepath, encoding="utf-8") as f:
                content = f.read()
        except UnicodeDecodeError:
            with open(filepath, encoding="gbk", errors="ignore") as f:
                content = f.read()
        return content

    def _extract_text_pdf(self, filepath: str) -> str:
        """处理 PDF —— 用 pypdf, 没装就试 pdfplumber; 都没有就明确报错"""
        text_parts: List[str] = []
        try:
            from pypdf import PdfReader

            reader = PdfReader(filepath)
            for page in reader.pages:
                try:
                    text = page.extract_text()
                except Exception:  # 单页损坏不影响其它页
                    continue
                if text:
                    text_parts.append(text)
        except ImportError:
            try:
                import pdfplumber

                with pdfplumber.open(filepath) as pdf:
                    for page in pdf.pages:
                        try:
                            text = page.extract_text()
                        except Exception:
                            continue
                        if text:
                            text_parts.append(text)
            except ImportError:
                raise DocumentExtractionError("解析 PDF 需要 pypdf，请先安装: pip install pypdf") from None
        except DocumentExtractionError:
            raise
        except Exception as exc:
            raise DocumentExtractionError("PDF 无法读取 (%s: %s)" % (type(exc).__name__, str(exc)[:200])) from exc

        if not text_parts:
            raise DocumentExtractionError("PDF 里没有可提取的文字 (可能是扫描件 / 图片 PDF)，请先做 OCR")
        return "\n".join(text_parts)

    def _extract_text_word(self, filepath: str) -> str:
        """处理 Word (.docx) —— 需要 python-docx"""
        if Path(filepath).suffix.lower() == ".doc":
            raise DocumentExtractionError("不支持旧版 .doc，请先在 Word 里另存为 .docx")
        try:
            import docx  # type: ignore
        except ImportError:
            raise DocumentExtractionError("解析 Word 文档需要 python-docx，请先安装: pip install python-docx") from None

        try:
            document = docx.Document(filepath)
        except Exception as exc:
            raise DocumentExtractionError("Word 文档无法读取 (%s: %s)" % (type(exc).__name__, str(exc)[:200])) from exc

        text_parts = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
        for table in document.tables:
            for row in table.rows:
                row_text = [cell.text for cell in row.cells if cell.text.strip()]
                if row_text:
                    text_parts.append(" | ".join(row_text))
        if not text_parts:
            raise DocumentExtractionError("Word 文档里没有文字内容")
        return "\n".join(text_parts)

    def _extract_text_html(self, filepath: str) -> str:
        """处理 HTML —— 优先 BeautifulSoup, 没装就用正则去标签"""
        try:
            from bs4 import BeautifulSoup  # type: ignore

            with open(filepath, encoding="utf-8", errors="ignore") as f:
                soup = BeautifulSoup(f.read(), "html.parser")
            for tag in soup(["script", "style"]):
                tag.decompose()
            return soup.get_text(separator="\n")
        except ImportError:
            with open(filepath, encoding="utf-8", errors="ignore") as f:
                content = f.read()
            return re.sub(r"<[^>]+>", " ", content)

    def _extract_text_json(self, filepath: str) -> str:
        """处理 JSON —— 格式化后作为文本"""
        try:
            with open(filepath, encoding="utf-8") as f:
                data = json.load(f)
            return json.dumps(data, ensure_ascii=False, indent=2)
        except Exception:
            return self._extract_text_plain(filepath)

    def _extract_text_csv(self, filepath: str) -> str:
        """处理 CSV —— 每行用竖线拼接"""
        try:
            with open(filepath, encoding="utf-8-sig", newline="") as f:
                rows = [" | ".join(row) for row in csv.reader(f) if any(cell.strip() for cell in row)]
            return "\n".join(rows)
        except Exception:
            return self._extract_text_plain(filepath)

    def _clean_text(self, text: str) -> str:
        """清理文本 - 去除多余空白、特殊字符等"""
        if not text:
            return ""

        # 统一换行符
        text = text.replace("\r\n", "\n").replace("\r", "\n")

        # 去除控制字符（保留换行、制表符）
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)

        # 合并过多空行（保留段落分隔）
        text = re.sub(r"\n{3,}", "\n\n", text)

        # 去除行尾空格
        text = re.sub(r"[ \t]+\n", "\n", text)

        # 合并空格
        text = re.sub(r" {2,}", " ", text)

        return text.strip()

    @staticmethod
    def _assert_readable(text: str, filepath: str) -> str:
        """提取结果里可读字符太少, 说明拿到的是乱码而不是正文 —— 报错, 不往下走"""
        if not text:
            return ""
        readable = sum(1 for ch in text if ch.isprintable() or ch in "\n\t")
        if readable / len(text) < _MIN_READABLE_RATIO:
            raise DocumentExtractionError(
                "文件内容不是可读文本 (可读字符只占 %.0f%%)，可能是二进制文件或不支持的编码"
                % (100 * readable / len(text))
            )
        return text

    # ============================================================
    # 智能分块
    # ============================================================
    def split_chunks(
        self,
        text: str,
        chunk_size: Optional[int] = None,
        chunk_overlap: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """智能分块

        策略:
        1. 先按段落分割
        2. 短段落合并，长段落按句子切分
        3. 保留 chunk_overlap 重叠

        返回: [{"index": 0, "content": "...", "char_count": N}, ...]
        """
        size = chunk_size if chunk_size is not None else self.chunk_size
        overlap = chunk_overlap if chunk_overlap is not None else self.chunk_overlap

        if overlap >= size:
            overlap = size // 4

        text = text.strip()
        if not text:
            return []

        paragraphs = self._split_paragraphs(text)
        segments = []

        for para in paragraphs:
            if len(para) <= size:
                segments.append(para)
            else:
                # 长段落按句子切分
                sentences = self._split_sentences(para)
                segments.extend(sentences)

        # 合并为 chunk
        chunks = []
        current_chunk_parts: List[str] = []
        current_length = 0

        for seg in segments:
            seg_len = len(seg)

            if current_length + seg_len + 1 <= size:
                current_chunk_parts.append(seg)
                current_length += seg_len + 1
            else:
                # 保存当前 chunk
                if current_chunk_parts:
                    chunk_text = " ".join(current_chunk_parts).strip()
                    if chunk_text:
                        chunks.append(chunk_text)

                # 处理重叠
                overlap_parts: List[str] = []
                overlap_length = 0
                for part in reversed(current_chunk_parts):
                    if overlap_length + len(part) + 1 <= overlap:
                        overlap_parts.insert(0, part)
                        overlap_length += len(part) + 1
                    else:
                        break

                current_chunk_parts = list(overlap_parts)
                current_length = overlap_length

                if seg_len <= size:
                    current_chunk_parts.append(seg)
                    current_length += seg_len + 1
                else:
                    # 超长句子直接切块
                    chunks.extend(self._split_long_text(seg, size, overlap))
                    current_chunk_parts = []
                    current_length = 0

        # 最后一个 chunk
        if current_chunk_parts:
            chunk_text = " ".join(current_chunk_parts).strip()
            if chunk_text:
                chunks.append(chunk_text)

        return [{"index": idx, "content": content, "char_count": len(content)} for idx, content in enumerate(chunks)]

    def _split_paragraphs(self, text: str) -> List[str]:
        """按段落分割"""
        raw_paragraphs = re.split(r"\n\s*\n", text)
        return [p.strip() for p in raw_paragraphs if p.strip()]

    def _split_sentences(self, text: str) -> List[str]:
        """按句子分割（中英文混合）"""
        # 按中英文句号/问号/感叹号/分号切分
        parts = re.split(r"(?<=[。！？.!?;；])\s*", text)
        return [p.strip() for p in parts if p.strip()]

    def _split_long_text(self, text: str, size: int, overlap: int) -> List[str]:
        """暴力切分超长文本（备用）"""
        chunks = []
        start = 0
        n = len(text)
        step = max(1, size - overlap)
        while start < n:
            end = min(start + size, n)
            chunk = text[start:end].strip()
            if chunk:
                chunks.append(chunk)
            start += step
        return chunks


__all__ = ["DocumentProcessor", "DocumentExtractionError", "SUPPORTED_EXTENSIONS"]
