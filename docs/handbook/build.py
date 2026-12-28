#!/usr/bin/env python3
"""把 docs/handbook/sections/*.html 拼成一个独立的 HTML 教学手册。

    python docs/handbook/build.py            # 生成 docs/RAG-PY-从入门到精通.html (单文件, 离线可看)

片段里用占位符嵌入**真实的源码** (手册里的代码永远和仓库里的一致, 改了代码重新 build 即可):

    {{code:backend/app/services/retrieval_service.py|start=query = (query_text|end=return hits|title=检索主流程}}

    start=   起始行包含的文字 (或正则); 不写就是文件开头
    end=     结束行包含的文字 (或正则), 这一行也算进去; 不写就到文件结尾
    lines=   从起始行开始一共取多少行 (和 end= 二选一)
    after=   结束行之后再多取几行
    before=1 结束行本身不算
    title=   这段代码的标题
    range=1-N   直接按行号取 (第 1 行到第 N 行)

构建结果不依赖任何外部资源 (字体、CSS、JS 都是内联的), 可以直接发给别人或打印成 PDF。
"""

from __future__ import annotations

import html
import re

from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
SECTIONS_DIR = Path(__file__).resolve().parent / "sections"
OUTPUT = REPO_ROOT / "docs" / "RAG-PY-从入门到精通.html"

# 参数里可能有 } (比如代码锚点里的字典字面量), 所以贪婪匹配到行尾的 }}
_PLACEHOLDER = re.compile(r"\{\{code:(.+)\}\}")

# ---- 很小的 Python 高亮 (够看就行, 不追求完整) ----
_PY_TOKEN = re.compile(
    r"(?P<comment>#[^\n]*)"
    r"|(?P<string>[bBrRfFuU]{0,2}(?:\"\"\"[\s\S]*?\"\"\"|'''[\s\S]*?'''|\"[^\"\\\n]*(?:\\.[^\"\\\n]*)*\"|'[^'\\\n]*(?:\\.[^'\\\n]*)*'))"
    r"|(?P<decorator>@\w[\w.]*)"
    r"|(?P<keyword>\b(?:and|as|assert|async|await|break|class|continue|def|del|elif|else|except|finally|for|from|global|if|import|in|is|lambda|nonlocal|not|or|pass|raise|return|try|while|with|yield|None|True|False|self|cls)\b)"
    r"|(?P<builtin>\b(?:print|len|range|enumerate|zip|int|float|str|bool|list|dict|set|tuple|isinstance|getattr|setattr|sorted|min|max|sum|any|all|Exception|ValueError|TypeError|RuntimeError)\b)"
    r"|(?P<number>\b\d+(?:\.\d+)?\b)"
)


def highlight_python(code: str) -> str:
    """在原始代码上分词 (先 HTML 转义会让字符串的引号变成 &quot;, 正则就对不上了), 每个片段各自转义一次"""
    pieces = []
    position = 0
    for match in _PY_TOKEN.finditer(code):
        pieces.append(html.escape(code[position : match.start()]))
        pieces.append('<span class="tok-%s">%s</span>' % (match.lastgroup, html.escape(match.group(0))))
        position = match.end()
    pieces.append(html.escape(code[position:]))
    return "".join(pieces)


def highlight_yaml(code: str) -> str:
    lines = []
    in_block = False
    for line in code.splitlines():
        escaped = html.escape(line)
        if in_block:
            lines.append(escaped)
            continue
        if re.match(r"^\s*#", line):
            lines.append('<span class="tok-comment">%s</span>' % escaped)
            continue
        match = re.match(r"^(\s*-?\s*)([\w.\-]+)(:)(.*)$", line)
        if match:
            lines.append(
                '%s<span class="tok-builtin">%s</span>%s%s' % tuple(html.escape(part) for part in match.groups())
            )
        else:
            lines.append(escaped)
    return "\n".join(lines)


def dedent(lines: list[str]) -> str:
    indents = [len(line) - len(line.lstrip(" ")) for line in lines if line.strip()]
    cut = min(indents) if indents else 0
    return "\n".join(line[cut:] if line.strip() else "" for line in lines)


def _matcher(params: dict, kind: str):
    if kind + "_re" in params:
        return re.compile(params[kind + "_re"]).search
    if kind in params:
        needle = params[kind]
        return lambda line: needle in line
    return None


def extract(path: Path, params: dict) -> tuple[str, int, int]:
    lines = path.read_text(encoding="utf-8").splitlines()
    if "range" in params:
        first, last = (int(value) for value in params["range"].split("-"))
        return "\n".join(lines[first - 1 : last]), first, last
    # start= / end= 按字面匹配 (代码里的括号很多, 当正则用会出错); 要用正则就写 start_re= / end_re=
    start_matcher = _matcher(params, "start")
    start_at = 0
    if start_matcher:
        hits = [index for index, line in enumerate(lines) if start_matcher(line)]
        if not hits:
            raise SystemExit("start 没找到: %r in %s" % (params.get("start") or params.get("start_re"), path))
        start_at = hits[0]
    if "lines" in params:
        end_at = start_at + int(params["lines"]) - 1
    elif "end" in params or "end_re" in params:
        end_matcher = _matcher(params, "end")
        end_at = next((index for index in range(start_at + 1, len(lines)) if end_matcher(lines[index])), None)
        if end_at is None:
            raise SystemExit(
                "end 没找到: %r in %s (从第 %d 行起)" % (params.get("end") or params.get("end_re"), path, start_at + 1)
            )
        end_at += int(params.get("after", 0))
        if params.get("before") == "1":
            end_at -= 1
    else:
        end_at = len(lines) - 1
    return "\n".join(lines[start_at : end_at + 1]), start_at + 1, end_at + 1


def render_snippet(match: re.Match[str]) -> str:
    whole = match.group(1)
    rel_path, _, raw_params = whole.partition("|")
    rel_path = rel_path.strip()
    params: dict[str, str] = {}
    # 参数形如 start=…|end=…|title=…; 锚点里可能带 |=, 所以只在「| 后面紧跟 xxx=」的地方切
    for part in re.split(r"\|(?![|])(?=[a-z_]+=)", raw_params):
        if "=" in part:
            key, _, value = part.partition("=")
            params[key.strip()] = value
    path = REPO_ROOT / rel_path
    if not path.exists():
        raise SystemExit("文件不存在: %s" % rel_path)
    code, first, last = extract(path, params)
    code = dedent(code.splitlines())
    suffix = path.suffix.lower()
    if suffix == ".py":
        body = highlight_python(code)
    elif suffix in (".yml", ".yaml"):
        body = highlight_yaml(code)
    else:
        body = html.escape(code)
    title = html.escape(params.get("title") or rel_path)
    where = " · L%d–%d" % (first, last) if first else ""
    return (
        '<figure class="code"><figcaption><span class="code-title">%s</span>'
        '<span class="code-path">%s%s</span></figcaption><pre><code>%s</code></pre></figure>'
        % (title, html.escape(rel_path), where, body)
    )


def slug(index: int) -> str:
    return "s%d" % index


def build() -> Path:
    parts = sorted(SECTIONS_DIR.glob("*.html"))
    if not parts:
        raise SystemExit("没有找到片段: %s" % SECTIONS_DIR)
    body_parts = []
    toc = []
    counter = 0
    for part in parts:
        text = part.read_text(encoding="utf-8")
        text = _PLACEHOLDER.sub(render_snippet, text)

        def heading(match: re.Match[str]) -> str:
            nonlocal counter
            level, attrs, inner = match.group(1), match.group(2) or "", match.group(3)
            counter += 1
            toc.append((int(level), slug(counter), re.sub(r"<[^>]+>", "", inner)))
            return '<h%s id="%s"%s>%s</h%s>' % (level, slug(counter), attrs, inner, level)

        body_parts.append(re.sub(r"<h([23])((?:\s[^>]*)?)>(.*?)</h\1>", heading, text, flags=re.S))
    toc_html = []
    for level, ident, label in toc:
        toc_html.append('<a class="lvl%d" href="#%s">%s</a>' % (level, ident, html.escape(label)))
    template = (Path(__file__).resolve().parent / "template.html").read_text(encoding="utf-8")
    page = template.replace("<!--TOC-->", "\n".join(toc_html)).replace("<!--BODY-->", "\n".join(body_parts))
    OUTPUT.write_text(page, encoding="utf-8", newline="\n")
    print(
        "written %s (%d sections, %d headings, %d snippets)"
        % (OUTPUT.name, len(parts), len(toc), page.count('<figure class="code">'))
    )
    return OUTPUT


if __name__ == "__main__":
    build()
