#!/usr/bin/env python3
"""Render one or more omp session JSONL transcripts into a single static HTML.

The transcript can contain secrets in commands or tool output; every string is
redacted defensively before escaping. Large tool results / thinking are capped
so the page stays offline-openable, but full tool calls and user/assistant text
remain visible. No JavaScript, no external assets.

Usage:
    python3 scripts/render_session_html.py \
        SESSION1.jsonl [SESSION2.jsonl ...] -o docs/DEVELOPMENT_CONVERSATION.html
"""
from __future__ import annotations

import argparse
import html
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED:github-token]"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "[REDACTED:github-token]"),
    (re.compile(r"sk-[A-Za-z0-9_-]{20,}"), "[REDACTED:api-key]"),
    (re.compile(r"hf_[A-Za-z0-9]{20,}"), "[REDACTED:hf-token]"),
    (re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"), "[REDACTED:slack-token]"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED:aws-key]"),
    (re.compile(r"(?i)Bearer\s+[A-Za-z0-9._~+/=-]{12,}"), "Bearer [REDACTED]"),
    (
        re.compile(
            r"(?i)\b(password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|token)"
            r"(\s*[=:]\s*)(['\"]?)([^\s'\"\\,;]{8,})\3"
        ),
        r"\1\2\3[REDACTED]\3",
    ),
    # Deployment paste format: unmatched opening quote after password=
    (re.compile(r"(?i)\b(password|passwd)\s*=\s*['\"]?[^\s'\"]+"), r"\1=[REDACTED]"),
    # Chinese Bybit demo key labels followed by the value on the next line.
    (
        re.compile(r"(?i)(API\s*密钥(?:密码)?\s*[:=]?\s*\n\s*)([A-Za-z0-9._-]{8,})"),
        r"\1[REDACTED]",
    ),
    # Bybit adapter logs its API key; redact the key in that sentence.
    (
        re.compile(r"(?i)(API key\s+)([A-Za-z0-9._-]{8,})(\s+has trading permissions)"),
        r"\1[REDACTED]\3",
    ),
    # Password mentioned in prose/backticks (e.g. "password `...`").
    (
        re.compile(r"(?i)(password[^\n]{0,40}?`)(?!\[REDACTED)([^`\n]{6,})(`)"),
        r"\1[REDACTED]\3",
    ),
    # Generic password-like tokens: capitalized word + 4 digits + optional punctuation
    # (e.g. the VPS password pasted in the deployment note).
    (
        re.compile(r"\b[A-Z][A-Za-z]{2,}\d{4}[.!@#$%^&*_-]?\b"),
        "[REDACTED:password-like]",
    ),
    # Generic mixed-case 18/36-char tokens (Bybit demo keys/secrets, random IDs).
    (
        re.compile(r"\b(?:[A-Za-z0-9]{18}|[A-Za-z0-9]{36})\b"),
        lambda m: "[REDACTED:token]" if any(c.islower() for c in m.group(0)) and any(c.isupper() for c in m.group(0)) else m.group(0),
    ),
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
        ),
        "[REDACTED:private-key]",
    ),
]


def redact(text: str) -> str:
    if not text:
        return ""
    out = str(text)
    for pattern, repl in REDACTIONS:
        out = pattern.sub(repl, out)
    return out


def cap(text: str, limit: int) -> str:
    text = str(text)
    if limit > 0 and len(text) > limit:
        return text[:limit] + f"\n... [truncated {len(text) - limit} chars; full record in source JSONL]"
    return text


def esc(text: Any, limit: int = 0) -> str:
    s = cap(redact("" if text is None else str(text)), limit)
    return html.escape(s, quote=True)


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                records.append(obj)
    return records


def fmt_ts(value: Any) -> str:
    if not value:
        return ""
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value) / 1000.0, tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.%f"
            )[:-3] + "Z"
        except Exception:
            return str(value)
    return str(value)


def text_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    return []


CSS = """
:root { --bg:#0f1216; --fg:#e6e8eb; --muted:#8b949e; --border:#2a3038; --card:#161b22;
        --user:#1f3a5f; --user-b:#58a6ff; --asst:#1c2a1f; --asst-b:#3fb950;
        --tool:#2a2440; --tool-b:#a371f7; --think:#2b2415; --think-b:#d29922; }
@media (prefers-color-scheme: light) {
  :root { --bg:#ffffff; --fg:#1f2328; --muted:#656d76; --border:#d0d7de; --card:#f6f8fa;
          --user:#ddf4ff; --user-b:#0969da; --asst:#dafbe1; --asst-b:#1a7f37;
          --tool:#fbefff; --tool-b:#8250df; --think:#fff8c5; --think-b:#9a6700; }
}
* { box-sizing: border-box; }
body { margin:0; padding:24px; font-family:-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
       background:var(--bg); color:var(--fg); line-height:1.5; }
a { color:inherit; }
.wrap { max-width:1180px; margin:0 auto; }
h1 { font-size:22px; margin:0 0 8px; }
h2 { font-size:17px; margin:0 0 8px; }
.muted { color:var(--muted); font-size:12px; }
.hero { background:var(--card); border:1px solid var(--border); border-radius:8px; padding:16px 18px; margin-bottom:16px; }
.toc { background:var(--card); border:1px solid var(--border); border-radius:8px; padding:12px 18px; margin:16px 0; }
.toc ol { margin:6px 0 0; padding-left:22px; font-size:13px; }
.session { margin:26px 0 8px; padding-top:8px; border-top:1px solid var(--border); }
.session-meta { color:var(--muted); font-size:12px; margin:0 0 12px; word-break:break-all; }
.msg { border:1px solid var(--border); border-radius:8px; padding:12px 14px; margin:10px 0; background:var(--card); }
.msg.user { border-left:4px solid var(--user-b); background:linear-gradient(90deg,var(--user),transparent 60%); }
.msg.assistant { border-left:4px solid var(--asst-b); background:linear-gradient(90deg,var(--asst),transparent 60%); }
.msg.tool { border-left:4px solid var(--tool-b); background:linear-gradient(90deg,var(--tool),transparent 60%); }
.role { font-weight:700; font-size:13px; margin:0 0 6px; display:block; }
.role.user { color:var(--user-b); } .role.assistant { color:var(--asst-b); }
.role.toolResult, .role.toolCall { color:var(--tool-b); }
.role.thinking { color:var(--think-b); }
.ts { color:var(--muted); font-size:11px; font-weight:400; margin-left:10px; }
pre { white-space:pre-wrap; word-break:break-word; margin:8px 0; padding:10px 12px; background:rgba(127,127,127,0.08);
      border-radius:6px; font-size:12.5px; line-height:1.5; overflow-x:auto; }
details { margin:6px 0; }
details > summary { cursor:pointer; padding:4px 0; }
details > summary pre { display:none; }
details[open] > summary pre { display:block; }
.footer { color:var(--muted); font-size:12px; margin-top:30px; padding-top:12px; border-top:1px solid var(--border); }
"""


def render_session(path: Path, index: int, caps: dict[str, int]) -> tuple[str, dict[str, Any]]:
    records = load_jsonl(path)
    title = path.stem
    sess_meta: dict[str, Any] = {}
    model = ""
    messages: list[tuple[str, dict[str, Any]]] = []
    for rec in records:
        rtype = rec.get("type")
        if rtype == "title" and rec.get("title"):
            title = str(rec["title"])
        elif rtype == "session":
            sess_meta = rec
        elif rtype == "model_change" and rec.get("model"):
            model = str(rec["model"])
        elif rtype == "message":
            msg = rec.get("message") or {}
            role = str(msg.get("role") or "assistant")
            messages.append((fmt_ts(rec.get("timestamp")), msg))
    user_turn = 0
    asst_turn = 0
    parts: list[str] = []
    counts = {"user": 0, "assistant": 0, "toolResult": 0, "toolCall": 0, "thinking": 0}
    for ts, msg in messages:
        role = str(msg.get("role") or "assistant")
        blocks = text_blocks(msg.get("content"))
        if role == "user":
            user_turn += 1
            asst_turn = user_turn
            text_parts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
            body = "\n\n".join(str(t) for t in text_parts if str(t).strip())
            if not body.strip():
                continue
            counts["user"] += 1
            parts.append(
                f'<div class="msg user" id="s{index}-u{user_turn}">'
                f'<span class="role user">USER #{user_turn}<span class="ts">{esc(ts)}</span></span>'
                f'<pre>{esc(body, caps["text"])}</pre></div>'
            )
            continue
        if role == "toolResult":
            texts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
            body = "\n".join(str(t) for t in texts)
            counts["toolResult"] += 1
            first = " ".join(body.strip().split())[:100]
            parts.append(
                f'<div class="msg tool">'
                f'<details><summary class="role toolResult">结果 (toolResult, {len(body)} chars)'
                f'{(" — " + esc(first, 120)) if first else ""}'
                f'<span class="ts">{esc(ts)}</span></summary>'
                f'<pre>{esc(body, caps["tool"])}</pre></details></div>'
            )
            continue
        # Assistant (or unusual role with text/tool blocks)
        asst_turn = max(asst_turn, 1)
        pieces: list[str] = []
        has_content = False
        for b in blocks:
            btype = b.get("type")
            if btype == "thinking":
                txt = str(b.get("thinking", ""))
                if txt.strip():
                    counts["thinking"] += 1
                    has_content = True
                    pieces.append(
                        f'<details><summary class="role thinking">thinking ({len(txt)} chars)</summary>'
                        f'<pre>{esc(txt, caps["thinking"])}</pre></details>'
                    )
            elif btype == "text":
                txt = str(b.get("text", ""))
                if txt.strip() and txt.strip() != ".":
                    has_content = True
                    pieces.append(f'<pre>{esc(txt, caps["text"])}</pre>')
            elif btype == "toolCall":
                counts["toolCall"] += 1
                has_content = True
                name = str(b.get("name") or "tool")
                intent = str(b.get("intent") or "")
                args = b.get("arguments")
                args_text = json.dumps(args, ensure_ascii=False, indent=2) if args is not None else ""
                summary = f"call {name}" + (f" — {intent}" if intent else "")
                pieces.append(
                    f'<details><summary class="role toolCall">{esc(summary)}</summary>'
                    f'<pre>{esc(args_text, caps["args"])}</pre></details>'
                )
        if not has_content:
            continue
        counts["assistant"] += 1
        parts.append(
            f'<div class="msg assistant" id="s{index}-t{asst_turn}">'
            f'<span class="role assistant">assistant<span class="ts">{esc(ts)}</span></span>'
            + "".join(pieces) + "</div>"
        )
    meta = {
        "index": index,
        "title": title,
        "source": path.name,
        "session_id": sess_meta.get("id", ""),
        "started": sess_meta.get("timestamp", ""),
        "cwd": sess_meta.get("cwd", ""),
        "model": model,
        "messages": len(messages),
        "counts": counts,
        "parts": "".join(parts),
    }
    return meta["parts"], meta


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("sessions", nargs="+", type=Path)
    ap.add_argument("-o", "--out", type=Path, required=True)
    ap.add_argument("--title", default="SMC_v4 Bybit E2E workspace development conversation")
    ap.add_argument("--cap-tool", type=int, default=5000)
    ap.add_argument("--cap-thinking", type=int, default=1800)
    ap.add_argument("--cap-text", type=int, default=20000)
    ap.add_argument("--cap-args", type=int, default=8000)
    args = ap.parse_args()
    caps = {
        "tool": args.cap_tool,
        "thinking": args.cap_thinking,
        "text": args.cap_text,
        "args": args.cap_args,
    }
    metas: list[dict[str, Any]] = []
    sessions_html: list[str] = []
    for idx, path in enumerate(args.sessions, start=1):
        parts, meta = render_session(path, idx, caps)
        metas.append(meta)
        sessions_html.append(
            f'<section class="session" id="session-{idx}">'
            f'<h2>{idx}. {esc(meta["title"])}</h2>'
            f'<p class="session-meta">source: {esc(meta["source"])} · session: {esc(meta["session_id"])} · '
            f'started: {esc(meta["started"])} · model: {esc(meta["model"])} · cwd: {esc(meta["cwd"])}<br>'
            f'messages: {meta["messages"]} (user {meta["counts"]["user"]}, assistant {meta["counts"]["assistant"]}, '
            f'toolCall {meta["counts"]["toolCall"]}, toolResult {meta["counts"]["toolResult"]}, '
            f'thinking {meta["counts"]["thinking"]}) · caps: tool={caps["tool"]}, thinking={caps["thinking"]}, '
            f'text={caps["text"]}, args={caps["args"]}</p>'
            f'{meta["parts"]}</section>'
        )
    toc = "".join(
        f'<li><a href="#session-{m["index"]}">{esc(m["title"])}</a> '
        f'<span class="muted">({esc(m["source"])}, {m["messages"]} messages)</span></li>'
        for m in metas
    )
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    html_out = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(args.title)}</title>
<style>{CSS}</style>
</head>
<body><div class="wrap">
<div class="hero">
<h1>{esc(args.title)}</h1>
<p class="muted">Generated {generated} from omp session JSONL transcripts. Static self-contained HTML; no external scripts or assets. Secrets are redacted; long tool/thinking blocks are collapsed and capped. Tool calls show intent/arguments and results; assistant text and user messages are preserved.</p>
<p class="muted">Regenerate with: <code>python3 scripts/render_session_html.py &lt;session.jsonl&gt; ... -o docs/DEVELOPMENT_CONVERSATION.html</code></p>
</div>
<div class="toc"><strong>目录</strong><ol>{toc}</ol></div>
{''.join(sessions_html)}
<div class="footer">End of transcript export. Full unredacted records remain in the local omp session store; this HTML is the sanitized development record for the repository.</div>
</div></body></html>
"""
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(html_out, encoding="utf-8")
    print(f"wrote {args.out} ({len(html_out):,} chars, {len(metas)} sessions)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
