"""数据源合并入库。

定位（按用户要求）：
  1) 组播播放列表.m3u —— **唯一权威基准**。后台展示、回放注入、m3u 输出都以它为准。
                         按文件顺序写 sort_order，原样保留。
  2) 原始扫描数据.xlsx —— **扫描目标参考 + 分辨率基准**：
                         提供「哪些地址可能有频道」以及各频道的基准分辨率，
                         不产生候选、不进入在用清单展示。
  3) catchup.m3u —— 仅用于给**在用清单**的频道注入回放参数。

技术参数来源（重要）：
  - 分辨率：来自 xlsx 基准数据（历史扫源结果）。
  - 视频/音频编码、声道、帧率：**入库时一律留空**，不解析频道名称，
    只能由后续实际扫描（ffprobe）回填。

候选新增（频道变化）只来自 **实际扫描** 与基准清单的差异，见 scan/scanner.py。
"""
from __future__ import annotations

import datetime as _dt
import os

from ..config import M3U_LIVE_FILE, SOURCE_DIR, XLSX_FILE
from ..db import db
from ..m3u.normalize import norm_key
from ..safety import log_change
from .m3u_parser import parse_m3u
from .xlsx_importer import read_xlsx

# 地址比对键：统一去空白、小写、去尾斜杠
def _url_key(url: str) -> str:
    """把 url 归一化为比对键（去空白、小写、去尾斜杠）。"""
    if not url:
        return ""
    return str(url).strip().lower().rstrip("/")


def _now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def match_catchup(name: str, host: str = "", days: int = 0) -> dict | None:
    """按频道名匹配最高优先级的回放参数（委托统一回放数据层）。

    host/days 仅为兼容旧调用签名，回放完整地址直接取自回放来源，不再拼装。
    """
    from ..catchup import match_for_channel
    return match_for_channel(name)


def import_all(host: str = "",
               days: int = 7, reset: bool = True,
               backup: bool = True) -> dict:
    """导入基准清单（组播 m3u），并基于 xlsx 计算候选新增、基于回放来源注入回放。

    重新导入会重建在用清单（base = source='m3u'），因此在 reset 前先备份当前 m3u 输出。
    """
    now = _now()
    stats = {"live": 0, "catchup": 0, "xlsx_ref": 0}

    # 变更前备份：重新导入是实质变更 → 备份在用组播清单（内容一致时跳过）
    if reset and backup:
        try:
            from ..safety import backup_list, KIND_LIVE
            backup_list(KIND_LIVE, reason="重新导入源数据前快照",
                        skip_if_same=True)
        except Exception:
            pass

    live_path = os.path.join(SOURCE_DIR, M3U_LIVE_FILE)
    xlsx_path = os.path.join(SOURCE_DIR, XLSX_FILE)

    # 读 xlsx：分辨率基准（按地址 + 备注名建立索引）
    xlsx_rows = read_xlsx(xlsx_path) if os.path.exists(xlsx_path) else []
    xlsx_by_url: dict[str, str] = {}
    xlsx_by_name: dict[str, str] = {}
    for r in xlsx_rows:
        if r.resolution:
            if r.url:
                xlsx_by_url[_url_key(r.url)] = r.resolution
            if r.remark_name:
                xlsx_by_name[norm_key(r.remark_name)] = r.resolution

    def _base_resolution(url: str, *names: str) -> str:
        """从基准数据取分辨率：xlsx 优先（地址 → 备注名），否则留空。

        绝不从频道名称里的分辨率字样解析（用户明确要求）。
        """
        hit = xlsx_by_url.get(_url_key(url))
        if hit:
            return hit
        for n in names:
            if not n:
                continue
            hit = xlsx_by_name.get(norm_key(n))
            if hit:
                return hit
        return ""

    with db() as conn:
        if reset:
            conn.execute("DELETE FROM channel")

        # ---- 1) 组播 m3u = 唯一基准清单 ----
        sort_order = 0
        skipped_dup = 0
        if os.path.exists(live_path):
            for e in parse_m3u(live_path):
                name = e.title or e.tvg_name or e.tvg_id or f"频道{sort_order}"
                # 分辨率：来自基准数据（xlsx）；视频/音频/声道/帧率一律留空，
                # 只能由后续实际扫描（ffprobe）回填 —— 不解析名称。
                base_res = _base_resolution(e.url, e.tvg_name, name)
                cur = conn.execute(
                    """INSERT OR IGNORE INTO channel
                    (norm_name, display_name, remark_name, tvg_id, tvg_name,
                     group_title, resolution, video_codec, audio_codec,
                     audio_channels, frame_rate,
                     enabled, is_new, source, url, raw_extinf,
                     sort_order, created_at, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        norm_key(e.tvg_id or name),
                        name,                # 显示名 = 原显示名，原样
                        e.tvg_name or name,  # 备注名 = 原 tvg-name
                        e.tvg_id or name,
                        e.tvg_name or name,
                        e.group_title,
                        base_res,            # 基准分辨率
                        "", "", "", "",      # 视频/音频/声道/帧率：待扫描
                        1, 0, "m3u", e.url, e.raw_line,
                        sort_order, now, now,
                    ),
                )
                if cur.rowcount == 0:
                    # url 唯一索引冲突（源清单出现重复地址）→ 保留首个，跳过后续
                    skipped_dup += 1
                else:
                    sort_order += 1
                stats["live"] += 1
        if skipped_dup:
            log_change("import-dup",
                       f"源清单存在 {skipped_dup} 条重复地址，已按首个保留（url 唯一约束）")

        # ---- 2) xlsx = 扫描目标参考 + 分辨率基准 ----
        # xlsx 仅用于：① 提示哪些地址可能存在频道；② 提供基准分辨率。
        # 候选新增只能来自**实际扫描**与基准清单的差异（见 scanner.py）。
        stats["xlsx_ref"] = len(xlsx_rows)
        stats["res_base"] = sum(1 for r in xlsx_rows if r.resolution)

    # ---- 3) 回放注入：按统一回放库（catchup 数据层）匹配在用清单 ----
    # 在 with db() 块外调用，避免持有连接时再开连接（SQLite 写锁互斥假死）。
    try:
        from ..catchup import inject as _cap_inject
        cap_res = _cap_inject()
        stats["catchup"] = cap_res.get("injected", 0)
    except Exception:
        stats["catchup"] = 0

    return stats


def inject_catchup(ids: list[int] | None = None) -> dict:
    """批量注入回放参数（委托统一回放数据层）。

    ids=None → 全部 source='m3u' 频道；否则只注入指定 id 的频道。
    每个频道按回放来源优先级取第一个匹配参数注入。
    """
    from ..catchup import inject as _cap_inject
    return _cap_inject(ids)
