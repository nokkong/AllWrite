"""AllWrite 本地零 Token 智能检索、Markdown 分块、BM25 打分与文件卡片模块（纯 Python 标准库）。"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

# 增量缓存: path_str -> (mtime_ns, size, raw_text, chunks)
_CHUNK_CACHE: dict[str, tuple[int, int, str, list[dict[str, Any]]]] = {}

_STOPWORDS = {
    "请问", "帮我", "帮忙", "一下", "什么", "哪些", "怎么", "如何", "可以", "能否", "是否",
    "这个", "那个", "这些", "那些", "我们", "你们", "他们", "自己", "当前", "目前", "现在",
    "文件夹", "目录", "笔记", "文档", "文件", "里面", "关于", "以及", "或者", "但是", "因为",
    "所以", "如果", "需要", "想要", "总结", "整理", "查看", "读取", "分析", "介绍", "内容",
    "问题", "一下吧", "给我", "告诉我", "有没有", "有哪些", "还有", "一下吗", "读一下",
}

_SUMMARY_KEYWORDS = (
    "总结", "梳理", "汇总", "概括", "归纳", "概览", "通读", "读一下", "讲了什么",
    "主要内容", "核心内容", "自动填充", "近期工作", "未完成", "待办汇总",
)
_SCHEDULE_KEYWORDS = (
    "周计划", "本周计划", "下周计划", "上周计划", "计划表", "计划看板", "上方",
    "日程", "待办", "安排", "周一", "周二", "周三", "周四", "周五", "周六", "周日",
    "明天", "后天", "今天", "下周", "上周", "提醒", "清空", "删掉", "加上", "添加",
)
_WEEKBOARD_STRONG_KEYWORDS = ("周计划", "本周计划", "下周计划", "上周计划", "计划表", "计划看板")
_PLUGIN_KEYWORDS = ("插件", "plugin", "obsidian", "番茄钟", "模板", "字数统计", "大纲", "callout")
_WRITE_KEYWORDS = (
    "新建", "创建", "写入", "修改", "改一下", "改写", "编辑", "更新", "重写", "替换",
    "删掉", "删除", "补充", "追加", "保存", "建文件夹", "新建文件夹", "插入", "加上",
    "写进", "记录到", "生成笔记",
)


def estimate_tokens(text: str) -> int:
    """估算中英混排文本的 Token 数量（中文约 1.4 字/token，英文约 4 字符/token）。"""
    if not text:
        return 0
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    other = len(text) - cjk
    return max(1, int(cjk * 0.72 + other * 0.3))


def classify_intent(query: str, allow_file_write: bool = False) -> str:
    """零 Token 本地规则意图识别: qa / summary / schedule / plugin / write。"""
    q = (query or "").strip().lower()
    if not q:
        return "qa"
    # 明确提到周计划/计划表且未明确要求写 .md 文件时，优先识别为 schedule（避免读写模式下误建 周计划.md）
    if any(k in q for k in _WEEKBOARD_STRONG_KEYWORDS) and not re.search(r"\.md|新建文件|写进文件|写入文件", q):
        return "schedule"
    if allow_file_write and any(k in q for k in _WRITE_KEYWORDS):
        return "write"
    if any(k in q for k in _PLUGIN_KEYWORDS):
        return "plugin"
    if any(k in q for k in _SUMMARY_KEYWORDS):
        return "summary"
    if any(k in q for k in _SCHEDULE_KEYWORDS) and not re.search(r"文档|需求|法规|规则|637|640|671|673", q):
        return "schedule"
    return "qa"


def tokenize_text(text: str) -> list[str]:
    """中英文混合切词：英文/数字/编号整词 + 中文连续片段二元组/全词。"""
    if not text:
        return []
    cleaned = re.sub(r'@"[^"]+"|@[^\s，。！？；：、,;:()（）\[\]]+', " ", text)
    tokens: list[str] = []

    for m in re.finditer(r"#[0-9a-zA-Z_-]+|[a-zA-Z0-9][a-zA-Z0-9._-]{1,}", cleaned):
        tok = m.group(0).lower()
        if tok not in _STOPWORDS:
            tokens.append(tok)

    for m in re.finditer(r"[\u4e00-\u9fff]+", cleaned):
        seg = m.group(0)
        if seg in _STOPWORDS:
            continue
        n = len(seg)
        if n == 1:
            continue
        if 2 <= n <= 6:
            tokens.append(seg)
        for i in range(n - 1):
            bg = seg[i : i + 2]
            if bg not in _STOPWORDS:
                tokens.append(bg)
    return tokens


def extract_query_terms(query: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for tok in tokenize_text(query):
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out[:28]


def chunk_markdown(content: str, file_rel: str, max_chunk_chars: int = 750) -> list[dict[str, Any]]:
    """按 Markdown 标题层级分块，保持表格完整，单块约 300~750 字。"""
    if not (content or "").strip():
        return []

    lines = (content or "").replace("\r\n", "\n").split("\n")
    chunks: list[dict[str, Any]] = []
    heading_stack: list[tuple[int, str]] = []
    buf: list[tuple[int, str]] = []
    buf_len = 0
    in_table = False
    in_code = False

    def _current_heading_path() -> str:
        if not heading_stack:
            return "正文"
        return " › ".join(h[1] for h in heading_stack)

    def _flush() -> None:
        nonlocal buf, buf_len
        if not buf:
            buf_len = 0
            return
        start_i = 0
        while start_i < len(buf) and not buf[start_i][1].strip():
            start_i += 1
        end_i = len(buf) - 1
        while end_i >= start_i and not buf[end_i][1].strip():
            end_i -= 1
        trimmed = buf[start_i : end_i + 1]
        buf = []
        buf_len = 0
        if not trimmed:
            return
        body = "\n".join(ln for _, ln in trimmed)
        chunks.append(
            {
                "file_rel": file_rel,
                "heading": _current_heading_path(),
                "text": body,
                "start_line": trimmed[0][0],
                "end_line": trimmed[-1][0],
                "idx": len(chunks),
            }
        )

    for line_idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code

        h_match = None if in_code else re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if h_match:
            if buf_len >= 120:
                _flush()
            level = len(h_match.group(1))
            title = h_match.group(2).strip()
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, title))
            buf.append((line_idx, line))
            buf_len += len(line) + 1
            continue

        is_table_line = stripped.startswith("|") and "|" in stripped[1:]
        if is_table_line:
            in_table = True
        elif in_table and stripped == "":
            in_table = False

        buf.append((line_idx, line))
        buf_len += len(line) + 1

        # 不拆开表格和代码块，只在普通段落超过上限时切分
        if buf_len >= max_chunk_chars and not in_table and not in_code and stripped == "":
            _flush()
        elif buf_len >= max_chunk_chars * 1.45 and not in_table and not in_code:
            _flush()

    _flush()
    return chunks


def get_cached_doc_chunks(
    doc_path: Path, file_rel: str, reader_fn: Any
) -> tuple[str, list[dict[str, Any]]] | None:
    """增量缓存单个文档的正文与分块结果。"""
    try:
        st = doc_path.stat()
    except OSError:
        return None
    key = str(doc_path)
    cached = _CHUNK_CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2], cached[3]

    raw = reader_fn(doc_path)
    if raw is None:
        return None
    content = raw[0] if isinstance(raw, tuple) else str(raw)
    chunks = chunk_markdown(content, file_rel)
    if len(_CHUNK_CACHE) > 6000:
        _CHUNK_CACHE.clear()
    _CHUNK_CACHE[key] = (st.st_mtime_ns, st.st_size, content, chunks)
    return content, chunks


def search_chunks_bm25(
    query: str,
    doc_chunks: list[dict[str, Any]],
    current_file: str | None = None,
    max_chunks: int = 8,
    max_chars: int = 6000,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """纯本地 BM25 段落级检索，返回高相关块（不凑数）及相邻块补全。"""
    q_terms = extract_query_terms(query)
    if not doc_chunks or not q_terms:
        return [], {"matched_chunks": 0, "query_terms": q_terms, "low_confidence": True}

    n_docs = len(doc_chunks)
    doc_tokens_list: list[list[str]] = []
    df: dict[str, int] = {}
    avg_len = 0.0

    for ch in doc_chunks:
        combined = f"{ch['file_rel']} {ch['heading']} {ch['text']}"
        toks = tokenize_text(combined)
        doc_tokens_list.append(toks)
        avg_len += len(toks)
        for t in set(toks):
            df[t] = df.get(t, 0) + 1
    avg_len = max(1.0, avg_len / max(1, n_docs))

    k1 = 1.5
    b = 0.75
    scored: list[tuple[float, int, dict[str, Any]]] = []

    for i, ch in enumerate(doc_chunks):
        toks = doc_tokens_list[i]
        if not toks:
            continue
        dl = len(toks)
        tf: dict[str, int] = {}
        for t in toks:
            tf[t] = tf.get(t, 0) + 1

        bm25 = 0.0
        rel_low = ch["file_rel"].lower()
        head_low = ch["heading"].lower()
        hit_terms = 0
        for qt in q_terms:
            freq = tf.get(qt, 0)
            if freq <= 0:
                continue
            hit_terms += 1
            n_q = df.get(qt, 0)
            idf = math.log(1.0 + (n_docs - n_q + 0.5) / (n_q + 0.5))
            denom = freq + k1 * (1.0 - b + b * dl / avg_len)
            score_term = idf * (freq * (k1 + 1.0)) / max(0.1, denom)
            if qt in rel_low:
                score_term *= 1.6
            if qt in head_low:
                score_term *= 1.35
            bm25 += score_term

        if bm25 <= 0:
            continue
        # 当前正在看的文件给予轻微加权，但不压倒高命中结果
        if current_file and ch["file_rel"] == current_file:
            bm25 *= 1.12
        scored.append((bm25, hit_terms, ch))

    if not scored:
        return [], {"matched_chunks": 0, "query_terms": q_terms, "low_confidence": True}

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    top_score = scored[0][0]
    threshold = max(0.35, top_score * 0.35)

    picked: list[dict[str, Any]] = []
    picked_keys: set[tuple[str, int]] = set()
    by_file_idx: dict[tuple[str, int], dict[str, Any]] = {
        (ch["file_rel"], ch["idx"]): ch for ch in doc_chunks
    }
    used_chars = 0

    for sc, _hits, ch in scored:
        if sc < threshold:
            break
        if len(picked) >= max_chunks:
            break
        key = (ch["file_rel"], ch["idx"])
        if key in picked_keys:
            continue
        if used_chars + len(ch["text"]) > max_chars and picked:
            break
        picked.append({**ch, "score": round(sc, 2)})
        picked_keys.add(key)
        used_chars += len(ch["text"])

        # 若块较短，附带下一相邻块防止断章取义
        if len(ch["text"]) < 360 and len(picked) < max_chunks:
            nxt = by_file_idx.get((ch["file_rel"], ch["idx"] + 1))
            if nxt and (nxt["file_rel"], nxt["idx"]) not in picked_keys:
                if used_chars + len(nxt["text"]) <= max_chars:
                    picked.append({**nxt, "score": round(sc * 0.9, 2), "adjacent": True})
                    picked_keys.add((nxt["file_rel"], nxt["idx"]))
                    used_chars += len(nxt["text"])

    return picked, {
        "matched_chunks": len(picked),
        "query_terms": q_terms[:8],
        "top_score": round(top_score, 2),
        "low_confidence": False,
    }


def extract_file_card(content: str, file_rel: str) -> str:
    """零 Token 本地提取单篇文件卡片（frontmatter关键字段 + 标题大纲 + 首段 + 关键行）。"""
    text = (content or "").strip()
    if not text:
        return f"📄 {file_rel}（空文件）"

    lines = text.splitlines()
    fm_lines: list[str] = []
    body_start = 0
    if lines and lines[0].strip() == "---":
        for i in range(1, min(len(lines), 30)):
            if lines[i].strip() == "---":
                body_start = i + 1
                break
            k_match = re.match(r"^(title|display_title|summary|source_org|effective_date)\s*:\s*(.+)$", lines[i].strip())
            if k_match and k_match.group(2).strip('"\' '):
                fm_lines.append(f"{k_match.group(1)}: {k_match.group(2).strip()}")

    headings: list[str] = []
    key_lines: list[str] = []
    first_para: list[str] = []
    in_code = False

    for line in lines[body_start:]:
        s = line.strip()
        if s.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not s:
            continue
        if re.match(r"^#{1,4}\s+", s):
            if len(headings) < 8:
                headings.append(s)
        elif re.match(r"^-\s*\[[ xX]\]", s) or any(
            kw in s for kw in ("结论", "验收", "风险", "需求", "决定", "核心", "目标", "注意")
        ):
            if len(key_lines) < 5:
                key_lines.append(s[:100])
        elif len("".join(first_para)) < 140 and not s.startswith("|") and not s.startswith("---"):
            first_para.append(s)

    parts = [f"📄 {file_rel}（约{len(text)}字）"]
    if fm_lines:
        parts.append("  元信息: " + " | ".join(fm_lines[:3]))
    if headings:
        parts.append("  大纲: " + " / ".join(h.lstrip("# ") for h in headings))
    if first_para:
        parts.append("  摘要: " + " ".join(first_para)[:150])
    if key_lines:
        parts.append("  要点: " + " ; ".join(key_lines))
    return "\n".join(parts)


def load_cards_cache(cards_path: Path) -> dict[str, Any]:
    if not cards_path.exists():
        return {}
    try:
        raw = json.loads(cards_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def save_cards_cache(cards: dict[str, Any], cards_path: Path) -> None:
    try:
        cards_path.parent.mkdir(parents=True, exist_ok=True)
        cards_path.write_text(json.dumps(cards, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
