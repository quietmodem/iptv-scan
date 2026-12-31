"""m3u 解析器：通用 EXTINF 解析 + 组播/回放来源两种专用解析。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')


@dataclass
class M3uEntry:
    duration: str = "-1"
    attrs: dict = field(default_factory=dict)
    title: str = ""          # 最后逗号后的显示名
    url: str = ""
    raw_line: str = ""       # 原始 EXTINF 行
    order: int = 0

    @property
    def tvg_id(self) -> str:
        return self.attrs.get("tvg-id", "")

    @property
    def tvg_name(self) -> str:
        return self.attrs.get("tvg-name", "")

    @property
    def group_title(self) -> str:
        return self.attrs.get("group-title", "")

    @property
    def catchup_source(self) -> str:
        return self.attrs.get("catchup-source", "")


def parse_m3u(path: str) -> list[M3uEntry]:
    """解析 m3u 文件为条目列表，保持文件顺序。"""
    text = open(path, encoding="utf-8", errors="replace").read()
    return parse_m3u_text(text)


def parse_m3u_text(text: str) -> list[M3uEntry]:
    """解析 m3u 文本为条目列表，保持文件顺序（供远程订阅 / 内存内容复用）。"""
    entries: list[M3uEntry] = []
    lines = text.splitlines()
    pending: Optional[M3uEntry] = None
    idx = 0
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if s.startswith("#EXTINF:"):
            body = s[len("#EXTINF:"):]
            attrs = dict(ATTR_RE.findall(body))
            # 取最后一个逗号后的标题（属性里可能含逗号较少，安全做法：找最后一个逗号）
            comma = body.rfind(",")
            title = body[comma + 1:].strip() if comma != -1 else ""
            dur = body.split(",", 1)[0].split()[0] if body else "-1"
            # duration 可能带属性，取逗号前第一段
            if attrs:
                dur = body.split(",", 1)[0]
                dur = dur.split('"')[0].strip() or "-1"
            pending = M3uEntry(duration=dur, attrs=attrs, title=title,
                               raw_line=s, order=idx)
            idx += 1
        elif s.startswith("#"):
            continue
        else:
            if pending is not None:
                pending.url = s
                entries.append(pending)
                pending = None
            else:
                # 没有 EXTINF 的裸 url，跳过
                continue
    return entries


SLUG_RE = re.compile(r"/([\w\-]+)\.m3u8")


def extract_slug(url: str) -> Optional[str]:
    """从回放地址提取 slug，如 /cctv1.m3u8 → cctv1。"""
    m = SLUG_RE.search(url or "")
    return m.group(1) if m else None


def build_catchup_source(host: str, slug: str, days: int) -> str:
    """生成与在用手法一致的回放地址（绝对 URL）。"""
    return (
        f"{host.rstrip('/')}/{slug}.m3u8"
        f"?playseek=${{(b)yyyyMMddHHmmss}}-${{(e)yyyyMMddHHmmss}}"
    )
