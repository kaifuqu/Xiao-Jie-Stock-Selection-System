# -*- coding: utf-8 -*-
"""docs/*.md -> docs/*.html（设计版）-> docs/*.pdf（headless Chrome 打印）。

用法（项目根 D:\\xiaojie）：
    .\\_pyenv\\venv\\Scripts\\python.exe tools\\build_docs.py            # 构建全部
    .\\_pyenv\\venv\\Scripts\\python.exe tools\\build_docs.py --only wp  # 只白皮书
    .\\_pyenv\\venv\\Scripts\\python.exe tools\\build_docs.py --no-pdf   # 只出 HTML

为什么要有这个脚本：docs 下的 HTML / PDF 是给人和打印用的设计版，早先靠手工维护，
很快就和 Markdown 原文脱节（少章节、少小节、数字对不上）。现在以 Markdown 为唯一
事实源，HTML 与 PDF 一律由本脚本生成，改完 .md 重跑一次即可。
"""
from __future__ import annotations

import sys as _sys
for _stream in (_sys.stdout, _sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(ROOT, "docs")

DOCS_MAP = {
    "wp": {
        "md": "WHITEPAPER.md",
        "html": "小杰选股系统-白皮书.html",
        "pdf": "小杰选股系统-白皮书.pdf",
        "kicker": "TECHNICAL WHITEPAPER",
        "tagline": "为什么这样设计 · 当前状态 · 已知限制 —— 每个数字可追溯，每个样本够不够都明说。",
    },
    "dg": {
        "md": "DEVELOPER_GUIDE.md",
        "html": "小杰选股系统-开发指南.html",
        "pdf": "小杰选股系统-开发指南.pdf",
        "kicker": "DEVELOPER GUIDE",
        "tagline": "怎么改 · 怎么测 · 怎么加战法 · 怎么发布 · 怎么回滚 —— 每个坑都标在前面。",
    },
}

PALETTE = [
    "#2563eb", "#14b8a6", "#8b5cf6", "#f59e0b", "#ec4899", "#10b981", "#0ea5e9",
    "#ef4444", "#7c3aed", "#db2777", "#0369a1", "#78350f", "#dc2626", "#475569",
]

CSS = r"""
:root{
  --ink:#1b2437; --ink2:#475069; --line:#e3e8f2; --soft:#f5f7fc;
  --blue:#2563eb; --amber:#f59e0b; --red:#ef4444; --green:#10b981;
  --purple:#8b5cf6; --teal:#14b8a6; --slate:#64748b;
}
*{box-sizing:border-box;margin:0;padding:0}
html{scroll-behavior:smooth}
body{font-family:"Microsoft YaHei","PingFang SC","Segoe UI",system-ui,sans-serif;color:var(--ink);background:var(--soft);line-height:1.78;font-size:15px}
code,pre,.mono{font-family:"Cascadia Code","Consolas","JetBrains Mono",monospace}

#pbar{position:fixed;top:0;left:0;height:4px;background:linear-gradient(90deg,var(--blue),var(--purple),var(--red));width:0;z-index:999}

#toc{position:fixed;top:0;left:0;bottom:0;width:274px;background:#10182b;color:#cbd5e1;overflow-y:auto;padding:26px 18px 60px;z-index:50}
#toc h2{font-size:15px;color:#fff;letter-spacing:2px;margin-bottom:4px}
#toc .sub{font-size:11px;color:#64748b;margin-bottom:18px}
#toc .grp{font-size:10.5px;color:#475569;letter-spacing:2px;margin:16px 8px 4px}
#toc a{display:block;color:#94a3b8;text-decoration:none;font-size:13px;padding:6px 10px;border-radius:8px;margin:1px 0;border-left:3px solid transparent;transition:.15s}
#toc a:hover{background:#1c2740;color:#fff}
#toc a.on{background:#1c2740;color:#fff;border-left-color:var(--amber)}
#toc .dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:8px;vertical-align:1px}
#toc a .s{display:block;font-size:10.5px;color:#64748b;letter-spacing:1px;margin-left:16px}

main{margin-left:274px;padding:0 0 100px}
.wrap{max-width:1024px;margin:0 auto;padding:0 34px}

.hero{background:linear-gradient(135deg,#0f172a 0%,#1e3a8a 45%,#6d28d9 100%);color:#fff;padding:74px 34px 56px;position:relative;overflow:hidden}
.hero::before{content:"";position:absolute;right:-140px;top:-140px;width:420px;height:420px;border-radius:50%;background:radial-gradient(circle,rgba(245,158,11,.25),transparent 65%)}
.hero::after{content:"";position:absolute;left:-120px;bottom:-180px;width:440px;height:440px;border-radius:50%;background:radial-gradient(circle,rgba(20,184,166,.18),transparent 65%)}
.hero .inner{max-width:1024px;margin:0 auto;position:relative;z-index:2}
.hero .kicker{display:inline-block;background:rgba(255,255,255,.14);border:1px solid rgba(255,255,255,.3);padding:4px 14px;border-radius:99px;font-size:12.5px;letter-spacing:3px;margin-bottom:20px}
.hero h1{font-size:42px;line-height:1.25;margin-bottom:12px;font-weight:800}
.hero h1 span{background:linear-gradient(90deg,#fbbf24,#f472b6);-webkit-background-clip:text;background-clip:text;color:transparent}
.hero .lead{font-size:15.5px;color:#c7d2fe;max-width:780px;margin-bottom:24px}
.hero .meta-row{display:flex;flex-wrap:wrap;gap:10px}
.hero .meta-chip{background:rgba(255,255,255,.1);border:1px solid rgba(255,255,255,.22);border-radius:10px;padding:8px 14px;font-size:12.5px;color:#e0e7ff}
.hero .meta-chip b{color:#fff}

.ch{margin-top:62px}
.ch-head{display:flex;align-items:center;gap:16px;padding-bottom:14px;border-bottom:3px solid;margin-bottom:24px}
.ch-num{flex:none;width:52px;height:52px;border-radius:14px;display:flex;align-items:center;justify-content:center;font-size:20px;font-weight:800;color:#fff;box-shadow:0 6px 16px rgba(0,0,0,.14)}
.ch-title{font-size:26px;font-weight:800;letter-spacing:.5px}
.ch-title small{display:block;font-size:12.5px;font-weight:500;color:var(--ink2);letter-spacing:2px;margin-top:2px}

h3{font-size:18.5px;margin:34px 0 12px;color:var(--ink);display:flex;align-items:center;gap:10px}
h3::before{content:"";width:8px;height:22px;border-radius:4px;background:var(--ch,#2563eb);flex:none}
h4{font-size:15.5px;margin:20px 0 8px;color:var(--ch,#1e3a8a)}
p{margin:10px 0}
ul,ol{margin:10px 0 10px 22px}
li{margin:5px 0}
a{color:var(--blue)}
b,strong{color:#0b1220}

.tbl{width:100%;border-collapse:separate;border-spacing:0;margin:16px 0;font-size:13.8px;background:#fff;border:1px solid var(--line);border-radius:12px;overflow:hidden;box-shadow:0 2px 10px rgba(23,37,84,.05)}
.tbl th{background:var(--ch,#1e3a8a);color:#fff;text-align:left;padding:10px 13px;font-weight:600;font-size:13px;letter-spacing:.5px}
.tbl td{padding:9px 13px;border-top:1px solid var(--line);vertical-align:top}
.tbl tr:nth-child(even) td{background:#f8fafd}
.tbl code{background:#eef2ff;color:#3730a3;padding:1px 6px;border-radius:6px;font-size:12.5px}

.box{border-radius:12px;padding:14px 18px;margin:16px 0;font-size:14px;border:1px solid;position:relative}
.box b.t{display:block;font-size:13px;letter-spacing:1px;margin-bottom:4px}
.box.tip{background:#ecfdf5;border-color:#a7f3d0}.box.tip b.t{color:#047857}
.box.warn{background:#fffbeb;border-color:#fde68a}.box.warn b.t{color:#92400e}
.box.danger{background:#fef2f2;border-color:#fecaca}.box.danger b.t{color:#b91c1c}
.box.note{background:#eff6ff;border-color:#bfdbfe}.box.note b.t{color:#1d4ed8}
.box.info{background:#f5f3ff;border-color:#ddd6fe}.box.info b.t{color:#6d28d9}

pre{background:#0f172a;color:#e2e8f0;padding:16px 18px;border-radius:12px;overflow-x:auto;font-size:13px;line-height:1.7;margin:14px 0;border:1px solid #1e293b}
pre .c{color:#64748b}pre .g{color:#34d399}pre .y{color:#fbbf24}pre .r{color:#f87171}

hr.sep{border:0;height:1px;background:var(--line);margin:34px 0}

/* ---------- 打印版目录（屏幕上隐藏，PDF 里单独成页） ---------- */
.print-toc{display:none}
.print-toc h2{font-size:22px;margin-bottom:6px;letter-spacing:2px}
.print-toc .pt-sub{color:var(--slate);font-size:12px;margin-bottom:18px}
.print-toc ol{list-style:none;margin:0;padding:0}
.print-toc li{display:flex;align-items:baseline;gap:10px;padding:7px 0;border-bottom:1px dashed var(--line);font-size:14.5px}
.print-toc li .n{flex:none;width:34px;color:#fff;background:var(--c,#2563eb);border-radius:6px;text-align:center;font-size:12px;font-weight:700;padding:2px 0}
.print-toc li .t{font-weight:700}
.print-toc li .s{color:var(--slate);font-size:12px}
.print-toc .foot{margin-top:22px;font-size:12px;color:var(--slate);line-height:1.9}
.lead-note{margin-top:-6px}
footer{margin-top:70px;padding:26px 34px;background:#10182b;color:#94a3b8;font-size:12.5px}
footer .wrap{display:flex;justify-content:space-between;flex-wrap:wrap;gap:10px}

@media(max-width:1100px){#toc{display:none}main{margin-left:0}}
@media print{
  *{-webkit-print-color-adjust:exact !important;print-color-adjust:exact !important}
  @page{margin:13mm 11mm}
  #toc,#pbar{display:none}
  main{margin-left:0;padding:0}
  body{background:#fff;font-size:11.5px}
  .wrap{max-width:none;padding:0}
  .hero{padding:38px 20px;page-break-after:always}
  .hero h1{font-size:31px}
  .print-toc{display:block;page-break-after:always;padding-top:6px}
  .ch{page-break-before:always;margin-top:0}
  .ch-head{page-break-after:avoid}
  .tbl{box-shadow:none;page-break-inside:auto;font-size:10.6px}
  .tbl th{font-size:10.4px;padding:7px 9px}
  .tbl td{padding:6px 9px}
  .tbl tr{page-break-inside:avoid}
  .box,.law,.card,.ev{page-break-inside:avoid}
  h3,h4{page-break-after:avoid}
  pre{white-space:pre-wrap;word-break:break-all;font-size:10.5px}
  p,li{orphans:2;widows:2}
}
"""

CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def _mix(hex_color, target="#ffffff", ratio=0.45):
    """把颜色往目标色混合，用于章节编号的渐变（同色渐变看起来像纯色块）。"""
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    tr, tg, tb = int(target[1:3], 16), int(target[3:5], 16), int(target[5:7], 16)
    r = int(r + (tr - r) * ratio)
    g = int(g + (tg - g) * ratio)
    b = int(b + (tb - b) * ratio)
    return "#%02x%02x%02x" % (r, g, b)


def esc(text: str) -> str:
    # 【V32.2】容忍非字符串输入：section 元组的 num 可能是 int（如 "一·补" 章解析出 0），
    # 旧实现直接 text.replace 会抛 AttributeError 把整个构建打挂。
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


CODE_TOKEN = "\x00%d\x00"


HTML_BY_MD = {v["md"]: v["html"] for v in DOCS_MAP.values()}


def _link_target(url: str) -> str:
    """指向有 HTML 产物的 Markdown 时（白皮书/开发指南），改成指向 HTML。

    其它 .md 一律保持原样：它们没有排版版，指向 Markdown 才是对的。
    """
    if url.startswith(("http://", "https://", "#", "mailto:")):
        return url
    base, _, frag = url.partition("#")
    name = os.path.basename(base)
    if name in HTML_BY_MD:
        return HTML_BY_MD[name] + (("#" + frag) if frag else "")
    return url


def inline(text: str) -> str:
    """行内解析：先把代码片段换成占位符，再处理加粗/链接，最后还原。

    这样 `**自由流通换手率 \\`turnover_rate_f\\`**` 这种「加粗包住内联代码」也能正确渲染。
    """
    t = esc(text)
    spans = []

    def _stash(m):
        spans.append(m.group(1))
        return CODE_TOKEN % (len(spans) - 1)

    t = re.sub(r"`([^`]+)`", _stash, t)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"<i>\1</i>", t)

    def _link(m):
        label, url = m.group(1), m.group(2)
        if url.startswith("#"):
            return label
        return '<a href="%s">%s</a>' % (_link_target(url), label)

    t = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", _link, t)
    return re.sub(r"\x00(\d+)\x00", lambda m: "<code>%s</code>" % spans[int(m.group(1))], t)


def parse_blocks(lines):
    blocks = []
    i, n = 0, len(lines)
    while i < n:
        raw = lines[i]
        s = raw.strip()
        if not s:
            i += 1
            continue
        if s.startswith("```"):
            lang = s[3:].strip()
            i += 1
            buf = []
            while i < n and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            i += 1
            blocks.append(("code", lang, buf))
            continue
        m = re.match(r"^(#{1,4})\s+(.*)$", s)
        if m:
            blocks.append(("h", len(m.group(1)), m.group(2).strip()))
            i += 1
            continue
        if s.startswith(">"):
            buf = []
            while i < n and lines[i].strip().startswith(">"):
                buf.append(re.sub(r"^\s*>\s?", "", lines[i]).rstrip())
                i += 1
            blocks.append(("quote", buf))
            continue
        if s.startswith("|") and i + 1 < n and re.match(r"^\|[\s:\-|]+\|$", lines[i + 1].strip()):
            buf = []
            while i < n and lines[i].strip().startswith("|"):
                buf.append(lines[i].strip())
                i += 1
            blocks.append(("table", buf))
            continue
        if re.match(r"^\s*([-*+]|\d+\.)\s+", raw):
            buf = []
            while i < n:
                cur = lines[i]
                if re.match(r"^\s*([-*+]|\d+\.)\s+", cur):
                    buf.append(cur)
                    i += 1
                elif cur.strip() and cur.startswith("   ") and buf:
                    buf.append(cur)
                    i += 1
                else:
                    break
            blocks.append(("list", buf))
            continue
        if re.match(r"^(-{3,}|\*{3,}|_{3,})$", s):
            blocks.append(("hr",))
            i += 1
            continue
        buf = []
        while i < n:
            cur = lines[i]
            cur_s = cur.strip()
            if not cur_s:
                break
            if re.match(r"^(#{1,4}\s|```|>|\||([-*+]|\d+\.)\s)", cur_s) or re.match(r"^(-{3,}|\*{3,})$", cur_s):
                break
            buf.append(cur_s)
            i += 1
        if buf:
            blocks.append(("p", " ".join(buf)))
    return blocks


def render_list(buf):
    items = []
    for ln in buf:
        m = re.match(r"^(\s*)([-*+]|\d+\.)\s+(.*)$", ln)
        if m:
            items.append([len(m.group(1)), m.group(2), m.group(3).strip()])
        elif items:
            items[-1][2] = items[-1][2] + " " + ln.strip()
    out, stack = [], []
    for indent, marker, text in items:
        tag = "ol" if marker[0].isdigit() else "ul"
        if not stack:
            out.append("<%s>" % tag)
            stack.append((indent, tag))
        elif indent > stack[-1][0]:
            out.append("<%s>" % tag)
            stack.append((indent, tag))
        else:
            while len(stack) > 1 and indent < stack[-1][0]:
                out.append("</%s>" % stack.pop()[1])
            if tag != stack[-1][1]:
                out.append("</%s>" % stack.pop()[1])
                out.append("<%s>" % tag)
                stack.append((indent, tag))
        out.append("<li>%s</li>" % inline(text))
    while stack:
        out.append("</%s>" % stack.pop()[1])
    return "\n".join(out)


def render_table(buf):
    rows = []
    for ln in buf:
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        rows.append(cells)
    header = rows[0]
    body = [r for r in rows[1:] if not re.match(r"^[\s:\-|]+$", "|".join(r))]
    out = ['<table class="tbl">', "<tr>" + "".join("<th>%s</th>" % inline(c) for c in header) + "</tr>"]
    for r in body:
        if len(r) < len(header):
            r = r + [""] * (len(header) - len(r))
        out.append("<tr>" + "".join("<td>%s</td>" % inline(c) for c in r[: len(header)]) + "</tr>")
    out.append("</table>")
    return "\n".join(out)


def render_code(lang, buf):
    lines = []
    for ln in buf:
        s = ln.strip()
        cls = "c"
        if s.startswith("#"):
            if "❌" in s:
                cls = "r"
            elif "✅" in s:
                cls = "g"
        if s.startswith("#") or s.startswith("REM "):
            lines.append('<span class="%s">%s</span>' % (cls, esc(ln)))
        else:
            lines.append(esc(ln))
    return '<pre>%s</pre>' % "\n".join(lines)


def render_quote(buf):
    buf = [b for b in buf if b.strip()]
    out = ['<div class="box note">']
    if buf:
        m = re.match(r"^\*\*(.+?)\*\*(.*)$", buf[0])
        if m:
            out.append('<b class="t">%s</b>' % inline(m.group(1)))
            rest = m.group(2).lstrip("：: 　")
            if rest:
                out.append("<p>%s</p>" % inline(rest))
            buf = buf[1:]
    pending = []
    for ln in buf:
        if ln.strip().startswith(("- ", "* ")):
            pending.append(ln.strip()[2:])
            continue
        if pending:
            out.append(render_list(["- " + p for p in pending]))
            pending = []
        out.append("<p>%s</p>" % inline(ln.strip()))
    if pending:
        out.append(render_list(["- " + p for p in pending]))
    out.append("</div>")
    return "\n".join(out)


def split_number(title):
    m = re.match(r"^([0-9]{1,2}|[一二三四五六七八九十]{1,3})\s*[、.．]\s*(.+)$", title)
    if m:
        return m.group(1), m.group(2).strip()
    return "", title.strip()


def build_html(md_path, meta):
    text = open(md_path, encoding="utf-8").read().replace("\r\n", "\n")
    lines = text.split("\n")

    title = ""
    head_meta = []
    body_start = 0
    for idx, ln in enumerate(lines):
        if ln.startswith("# "):
            title = ln[2:].strip()
            body_start = idx + 1
            break
    while body_start < len(lines) and not lines[body_start].strip():
        body_start += 1
    while body_start < len(lines) and lines[body_start].strip().startswith(">"):
        head_meta.append(re.sub(r"^\s*>\s?", "", lines[body_start]))
        body_start += 1
    while body_start < len(lines) and lines[body_start].strip() in ("", "---"):
        body_start += 1

    blocks = parse_blocks(lines[body_start:])

    sections = []  # [id, num, title, sub, color, html_body]
    skip_mode = [False]

    def new_section(txt, color):
        num, rest = split_number(txt)
        main, _, sub = rest.partition("：")
        if not sub:
            main, sub = rest, ""
        sid = "sec%02d" % len(sections)
        sections.append([sid, num, main.strip(), sub.strip(), color, []])
        return sections[-1]

    for blk in blocks:
        kind = blk[0]
        if kind == "h" and blk[1] == 2:
            txt = blk[2]
            if txt.strip() in ("目录", "目录（TOC）"):
                skip_mode[0] = True
                continue
            skip_mode[0] = False
            new_section(txt, PALETTE[len(sections) % len(PALETTE)])
            continue
        if skip_mode[0]:
            continue
        if not sections:
            new_section("", PALETTE[0])
        cur = sections[-1][5]
        if kind == "h":
            if blk[1] == 1:
                continue
            tag = "h3" if blk[1] == 3 else "h4"
            cur.append("<%s>%s</%s>" % (tag, inline(blk[2]), tag))
        elif kind == "p":
            txt = blk[1]
            if re.match(r"^[①-⑳]", txt) or txt.startswith("```"):
                cur.append("<p>%s</p>" % inline(txt))
            else:
                cur.append("<p>%s</p>" % inline(txt))
        elif kind == "quote":
            cur.append(render_quote(blk[1]))
        elif kind == "table":
            cur.append(render_table(blk[1]))
        elif kind == "list":
            cur.append(render_list(blk[1]))
        elif kind == "code":
            cur.append(render_code(blk[1], blk[2]))
        elif kind == "hr":
            cur.append('<hr class="sep">')

    sections = [s for s in sections if s[5]]

    # 封面标题拆成「主名 / 副名」
    if "·" in title:
        head, tail = title.split("·", 1)
        hero_title = "%s<br><span>%s</span>" % (esc(head.strip()), esc(tail.strip()))
    else:
        hero_title = esc(title)

    chips = []
    for m in head_meta:
        m = m.strip()
        if not m or m == "---":
            continue
        mm = re.match(r"^\*\*(.+?)\*\*[：:]\s*(.*)$", m)
        if mm:
            chips.append((mm.group(1), mm.group(2)))
        elif m.startswith("**") and m.endswith("**"):
            chips.append((m[2:-2], ""))
        elif "：" in m and len(m) < 60:
            k, _, v = m.partition("：")
            chips.append((k.strip(), v.strip()))

    chip_html = []
    for k, v in chips[:4]:
        chip_html.append('<div class="meta-chip">%s：<b>%s</b></div>' % (inline(k), inline(v)) if v else
                         '<div class="meta-chip"><b>%s</b></div>' % inline(k))
    if not chip_html:
        chip_html.append('<div class="meta-chip"><b>%s</b></div>' % esc(meta["kicker"]))

    toc_items = ['<a href="#cover" class="on"><span class="dot" style="background:#fbbf24"></span>封面 · 一页读懂</a>']
    for sid, num, main, sub, color, _ in sections:
        toc_items.append('<a href="#%s"><span class="dot" style="background:%s"></span>%s%s%s</a>'
                         % (sid, color, (num + " · ") if num else "", esc(main),
                            ('<span class="s">%s</span>' % esc(sub)) if sub else ""))

    toc_head = title.split("·")[-1].strip() if "·" in title else title
    toc_sub = head_meta[0].strip() if head_meta else meta["kicker"]
    toc_sub = re.sub(r"^\*\*|\*\*$", "", toc_sub).replace("**", "")
    if "：" in toc_sub:
        toc_sub = toc_sub.split("：", 1)[1]

    parts = ["<!DOCTYPE html>", '<html lang="zh-CN">', "<head>", '<meta charset="UTF-8">',
             '<meta name="viewport" content="width=device-width, initial-scale=1.0">',
             "<title>%s</title>" % esc(title),
             "<style>%s</style>" % CSS, "</head>", "<body>", '<div id="pbar"></div>', '<nav id="toc">',
             "<h2>■ %s</h2>" % esc(toc_head),
             '<div class="sub">%s</div>' % esc(toc_sub),
             "\n".join(toc_items), "</nav>", "<main>"]

    parts.append('<header class="hero" id="cover"><div class="inner">')
    parts.append('<div class="kicker">%s</div>' % esc(meta["kicker"]))
    parts.append("<h1>%s</h1>" % hero_title)
    parts.append('<p class="lead">%s</p>' % esc(meta["tagline"]))
    parts.append('<div class="meta-row">%s</div>' % "".join(chip_html))
    parts.append("</div></header>")
    parts.append('<div class="wrap">')

    # 打印版目录：屏幕隐藏，PDF 里占一整页（侧栏 #toc 在 print 下被 display:none）
    pt = ['<div class="print-toc">',
          "<h2>目 录</h2>",
          '<div class="pt-sub">%s ｜ %s</div>' % (esc(toc_head), esc(toc_sub)),
          "<ol>"]
    for idx, (sid, num, main, sub, color, _) in enumerate(sections):
        pt.append('<li><span class="n" style="--c:%s">%s</span><span class="t">%s</span>'
                  '<span class="s">%s</span></li>'
                  % (color, esc(num or idx), esc(main), esc(sub)))
    pt.append("</ol>")
    pt.append('<div class="foot">共 %d 章 ｜ 由 <code>tools/build_docs.py</code> 从 <code>%s</code> 自动生成<br>'
              '输出为程序化统计结果，不构成投资建议</div>' % (len(sections), esc(meta["md"])))
    pt.append("</div>")
    parts.append("\n".join(pt))

    for idx, (sid, num, main, sub, color, body) in enumerate(sections):
        parts.append('<section class="ch" id="%s" style="--ch:%s">' % (sid, color))
        parts.append('<div class="ch-head" style="border-color:%s">' % color)
        parts.append('<div class="ch-num" style="background:linear-gradient(135deg,%s,%s)">%s</div>'
                     % (color, _mix(color), esc(num or str(idx))))
        parts.append('<div class="ch-title">%s%s</div>' % (esc(main), ("<small>%s</small>" % esc(sub)) if sub else ""))
        parts.append("</div>")
        parts.extend(body)
        parts.append("</section>")

    parts.append("</div>")
    parts.append('<footer><div class="wrap"><div>%s</div>'
                 '<div>输出为程序化统计结果，不构成投资建议 · 本文件由 tools/build_docs.py 从 %s 自动生成，请勿手工编辑</div></div></footer>'
                 % (esc(title), esc(meta["md"])))
    parts.append("</main>")
    parts.append("""<script>
const pbar=document.getElementById('pbar');
const links=[...document.querySelectorAll('#toc a')];
const secs=links.map(a=>document.querySelector(a.getAttribute('href'))).filter(Boolean);
function onScroll(){
  const h=document.documentElement;
  pbar.style.width=(h.scrollTop/(h.scrollHeight-h.clientHeight)*100)+'%';
  let idx=0;
  for(let i=0;i<secs.length;i++){if(secs[i].getBoundingClientRect().top<120)idx=i;}
  links.forEach((a,i)=>a.classList.toggle('on',i===idx));
}
window.addEventListener('scroll',onScroll);onScroll();
</script></body></html>""")
    return "\n".join(parts), sections


def find_chrome():
    for p in CHROME_CANDIDATES:
        if os.path.exists(p):
            return p
    for name in ("chrome", "msedge"):
        p = shutil.which(name)
        if p:
            return p
    return None


def make_pdf(chrome, html_path, pdf_path):
    tmp = tempfile.mkdtemp(prefix="xjpdf_")
    url = "file:///" + html_path.replace("\\", "/")
    cmd = [
        chrome, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
        "--disable-extensions", "--disable-sync", "--no-pdf-header-footer",
        "--user-data-dir=" + tmp, "--virtual-time-budget=20000",
        "--run-all-compositor-stages-before-draw",
        "--print-to-pdf=" + pdf_path, url,
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=300)
    shutil.rmtree(tmp, ignore_errors=True)
    if not os.path.exists(pdf_path) or os.path.getsize(pdf_path) < 20000:
        sys.stderr.write("PDF 生成失败：%s\n%s\n" % (pdf_path, proc.stderr.decode("utf-8", "ignore")[-2000:]))
        return False
    return True


def count_pages(pdf_path):
    data = open(pdf_path, "rb").read()
    return len(re.findall(rb"/Type\s*/Page[^s]", data))


def md_h3_set(md_path):
    out = set()
    for line in open(md_path, encoding="utf-8").read().splitlines():
        m = re.match(r"^###\s+(.*)$", line)
        if m:
            out.add(_norm(m.group(1)))
    return out


def _norm(t):
    t = t.replace("`", "")
    t = re.sub(r"[·・\s`*_（）()「」【】:：、，,\-—/|★◆]", "", t)
    return t.lower()


def check_sync(keys):
    """校验 HTML 与 Markdown 是否同步（章节数 + 三级标题集合）。"""
    bad = 0
    for key in keys:
        meta = DOCS_MAP[key]
        md_path = os.path.join(DOCS, meta["md"])
        html_path = os.path.join(DOCS, meta["html"])
        if not (os.path.exists(md_path) and os.path.exists(html_path)):
            print("[SKIP] %s" % meta["md"])
            continue
        want = md_h3_set(md_path)
        html = open(html_path, encoding="utf-8").read()
        got = {_norm(re.sub(r"<[^>]+>", "", m.group(1)))
               for m in re.finditer(r"<h3>(.*?)</h3>", html, re.S)}
        missing = sorted(want - got)
        if missing:
            bad += 1
            print("[落后] %s 缺 %d 个三级标题：" % (meta["html"], len(missing)))
            for t in missing[:8]:
                print("         -", t)
        else:
            print("[同步] %s（%d 个三级标题全部存在）" % (meta["html"], len(want)))
    return 0 if bad == 0 else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=sorted(DOCS_MAP), action="append")
    ap.add_argument("--no-pdf", action="store_true")
    ap.add_argument("--check", action="store_true", help="只校验 HTML 与 Markdown 是否同步，不重建")
    args = ap.parse_args()

    keys = args.only or sorted(DOCS_MAP)
    if args.check:
        return check_sync(keys)

    chrome = None if args.no_pdf else find_chrome()
    if not args.no_pdf and not chrome:
        print("! 未找到 Chrome / Edge，跳过 PDF（只生成 HTML）")

    for key in keys:
        meta = dict(DOCS_MAP[key])
        meta["md_path"] = os.path.join(DOCS, meta["md"])
        meta["html_path"] = os.path.join(DOCS, meta["html"])
        meta["pdf_path"] = os.path.join(DOCS, meta["pdf"])
        if not os.path.exists(meta["md_path"]):
            print("跳过（缺 %s）" % meta["md"])
            continue
        html, sections = build_html(meta["md_path"], meta)
        open(meta["html_path"], "w", encoding="utf-8", newline="\n").write(html)
        print("[HTML] %s  %d 章  %.1f KB" % (meta["html"], len(sections), len(html.encode("utf-8")) / 1024))
        if chrome:
            ok = make_pdf(chrome, meta["html_path"], meta["pdf_path"])
            if ok:
                size = os.path.getsize(meta["pdf_path"]) / 1024
                print("[PDF ] %s  %d 页  %.0f KB" % (meta["pdf"], count_pages(meta["pdf_path"]), size))
    return 0


if __name__ == "__main__":
    sys.exit(main())
