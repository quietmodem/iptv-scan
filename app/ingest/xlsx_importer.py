"""xlsx 导入：读取「原始扫描数据.xlsx」。

列：序号 | 分辨率 | 地址 | 备注名称 | 是否新增 | 是否纳入m3u列表 | 对应单播地址

分辨率列的原始格式形如 ``[1920*1080]`` / ``[1280*720]`` / ``[3840*2160]``，
本模块负责把它规范化为 ``1080P`` / ``720P`` / ``2160P`` 等统一写法。

注意：分辨率是**基准数据**（来自历史扫源结果）。视频/音频编码、声道、帧率
**不在此处解析**（xlsx 不提供），只能由后续实际扫描（ffprobe）得到。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from openpyxl import load_workbook

# 高度（行数）→ 分辨率标签；按高度判定比宽度更可靠
# 例：3840×2160→2160P，1920×1080→1080P，785×576→576P，1280×720→720P
_HEIGHT_TO_RES = [
    (2000, "2160P"),   # ≥2000 行：4K UHD
    (1000, "1080P"),   # ≥1000 行：FHD
    (700, "720P"),     # ≥700 行：HD
    (500, "576P"),     # ≥500 行：SD（PAL 系 576 行）
    (0, "480P"),       # 其余：SD（NTSC 系 480 行）
]
_DIM_RE = re.compile(r"(\d{2,5})\s*[*x×]\s*(\d{2,5})", re.I)
_RES_TAG_RE = re.compile(r"(2160P|1080P|720P|576P|480P|4320P|4K|8K)", re.I)
_RES_ALIAS = {"4K": "2160P", "8K": "4320P"}


def normalize_resolution(raw) -> Optional[str]:
    """把 xlsx 分辨率单元格规范化为 2160P/1080P/720P/576P/480P 等。

    支持输入：``[1920*1080]``、``1920*1080``、``1920x1080``、``1080P``、``4K``。
    按**高度**归一到标准档（576 行→576P，1080 行→1080P，2160 行→2160P）。
    无法识别时返回原字符串（去空白）；空值返回 None。
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    # 已是标签形式
    m = _RES_TAG_RE.search(s)
    if m and not _DIM_RE.search(s):
        tag = m.group(1).upper()
        return _RES_ALIAS.get(tag, tag)
    # 宽×高 形式，按高度归一到标准档
    d = _DIM_RE.search(s)
    if d:
        h = int(d.group(2))
        for thresh, label in _HEIGHT_TO_RES:
            if h >= thresh:
                return label
        return "480P"
    return s


@dataclass
class XlsxRow:
    seq: int
    resolution: Optional[str]
    url: str
    remark_name: Optional[str]
    is_new: bool
    include: bool
    unicast_url: Optional[str]


def _truthy(v) -> bool:
    if v is None:
        return False
    s = str(v).strip()
    return s in ("是", "Y", "y", "yes", "YES", "TRUE", "True", "1", "✓", "√")


# 表头别名：兼容不同导出版本的列名写法（顺序无关，按名字定位列）
_HEAD_ALIASES = {
    "seq":     ("序号", "编号", "no", "index"),
    "res":     ("分辨率", "清晰度", "resolution"),
    "url":     ("地址", "播放地址", "组播地址", "url", "link"),
    "remark":  ("备注名称", "备注", "频道名称", "名称", "name", "title"),
    "is_new":  ("是否新增", "新增"),
    "include": ("是否纳入m3u列表", "是否纳入", "纳入m3u", "是否入库", "是否纳入m3u"),
    "unicast": ("对应单播地址", "单播地址", "unicast"),
}


def _detect_header(header_row) -> dict[str, int] | None:
    """按**列名**定位各字段所在列；找不到「地址」列则判定不是目标表。"""
    cols: dict[str, int] = {}
    cells = [("" if c is None else str(c).strip().lower()) for c in header_row]
    for field, names in _HEAD_ALIASES.items():
        for i, text in enumerate(cells):
            if text and any(n.lower() == text or n.lower() in text for n in names):
                cols[field] = i
                break
    # 「地址」是唯一必需列
    if "url" not in cols:
        return None
    return cols


def read_xlsx(path: str) -> list[XlsxRow]:
    """读取扫描清单 xlsx。

    健壮性（不依赖固定列序 / 固定 sheet）：
      - 遍历**所有工作表**，逐个尝试按表头名定位列；
      - 自动跳过表头前的空行，找到含「地址」的行作为表头；
      - 只要求「地址」列存在，其余列缺失时留空（不再因列序变化整表读空）。
    """
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        for ws in wb.worksheets:
            rows = _read_sheet(ws)
            if rows:
                return rows
        return []
    finally:
        wb.close()


def _read_sheet(ws) -> list[XlsxRow]:
    cols: dict[str, int] | None = None
    out: list[XlsxRow] = []
    for r in ws.iter_rows(values_only=True):
        if not r or all(c is None for c in r):
            continue
        if cols is None:
            # 前 10 行内寻找表头行
            cols = _detect_header(r)
            if cols is None:
                continue
            continue
        cells = list(r)

        def _get(field: str):
            i = cols.get(field)
            if i is None or i >= len(cells):
                return None
            return cells[i]

        url = _get("url")
        if not url:
            continue
        url = str(url).strip()
        if not url.lower().startswith("http"):
            continue
        seq = _get("seq")
        try:
            seq_i = int(seq) if seq is not None else len(out) + 1
        except Exception:
            seq_i = len(out) + 1
        remark = _get("remark")
        unicast = _get("unicast")
        out.append(XlsxRow(
            seq=seq_i,
            resolution=normalize_resolution(_get("res")),
            url=url,
            remark_name=str(remark).strip() if remark is not None else None,
            is_new=_truthy(_get("is_new")),
            include=_truthy(_get("include")),
            unicast_url=str(unicast).strip() if unicast else None,
        ))
    return out
