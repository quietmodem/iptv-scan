# -*- coding: utf-8 -*-
"""清洗被错误注入 catchup 的「组播播放列表.m3u」。

原理：
  catchup.m3u 中，只有声明了 catchup 属性的条目才真的支持回放。
  早期 bug 使得所有能解析出 slug 的条目都被注入 catchup，
  导致 源数据/组播播放列表.m3u 中多出若干条本不该有的 catchup 行。

做法（保守、可精确还原）：
  1. 从 catchup.m3u 统计「不支持 catchup」的 tvg-id 集合 set_nosup。
  2. 逐行扫描 组播播放列表.m3u：
     - 若某 #EXTINF 行带 catchup= 且其 tvg-id ∈ set_nosup，则剥离该行上的
       catchup / catchup-days / catchup-source 三个属性（回到原始纯直播形态）。
     - 其余行原样保留（含换行符）。
  3. 写回文件，并输出统计。

用法：
  python tools/clean_polluted_m3u.py            # 演练（仅打印，不写回）
  python tools/clean_polluted_m3u.py --apply    # 实际写回
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
SRC_DIR = BASE / "源数据"
CATCHUP_FILE = SRC_DIR / "catchup.m3u"
LIVE_FILE = SRC_DIR / "组播播放列表.m3u"

RE_TVGID = re.compile(r'tvg-id="([^"]*)"')


def load_nosupport_ids() -> set[str]:
    """返回回放来源中『不声明 catchup』的 tvg-id 集合。"""
    support: set[str] = set()
    nosupport: set[str] = set()
    cur: str | None = None
    for raw in CATCHUP_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("#EXTINF"):
            cur = line
        elif line.startswith("http") and cur:
            m = RE_TVGID.search(cur)
            if m:
                (support if "catchup=" in cur else nosupport).add(m.group(1))
            cur = None
    return nosupport


def strip_catchup_attrs(extinf: str) -> str:
    """从一行 #EXTINF 中安全剥离三个 catchup 属性，保留其余原样。"""
    out = extinf
    # 依次移除 catchup-days / catchup-source（带引号），再移除 catchup（带引号）
    for key in ("catchup-days", "catchup-source", "catchup"):
        out = re.sub(rf'\s+{re.escape(key)}="[^"]*"', "", out)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="实际写回文件（默认仅演练）")
    args = ap.parse_args()

    if not LIVE_FILE.exists():
        print(f"[ERR] 找不到 {LIVE_FILE}", file=sys.stderr)
        return 2
    if not CATCHUP_FILE.exists():
        print(f"[ERR] 找不到 {CATCHUP_FILE}", file=sys.stderr)
        return 2

    nosupport = load_nosupport_ids()
    print(f"回放来源「不支持 catchup」的 tvg-id ({len(nosupport)}): {sorted(nosupport)}")

    original = LIVE_FILE.read_text(encoding="utf-8")
    lines = original.split("\n")

    cleaned: list[str] = []
    fixed_rows: list[tuple[str, str]] = []
    for raw in lines:
        if raw.startswith("#EXTINF") and "catchup=" in raw:
            m = RE_TVGID.search(raw)
            tv = m.group(1) if m else None
            if tv and tv in nosupport:
                new_line = strip_catchup_attrs(raw)
                fixed_rows.append((tv, raw))
                cleaned.append(new_line)
                continue
        cleaned.append(raw)

    out = "\n".join(cleaned)
    before = sum(1 for l in lines if l.startswith("#EXTINF") and "catchup=" in l)
    after = sum(1 for l in cleaned if l.startswith("#EXTINF") and "catchup=" in l)

    print(f"catchup 行数: {before} -> {after}  (清理 {len(fixed_rows)} 行)")
    for tv, _ in fixed_rows:
        print(f"  · 移除错误注入: {tv}")
    print(f"字节数: {len(original.encode('utf-8'))} -> {len(out.encode('utf-8'))}")

    if args.apply:
        LIVE_FILE.write_text(out, encoding="utf-8")
        print(f"[OK] 已写回 {LIVE_FILE}")
    else:
        print("[DRY-RUN] 未写回。加 --apply 生效。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
