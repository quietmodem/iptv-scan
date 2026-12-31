"""Pydantic 模型：API 出入参。"""
from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel


class ChannelUpdate(BaseModel):
    remark_name: Optional[str] = None
    norm_name: Optional[str] = None
    display_name: Optional[str] = None
    group_title: Optional[str] = None
    enabled: Optional[int] = None
    sort_order: Optional[int] = None


class ChannelEdit(BaseModel):
    """「修改」弹窗：标准名称 / 备注名称 / 分组 / tvg-id / 回放参数。

    字段语义（与前端一致）：
      - tvg_name     标准名称（m3u 的 tvg-name）
      - display_name 备注名称（#EXTINF 逗号后的显示名）
      - tvg_id       m3u 的 tvg-id
      - group_title  分组；变化时把该频道移动到**新组末尾**（不改动其他频道顺序）
      - support_catchup / catchup_mode / catchup_days / catchup_source 回放参数
    group_title 变化时后端把该频道移动到新分组的最后一条。
    """
    tvg_name: Optional[str] = None
    display_name: Optional[str] = None
    remark_name: Optional[str] = None
    tvg_id: Optional[str] = None
    group_title: Optional[str] = None
    support_catchup: Optional[int] = None
    catchup_mode: Optional[str] = None
    catchup_days: Optional[int] = None
    catchup_source: Optional[str] = None


class ChannelSortItem(BaseModel):
    id: int
    sort_order: int


class ChannelSortUpdate(BaseModel):
    """拖动排序：提交受影响频道的 id → 新 sort_order 映射。"""
    items: List[ChannelSortItem]


class BatchGroupUpdate(BaseModel):
    """批量改分组：把 ids 里的频道统一改为 group_title。"""
    ids: List[int]
    group_title: str


class ConfigUpdate(BaseModel):
    tg_bot_token: Optional[str] = None
    tg_chat_id: Optional[str] = None
    scan_concurrency: Optional[str] = None
    scan_timeout: Optional[str] = None
    cron_expr: Optional[str] = None
    cron_enabled: Optional[str] = None
    catchup_days: Optional[str] = None
    catchup_cron_expr: Optional[str] = None
    catchup_cron_enabled: Optional[str] = None
    auto_enable_new: Optional[str] = None
    scan_targets: Optional[str] = None
    risk_change_ratio: Optional[str] = None
    risk_change_abs: Optional[str] = None
    keep_baseline_versions: Optional[str] = None
