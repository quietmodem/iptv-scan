"""m3u 生成：保序输出 + 回放参数注入。

核心原则（按用户要求）：
  - 原清单（在用组播 m3u）的频道：tvg-id / tvg-name / 显示名**完全保持原样**，
    不做任何重命名或参数改写；仅当支持回放且原本没有 catchup 时补上 catchup 三参数。
  - 新增频道（扫描发现）：名称由后台定制（remark_name / tvg_name / group_title），
    技术参数（分辨率/帧率/视频/音频/声道）来自扫描结果，按 `名称-分辨率-帧率-视频-音频`
    规则拼装显示名。
  - **顺序铁律**：全部频道严格按 sort_order 原序输出，不做任何二次分组插入。
    新增/改分组的落位已在入库时通过 sort_order 表达（见 routes._move_to_group_end）。
"""
from __future__ import annotations

import re

from ..db import db

# 匹配 #EXTINF 行中的三个回放属性（值为引号包裹）
_CATCHUP_ATTR_RE = re.compile(
    r'\s+(?:catchup|catchup-days|catchup-source)="[^"]*"')


def _strip_catchup(extinf: str) -> str:
    """从一行 #EXTINF 中剥离所有 catchup 相关属性，其余原样保留。"""
    return _CATCHUP_ATTR_RE.sub("", extinf or "")


def _channel_row_dict(row) -> dict:
    return dict(row)


# 新增频道的备注名称统一走 scanner.build_display（与「纳入清单」弹窗、后台改名同一条拼装规则），
# 避免多份实现不一致。见 _build_display 的委托。
def _build_display(ch: dict) -> str:
    """为新增频道拼装规范显示名（委托 scanner.build_display）。"""
    from ..scan.scanner import build_display
    return build_display(
        ch.get("remark_name") or ch.get("norm_name") or "新频道",
        ch.get("resolution"), ch.get("video_codec"), ch.get("audio_codec"),
        ch.get("audio_channels"), ch.get("frame_rate"))


def _fmt_extinf(ch: dict) -> str:
    """生成单条 #EXTINF 行。

    原有频道优先使用 raw_extinf 原样输出；回放参数（catchup）**以数据库状态为准**：
      - support_catchup=1 → 确保输出带入 catchup 三参数（原行已有则保留，缺失则补上）
      - support_catchup=0 → 从原行中**剥离**任何 catchup 参数（保证可取消回放）
    """
    raw = ch.get("raw_extinf")
    cap_attrs = ""
    if ch.get("support_catchup") and ch.get("catchup_source"):
        cap_attrs = (f' catchup="{ch.get("catchup_mode") or "default"}"'
                     f' catchup-days="{ch.get("catchup_days") or 7}"'
                     f' catchup-source="{ch["catchup_source"]}"')

    if raw:
        # 以 DB 为准重建：先剥离原行里可能残留的 catchup 三参数
        base = _strip_catchup(raw)
        if cap_attrs:
            head, sep, disp = base.rpartition(",")
            if sep:
                return head + cap_attrs + sep + disp
            return base + cap_attrs
        return base

    # 新增频道：按后台定制名称 + 扫描参数拼装
    # 后台改过名时，tvg-id / tvg-name / 备注名称统一用 remark_name
    remark = ch.get("remark_name") or ""
    orig_name = ch.get("tvg_name") or ""
    if remark and remark != orig_name:
        tvg_name = remark
        tvg_id = remark
    else:
        tvg_name = orig_name or remark
        tvg_id = ch.get("tvg_id") or tvg_name
    group = ch.get("group_title") or "未分组"
    line = (f'#EXTINF:-1 tvg-id="{tvg_id}" tvg-name="{tvg_name}" '
            f'group-title="{group}"')
    line += cap_attrs
    line += "," + _build_display(ch)
    return line


def generate_m3u(path: str | None = None) -> str:
    """生成最终 m3u 文本；同时写入文件（若给 path）。"""
    with db() as conn:
        rows = conn.execute(
            """SELECT id, norm_name, display_name, remark_name, tvg_id, tvg_name,
                      group_title, resolution, video_codec, audio_codec,
                      audio_channels, frame_rate, hdr, support_catchup,
                      catchup_mode, catchup_days, catchup_source, enabled,
                      is_new, sort_order, url, raw_extinf
               FROM channel WHERE enabled=1
               ORDER BY sort_order ASC, id ASC"""
        ).fetchall()

    channels = [_channel_row_dict(r) for r in rows]

    # 排序铁律：顺序完全由 sort_order 决定（入库/改分组时已把频道落到正确位置），
    # 生成器不再做任何二次分组插入，避免与 sort_order 冲突打乱用户顺序。
    out_lines: list[str] = ["#EXTM3U"]
    for c in channels:
        out_lines.append(_fmt_extinf(c))
        out_lines.append(c["url"])

    text = "\n".join(out_lines) + "\n"
    if path:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    return text


if __name__ == "__main__":
    import sys
    from ..config import M3U_OUTPUT
    p = sys.argv[1] if len(sys.argv) > 1 else str(M3U_OUTPUT)
    generate_m3u(p)
    print(f"written: {p}")
