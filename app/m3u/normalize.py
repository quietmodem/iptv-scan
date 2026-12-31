"""名称归一化工具。

仅保留 `norm_key`：把频道名（tvg-id / tvg-name / 备注名）归一化为统一比对键，
用于回放参数匹配（回放来源 → 组播清单）。其余历史遗留的显示名/编码解析函数
（parse_display_tail / build_display_name / normalize_resolution 等）已随
「技术参数一律以扫描结果为准」的重构删除，避免与 xlsx_importer / prober 重复。
"""
from __future__ import annotations

import re


def norm_key(name: str | None) -> str:
    """归一化名称用于匹配：去分隔符/空白，统一大小写，常见缩写换算。"""
    if not name:
        return ""
    s = name.strip().upper()
    s = s.replace("＋", "+").replace("－", "-")
    # CCTV-1 / CCTV 1 → CCTV1
    s = re.sub(r"(CCTV)[-_\s]+", r"\1", s)
    # CETV-1 → CETV1
    s = re.sub(r"(CETV)[-_\s]+", r"\1", s)
    # CGTN 英语 → CGTN英语（去空格）
    s = re.sub(r"\s+", "", s)
    s = s.replace("-", "").replace("_", "")
    # 4K/8K 后缀统一
    s = s.replace("超高清", "4K")
    return s
