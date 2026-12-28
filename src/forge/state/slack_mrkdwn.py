"""Pure stdlib Markdown-to-Slack mrkdwn conversion and section splitting helpers."""
from __future__ import annotations

from collections.abc import Sequence
import re

_MAX_SECTION_TEXT = 3000
_FENCE_OPEN = re.compile(r"^([ \t]{0,3})((?:[-*+•]|\d+[.)])[ \t]+)?(`{3,}|~{3,})(.*)$")
_TRIPLE_TICK_RUN = re.compile(r"`{3,}")
_SLACK_TOKEN = re.compile(r"<(?:[@#!][^>\n]+|(?:https?|mailto):[^>\n]+)>")
_LABELED_SLACK_LINK = re.compile(r"<(?:https?|mailto):[^|>\n]+\|([^>\n]+)>")
_MD_LINK_SCHEME = re.compile(r"\(((?:https?|mailto):)")
_MD_BOLD = re.compile(r"\*\*(?=\S)([^\n]*?\S)\*\*")
_SLACK_EMPHASIS = re.compile(
    r"(?<![A-Za-z0-9*])\*(?=[^*\s])(?:[^*\n]*?[^*\s])?\*(?![A-Za-z0-9*])"
    r"|(?<![A-Za-z0-9_])_(?=[^_\s])(?:[^_\n]*?[^_\s])?_(?![A-Za-z0-9_])"
    r"|(?<![A-Za-z0-9~])~(?=[^~\s])(?:[^~\n]*?[^~\s])?~(?![A-Za-z0-9~])"
)
_MD_HEADING = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+(.+?)[ \t]*$", re.MULTILINE)
_MD_BULLET = re.compile(r"^([ \t]*)[-*][ \t]+", re.MULTILINE)
_BLANK_LINE = re.compile(r"\r?\n[ \t]*\r?\n")
_PLACEHOLDER = re.compile(r"\x00FORGE_TK_(\d+)\x00")


def _scan_fenced_blocks(text: str) -> list[tuple[int, int, str, str, int]]:
    """Return (start, end, open_line, close_fence, close_line_start) for fenced code blocks."""
    blocks: list[tuple[int, int, str, str, int]] = []
    pos = 0
    fence_start = -1
    open_line = ""
    close_fence = ""
    close_re: re.Pattern[str] | None = None
    for line in text.splitlines(keepends=True):
        line_start = pos
        pos += len(line)
        body = line.rstrip("\r\n")
        if close_re is None:
            match = _FENCE_OPEN.match(body)
            if not match:
                continue
            indent, prefix, fence, info = match.groups()
            if fence[0] == "`" and "`" in info:
                continue
            prefix = prefix or ""
            skip = len(indent) + len(prefix) if prefix else 0
            fence_start = line_start + skip
            raw_open = line[skip:]
            open_line = raw_open if raw_open.endswith("\n") else f"{raw_open}\n"
            close_fence = fence if prefix else f"{indent}{fence}"
            max_indent = len((indent + prefix).expandtabs(4)) + 3 if prefix else 3
            close_re = re.compile(
                rf"^[ \t]{{0,{max_indent}}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*$"
            )
        elif close_re.match(body):
            blocks.append((fence_start, line_start + len(body), open_line, close_fence, line_start))
            close_re = None
    if close_re is not None:
        blocks.append((fence_start, len(text), open_line, close_fence, len(text)))
    return blocks


def _find_matching_backticks(text: str, start: int, end: int, length: int) -> int:
    pos = start
    while pos < end:
        found = text.find("`", pos, end)
        if found == -1:
            return -1
        run_end = found
        while run_end < end and text[run_end] == "`":
            run_end += 1
        if run_end - found == length:
            return found
        pos = run_end
    return -1


def _scan_inline_protected(text: str) -> list[tuple[int, int]]:
    """Return (start, end) spans for inline code spans (1+ backticks) and Slack tokens."""
    spans: list[tuple[int, int]] = []
    n = len(text)
    i = 0
    while i < n:
        next_tick = text.find("`", i)
        next_lt = text.find("<", i)
        if next_tick == -1 and next_lt == -1:
            break
        if next_tick != -1 and (next_lt == -1 or next_tick < next_lt):
            tick_end = next_tick
            while tick_end < n and text[tick_end] == "`":
                tick_end += 1
            blank = _BLANK_LINE.search(text, tick_end)
            para_end = blank.start() if blank else n
            close_pos = _find_matching_backticks(text, tick_end, para_end, tick_end - next_tick)
            if close_pos != -1:
                span_end = close_pos + (tick_end - next_tick)
                spans.append((next_tick, span_end))
                i = span_end
            else:
                i = tick_end
        else:
            match = _SLACK_TOKEN.match(text, next_lt)
            if match:
                spans.append((match.start(), match.end()))
                i = match.end()
            else:
                i = next_lt + 1
    return spans


def _convert_md_links(text: str, saved: Sequence[str] = ()) -> str:
    """Convert [label](url) links (balanced brackets/parens) to escaped Slack <url|label>."""
    if "](" not in text:
        return text
    parts: list[str] = []
    cursor = 0
    search_from = 0
    n = len(text)
    while search_from < n:
        open_pos = text.find("[", search_from)
        if open_pos == -1:
            break
        pos = open_pos + 1
        b_depth = 1
        close_bracket = -1
        while pos < n:
            ch = text[pos]
            if ch in "\r\n":
                break
            if ch == "\\" and pos + 1 < n and text[pos + 1] in "[]\\":
                pos += 2
                continue
            if ch == "[":
                b_depth += 1
            elif ch == "]":
                b_depth -= 1
                if b_depth == 0:
                    close_bracket = pos
                    break
            pos += 1
        scheme = (
            _MD_LINK_SCHEME.match(text, close_bracket + 1)
            if close_bracket > open_pos + 1
            else None
        )
        if not scheme:
            search_from = open_pos + 1
            continue
        pos = scheme.end()
        depth = 0
        close_pos = -1
        while pos < n:
            ch = text[pos]
            if ch.isspace() or ch in "<>":
                break
            if ch == "(":
                depth += 1
            elif ch == ")":
                if depth == 0:
                    close_pos = pos
                    break
                depth -= 1
            pos += 1
        if close_pos != -1:
            url = text[scheme.start(1):close_pos]
            raw_label = text[open_pos + 1:close_bracket]
            moved = [
                m.group(0) for m in _PLACEHOLDER.finditer(raw_label)
                if any(ch in saved[int(m.group(1))] for ch in "<>")
            ] if saved and "\x00FORGE_TK_" in raw_label else []
            if moved:
                raw_label = _PLACEHOLDER.sub(
                    lambda m, moved=moved: "" if m.group(0) in moved else m.group(0),
                    raw_label,
                )
                raw_label = re.sub(r"[ \t]{2,}", " ", raw_label).strip()
            label = raw_label.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            link = f"<{url}|{label}>" if label else f"<{url}>"
            if moved:
                link = f"{link} {' '.join(moved)}"
            parts.append(text[cursor:open_pos])
            parts.append(link)
            cursor = close_pos + 1
            search_from = cursor
        else:
            search_from = open_pos + 1
    if not parts:
        return text
    parts.append(text[cursor:])
    return "".join(parts)


def _scan_split_protected(text: str) -> list[tuple[int, int]]:
    """Return inline code, Slack token, and emphasis spans for safe section splitting."""
    spans = _scan_inline_protected(text)
    if "*" not in text and "_" not in text and "~" not in text:
        return spans
    if spans:
        chars = list(text)
        for start, end in spans:
            chars[start:end] = ["\x01"] * (end - start)
        masked = "".join(chars)
    else:
        masked = text
    spans.extend((m.start(), m.end()) for m in _SLACK_EMPHASIS.finditer(masked))
    spans.sort(key=lambda s: (s[0], -s[1]))
    return spans


def _visible_body_text(body: str) -> str:
    """Return visible body text, hiding URL destinations of labeled Markdown/Slack links."""
    converted = markdown_to_mrkdwn(body)
    fenced = _scan_fenced_blocks(converted)
    parts: list[str] = []
    cursor = 0
    for start, end, _ol, _cf, _cls in fenced + [(len(converted), len(converted), "", "", len(converted))]:
        if start > cursor:
            seg = converted[cursor:start]
            pos = 0
            for t_start, t_end in _scan_inline_protected(seg):
                parts.append(seg[pos:t_start])
                tok = seg[t_start:t_end]
                parts.append(tok if tok.startswith("`") else _LABELED_SLACK_LINK.sub(r"\1", tok))
                pos = t_end
            parts.append(seg[pos:])
        parts.append(converted[start:end])
        cursor = end
    return "".join(parts)


def _escape_triple_ticks(text: str) -> str:
    if "```" not in text:
        return text
    return _TRIPLE_TICK_RUN.sub(lambda m: "\u200b".join(m.group(0)), text)


def _normalize_fenced_block(
    raw: str,
    open_line: str,
    close_line_start: int,
    block_start: int,
) -> str:
    open_body = open_line.rstrip("\r\n")
    match = _FENCE_OPEN.match(open_body)
    if not match:
        return raw
    fence = match.group(3)
    raw_open_len = min(len(open_line), len(raw))
    rel_close = close_line_start - block_start
    closed = 0 <= rel_close < len(raw)
    inner = raw[raw_open_len:rel_close] if closed else raw[raw_open_len:]
    escaped_inner = _escape_triple_ticks(inner)
    if fence[0] == "`" and len(fence) == 3:
        if escaped_inner == inner:
            return raw
        suffix = raw[rel_close:] if closed else ""
        return f"{raw[:raw_open_len]}{escaped_inner}{suffix}"
    open_nl = open_line[len(open_body):]
    if not escaped_inner:
        return "```\n```"
    if closed:
        return f"```{open_nl}{escaped_inner}```"
    sep = "" if escaped_inner.endswith("\n") else (open_nl or "\n")
    return f"```{open_nl}{escaped_inner}{sep}```"


def _normalize_inline_code(raw: str) -> str:
    open_len = 0
    while open_len < len(raw) and raw[open_len] == "`":
        open_len += 1
    if open_len <= 1 or len(raw) < 2 * open_len:
        return raw
    inner = raw[open_len:-open_len]
    if len(inner) >= 2 and inner[0] == " " and inner[-1] == " " and inner.strip(" "):
        inner = inner[1:-1]
    if "`" not in inner:
        return f"`{inner}`"
    inner = _escape_triple_ticks(inner)
    if inner.startswith("`") or inner.endswith("`"):
        inner = f" {inner} "
    return f"```{inner}```"


def markdown_to_mrkdwn(text: str) -> str:
    """Convert standard Markdown to Slack mrkdwn while preserving code and Slack tokens."""
    if not text:
        return text
    saved: list[str] = []

    def stash(token: str) -> str:
        idx = len(saved)
        saved.append(token)
        return f"\x00FORGE_TK_{idx}\x00"

    def stash_spans(segment: str, spans: list[tuple[int, int]]) -> str:
        if not spans:
            return segment
        out: list[str] = []
        cursor = 0
        for start, end in spans:
            out.append(segment[cursor:start])
            token = segment[start:end]
            if token.startswith("`"):
                token = _normalize_inline_code(token)
            out.append(stash(token))
            cursor = end
        out.append(segment[cursor:])
        return "".join(out)

    def heading_to_bold(match: re.Match[str]) -> str:
        inner = _MD_BOLD.sub(r"\1", match.group(1)).strip()
        if not inner:
            return match.group(0)
        if inner.startswith("*") and inner.endswith("*") and len(inner) > 2 and "*" not in inner[1:-1]:
            return inner
        return f"*{inner}*"

    fenced = _scan_fenced_blocks(text)
    parts: list[str] = []
    cursor = 0
    for start, end, open_line, _close_fence, close_line_start in fenced:
        gap = text[cursor:start]
        if gap:
            parts.append(stash_spans(gap, _scan_inline_protected(gap)))
        parts.append(
            stash(_normalize_fenced_block(text[start:end], open_line, close_line_start, start))
        )
        cursor = end
    tail = text[cursor:]
    if tail:
        parts.append(stash_spans(tail, _scan_inline_protected(tail)))

    converted = "".join(parts)
    converted = _convert_md_links(converted, saved)
    converted = _MD_HEADING.sub(heading_to_bold, converted)
    converted = _MD_BOLD.sub(r"*\1*", converted)
    converted = _MD_BULLET.sub(r"\1• ", converted)
    if saved:
        converted = _PLACEHOLDER.sub(lambda m: saved[int(m.group(1))], converted)
    return converted


def _find_safe_cut(
    text: str,
    limit: int,
    protected: list[tuple[int, int]],
) -> tuple[int, int]:
    text_len = len(text)
    for sep in ("\n\n", "\n", " "):
        sep_len = len(sep)
        search_end = min(limit + sep_len, text_len)
        while search_end > 0:
            pos = text.rfind(sep, 0, search_end)
            if pos <= 0:
                break
            blocking = [
                start for start, end in protected
                if start < pos < end or start < pos + sep_len < end
            ]
            if not blocking:
                return pos, sep_len
            search_end = min(blocking)
    return -1, 0


def _split_inline_code_chunk(
    remaining: str,
    limit: int,
    span_end: int,
) -> tuple[str, str]:
    tick_len = 0
    while tick_len < span_end and remaining[tick_len] == "`":
        tick_len += 1
    delim = remaining[:tick_len]
    inner_start = tick_len
    inner_end = span_end - tick_len
    max_inner_end = limit - tick_len
    if max_inner_end <= inner_start or tick_len == 0:
        return remaining[:limit], remaining[limit:]
    search_limit = min(max_inner_end + 1, inner_end)
    for sep in ("\n", " "):
        pos = remaining.rfind(sep, inner_start, search_limit)
        while pos > inner_start:
            if pos + 1 < inner_end and (
                tick_len == 1
                or (remaining[pos - 1] != "`" and remaining[pos + 1] != "`")
            ):
                return f"{remaining[:pos]}{delim}", f"{delim}{remaining[pos + 1:]}"
            pos = remaining.rfind(sep, inner_start, pos)
    cut = max_inner_end
    if tick_len > 1:
        while cut > inner_start and (remaining[cut - 1] == "`" or remaining[cut] == "`"):
            cut -= 1
        if cut <= inner_start:
            cut = max_inner_end
    return f"{remaining[:cut]}{delim}", f"{delim}{remaining[cut:]}"


def _split_fenced_chunk(
    remaining: str,
    limit: int,
    f_start: int,
    open_line: str,
    close_fence: str,
    close_line_start: int,
) -> tuple[str, str]:
    inner_start = f_start + len(open_line)
    close_suffix = f"\n{close_fence}"
    max_inner_end = limit - len(close_suffix)
    if max_inner_end <= inner_start:
        if f_start > 0:
            cut_before = f_start
            while cut_before > 0 and remaining[cut_before - 1] in "\r\n":
                cut_before -= 1
            if cut_before > 0:
                return remaining[:cut_before], remaining[f_start:]
        return remaining[:limit], remaining[limit:]

    search_limit = min(max_inner_end + 1, close_line_start)
    pos = remaining.rfind("\n", inner_start, search_limit)
    if pos != -1 and pos + 1 < close_line_start:
        return f"{remaining[:pos]}{close_suffix}", f"{open_line}{remaining[pos + 1:]}"

    cut = min(max_inner_end, close_line_start - 1) if close_line_start > inner_start else max_inner_end
    if cut <= inner_start:
        cut = max_inner_end
    return f"{remaining[:cut]}{close_suffix}", f"{open_line}{remaining[cut:]}"


def _split_section_text(text: str, limit: int = _MAX_SECTION_TEXT) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        fenced = _scan_fenced_blocks(remaining)
        inside_fence = next(
            (block for block in fenced if block[0] < limit < block[1]),
            None,
        )
        if inside_fence is not None:
            f_start, f_end, open_line, close_fence, close_line_start = inside_fence
            if f_start > 0 and (f_end - f_start <= limit or f_start > limit // 2):
                cut_before = next_start = f_start
                if remaining[cut_before - 1] not in "\r\n":
                    line_start = remaining.rfind("\n", 0, cut_before)
                    if line_start != -1:
                        cut_before = next_start = line_start + 1
                while cut_before > 0 and remaining[cut_before - 1] in "\r\n":
                    cut_before -= 1
                if cut_before > 0:
                    chunks.append(remaining[:cut_before])
                    remaining = remaining[next_start:]
                    continue
            chunk, remaining = _split_fenced_chunk(
                remaining, limit, f_start, open_line, close_fence, close_line_start,
            )
            chunks.append(chunk)
            continue

        protected: list[tuple[int, int]] = []
        cursor = 0
        for f_start, f_end, _ol, _cf, _cls in fenced:
            if f_start > limit:
                break
            gap = remaining[cursor:f_start]
            if gap:
                protected.extend((cursor + s, cursor + e) for s, e in _scan_split_protected(gap))
            protected.append((f_start, f_end))
            cursor = f_end
        if cursor <= limit:
            tail = remaining[cursor:]
            if tail:
                protected.extend((cursor + s, cursor + e) for s, e in _scan_split_protected(tail))

        cut, sep_len = _find_safe_cut(remaining, limit, protected)
        if cut <= 0:
            crossing = next(
                (span for span in protected if span[0] <= limit < span[1]),
                None,
            )
            if crossing is not None:
                c_start, c_end = crossing
                if c_start > 0:
                    chunks.append(remaining[:c_start])
                    remaining = remaining[c_start:]
                    continue
                if remaining.startswith("`"):
                    chunk, remaining = _split_inline_code_chunk(remaining, limit, c_end)
                    chunks.append(chunk)
                    continue
            chunks.append(remaining[:limit])
            remaining = remaining[limit:]
        else:
            chunks.append(remaining[:cut])
            remaining = remaining[cut + sep_len:]
    if remaining:
        chunks.append(remaining)
    return chunks
