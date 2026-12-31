"""扫描清单数据访问层（Data Access Layer）。

背景与目标（用户要求）：
  把「原始扫描清单（源数据/原始扫描数据.xlsx）」落库，作为
  **全量频道订阅（all.m3u）** 与 **扫描清单输出 + 分析** 两个模块的**唯一数据源**，
  彻底解除对 xlsx 文件的死链依赖。

核心概念：
  - `scan_list_channel`：扫描清单频道明细，**始终保存最新状态**（含订阅状态 in_m3u、
    扫描结果 video/audio/channels/frame_rate/status、版本号 baseline_version 等）。
  - `scan_list_baseline`：**固化的基准扫描清单快照**（一次固化 = 一版）。
    首次扫描完成 / 首次固化时生成 v1；active=1 为当前基准。
  - `scan_list_change`：变更历史（增量/变更追溯）。

读取口径（区分「基准版本」与「最新扫描结果」）：
  - 默认读取 = **当前生效基准**（active 版本的快照），保证分析结果稳定可追溯；
  - 若尚未固化（无 active 基准）→ **平滑回退**到「最新明细」，
    再退到**源 xlsx 首次导入**，再退到直接读 xlsx（最后兜底，保证不空）。

入库判定：一律以**播放地址**为准 —— 地址出现在在用清单（channel.source='m3u'）即已入库。
"""
from __future__ import annotations

import datetime as _dt
import json
from typing import Optional

from .config import SOURCE_DIR, load_config
from .db import db, query_all, query_one

XLSX_NAME = "原始扫描数据.xlsx"

# 分辨率清晰度排序（用于分布展示）
_RES_ORDER = {"4320P": 0, "2160P": 1, "1080P": 2, "720P": 3, "576P": 4, "480P": 5}


def _now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _xlsx_path():
    """定位源 xlsx：优先约定文件名，其次在 源数据/ 下**自动发现**任一可用 xlsx。

    这样即便用户把文件改名、或换了导出批次（sheet 名/列序不同），
    也能继续取到数据，不会因文件名写死而整表读空。
    """
    p = SOURCE_DIR / XLSX_NAME
    if p.exists():
        return p
    try:
        cands = sorted(
            q for q in SOURCE_DIR.glob("*.xlsx")
            if not q.name.startswith("~$")     # 跳过 Excel 临时锁文件
        )
    except Exception:
        return p
    for q in cands:
        try:
            if _read_xlsx_rows_from(q):
                return q
        except Exception:
            continue
    return p


# ---------------------------------------------------------------- 查询辅助
def _table_exists(name: str) -> bool:
    try:
        row = query_one(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,))
        return bool(row)
    except Exception:
        return False


def _count(table: str) -> int:
    if not _table_exists(table):
        return 0
    try:
        return query_one(f"SELECT COUNT(*) c FROM {table}")["c"] or 0
    except Exception:
        return 0


def active_baseline() -> Optional[dict]:
    """当前生效的扫描清单基准（无则 None）。"""
    if not _table_exists("scan_list_baseline"):
        return None
    row = query_one(
        "SELECT * FROM scan_list_baseline WHERE active=1 "
        "ORDER BY version DESC LIMIT 1")
    return dict(row) if row else None


def baseline_items(version: Optional[int] = None) -> dict:
    """读取**基准扫描清单快照明细**，返回 {url: row}。

    version=None → 取当前生效版本（active=1）。无快照时返回空 dict。
    这是「扫描变化」的比对基准：新增/失效/分辨率变化都相对它计算。
    """
    if not _table_exists("scan_list_baseline_item"):
        return {}
    try:
        if version is None:
            b = active_baseline()
            if not b:
                return {}
            version = b.get("version")
        rows = query_all(
            "SELECT * FROM scan_list_baseline_item WHERE version=?", (version,))
    except Exception as e:  # noqa: BLE001
        _note("baseline_items", e)
        return {}
    return {r["url"]: dict(r) for r in rows if r["url"]}


def current_baseline_version() -> int:
    b = active_baseline()
    return int(b["version"]) if b else 0


def list_baselines(limit: int = 50) -> list[dict]:
    if not _table_exists("scan_list_baseline"):
        return []
    rows = query_all(
        "SELECT * FROM scan_list_baseline ORDER BY version DESC LIMIT ?", (limit,))
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 初始导入
def _read_xlsx_rows_from(path) -> list[dict]:
    """从指定 xlsx 读取行（按列名定位，兼容列序/工作表名变化）。"""
    try:
        from .ingest.xlsx_importer import read_xlsx
        rows = read_xlsx(str(path))
    except Exception:
        return []
    out = []
    for x in rows:
        url = (x.url or "").strip()
        if not url:
            continue
        out.append({
            "seq": x.seq, "url": url, "unicast_url": x.unicast_url,
            "remark_name": x.remark_name or "", "resolution": x.resolution,
            "include_xlsx": 1 if x.include else 0,
        })
    return out


def _read_xlsx_rows() -> list[dict]:
    """从源 xlsx 读取行（首次导入 / 兜底回退用）。"""
    p = _xlsx_path()
    if not p.exists():
        return []
    return _read_xlsx_rows_from(p)


def import_from_xlsx(force: bool = False) -> dict:
    """把源 xlsx 首次导入 `scan_list_channel`（幂等：已存在则按需更新）。

    - force=False：仅当表为空时导入（避免覆盖扫描后的最新状态）。
    - force=True ：强制按 xlsx 重建明细（不动已有 in_m3u / 扫描结果字段）。
    返回 {"imported": n, "total": m, "source": "xlsx"|"db"}。
    """
    if not force and _count("scan_list_channel") > 0:
        return {"imported": 0, "total": _count("scan_list_channel"),
                "source": "db", "skipped": True}
    rows = _read_xlsx_rows()
    if not rows:
        return {"imported": 0, "total": _count("scan_list_channel"),
                "source": "xlsx", "error": "xlsx 不存在或无可解析行"}
    now = _now()
    live_urls = _live_urls()
    n_new, n_upd = 0, 0
    with db() as conn:
        for r in rows:
            in_m3u = 1 if r["url"] in live_urls else 0
            exist = conn.execute(
                "SELECT id FROM scan_list_channel WHERE url=?", (r["url"],)).fetchone()
            if exist:
                # 只补齐清单侧字段，不覆盖已由扫描填写的扫描结果/订阅状态
                conn.execute(
                    """UPDATE scan_list_channel
                       SET seq=?, unicast_url=?, remark_name=?,
                           resolution=COALESCE(resolution, ?),
                           include_xlsx=?, updated_at=?
                       WHERE id=?""",
                    (r["seq"], r["unicast_url"], r["remark_name"],
                     r["resolution"], r["include_xlsx"], now, exist["id"]))
                n_upd += 1
            else:
                conn.execute(
                    """INSERT INTO scan_list_channel
                       (seq, url, unicast_url, remark_name, resolution,
                        in_m3u, include_xlsx, baseline_version,
                        created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,0,?,?)""",
                    (r["seq"], r["url"], r["unicast_url"], r["remark_name"],
                     r["resolution"], in_m3u, r["include_xlsx"], now, now))
                n_new += 1
    _log_change("import", None, None, None, None,
                note=f"从 xlsx 导入扫描清单：新增 {n_new}，更新 {n_upd}")
    return {"imported": n_new, "updated": n_upd, "total": len(rows),
            "source": "xlsx"}


# ---------------------------------------------------------------- 订阅状态同步
def _live_urls() -> set[str]:
    try:
        return {r["url"] for r in query_all(
            "SELECT url FROM channel WHERE source='m3u'")}
    except Exception:
        return set()


_SYNC_THROTTLE_SEC = 2.0
_last_sync_at = 0.0


def sync_included_marks(force: bool = False) -> int:
    """按**播放地址**匹配在用清单，刷新 `scan_list_channel.in_m3u`。

    返回订阅状态发生变化的条数。同时把变化写入 `scan_list_change`（便于追溯）。

    节流：同一进程内 2 秒内重复调用直接返回 0（一次页面渲染会触发
    明细/统计/诊断多处读取，全表扫描在 NAS 机械盘上很慢，可能导致接口超时）。
    """
    global _last_sync_at
    if _count("scan_list_channel") == 0:
        return 0
    if not force:
        import time as _time
        if _time.time() - _last_sync_at < _SYNC_THROTTLE_SEC:
            return 0
    live = _live_urls()
    now = _now()
    changed = 0
    with db() as conn:
        rows = conn.execute(
            "SELECT id, url, remark_name, in_m3u FROM scan_list_channel").fetchall()
        for r in rows:
            want = 1 if r["url"] in live else 0
            if (r["in_m3u"] or 0) != want:
                conn.execute(
                    "UPDATE scan_list_channel SET in_m3u=?, updated_at=? WHERE id=?",
                    (want, now, r["id"]))
                changed += 1
                _log_change("included", r["url"], r["remark_name"],
                            "已入库" if r["in_m3u"] else "未入库",
                            "已入库" if want else "未入库",
                            note="按播放地址匹配刷新", conn=conn)
    import time as _time
    _last_sync_at = _time.time()
    return changed


def reconcile_live_channels() -> dict:
    """对账：把在用清单（source='m3u'）中缺失的频道补进扫描清单明细。

    保证「扫描清单 = 入库频道 ∪ 未入库频道」的完整性：
      - 扫描清单必须覆盖所有在用频道，否则固化快照缺频道 → 下一轮扫描
        会把已在用频道重复判为「新增」；
      - 且「扫描频道总数 = 入库 + 未入库」恒成立，「全量频道订阅」数量也随之自洽。

    幂等：只补齐缺失的 url，已存在的跳过。返回 {added, live_total, scanlist_total}。

    **绝不抛异常、绝不破坏降级链**：
      - 扫描清单为空（尚未从 xlsx 初始化、或源文件缺失等待 channel 表兜底）→ 直接返回，
        不做写操作，避免把兜底读取劫持成 db 读取；
      - 旧库缺列 / 写入失败 → 记录 LAST_ERROR 后跳过本次对账，不影响后续读取。
    """
    # 空表跳过：此时应由 list_channels 的降级链（xlsx 导入→xlsx 兜底→channel 表）处理
    if _count("scan_list_channel") == 0:
        return {"added": 0, "live_total": 0, "scanlist_total": 0}
    try:
        live = query_all(
            "SELECT url, remark_name, norm_name, resolution, video_codec, "
            "audio_codec, audio_channels, frame_rate, last_online "
            "FROM channel WHERE source='m3u'")
    except Exception as e:  # noqa: BLE001
        _note("reconcile", e)
        return {"added": 0, "live_total": 0,
                "scanlist_total": _count("scan_list_channel")}
    live = [dict(r) for r in live]
    live = [r for r in live if (r.get("url") or "").strip()]
    if not live:
        return {"added": 0, "live_total": 0,
                "scanlist_total": _count("scan_list_channel")}
    existing: set = set()
    try:
        existing = {r["url"] for r in query_all(
            "SELECT url FROM scan_list_channel")}
    except Exception:
        existing = set()
    now = _now()
    added = 0
    try:
        with db() as conn:
            for r in live:
                url = str(r["url"]).strip()
                if url in existing:
                    continue
                status = "online" if r.get("last_online") else "unknown"
                conn.execute(
                    """INSERT INTO scan_list_channel
                       (url, remark_name, resolution, video_codec, audio_codec,
                        audio_channels, frame_rate, status, in_m3u, baseline_version,
                        created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,1,0,?,?)""",
                    (url, (r.get("remark_name") or r.get("norm_name") or ""),
                     r.get("resolution"), r.get("video_codec"), r.get("audio_codec"),
                     r.get("audio_channels"), r.get("frame_rate"), status, now, now))
                added += 1
    except Exception as e:  # noqa: BLE001  旧库缺列等异常：跳过对账，不影响读取
        _note("reconcile.insert", e)
    if added:
        _log_change("reconcile", None, None, None, None,
                    note=f"对账补齐在用清单到扫描清单：新增 {added} 条")
    return {"added": added, "live_total": len(live),
            "scanlist_total": _count("scan_list_channel")}


def audit_mismatch() -> dict:
    """审计数据一致性：把「入库但扫描清单漏登记」的频道标记到候选清单。

    用户约定（候选清单操作归宿）：增加→入库频道、删除→全删、忽略→退回未入库、
    一键清空→不写入。若按此逻辑统计数据有差异（source='m3u' 却不在 scan_list_channel），
    说明存在「状态错位」频道 —— 把它们标 change_type='missing' 放入候选清单，
    供用户「补登记 / 删除」，而不是静默隐藏。

    幂等。返回 {marked, unmarked, urls}。
    """
    # 空表跳过：降级兜底场景不做审计写操作
    if _count("scan_list_channel") == 0:
        return {"marked": 0, "unmarked": 0, "urls": []}
    try:
        missing = [r["url"] for r in query_all(
            "SELECT url FROM channel WHERE source='m3u' AND url NOT IN "
            "(SELECT url FROM scan_list_channel WHERE url IS NOT NULL AND url<>'')")]
    except Exception as e:  # noqa: BLE001
        _note("audit_mismatch", e)
        return {"marked": 0, "unmarked": 0, "urls": []}
    marked = 0
    if missing:
        try:
            with db() as conn:
                for url in missing:
                    cur = conn.execute(
                        "UPDATE channel SET change_type='missing', handled=0, "
                        "updated_at=? WHERE url=? AND source='m3u' "
                        "AND change_type IS NULL",
                        (_now(), url))
                    marked += cur.rowcount
        except Exception as e:  # noqa: BLE001
            _note("audit_mismatch.mark", e)
    # 清理已补登记但仍标 missing 的残留（url 已回到 scan_list）
    unmarked = 0
    try:
        with db() as conn:
            cur = conn.execute(
                "UPDATE channel SET change_type=NULL, updated_at=? "
                "WHERE change_type='missing' AND url IN "
                "(SELECT url FROM scan_list_channel WHERE url IS NOT NULL AND url<>'')",
                (_now(),))
            unmarked = cur.rowcount
    except Exception as e:  # noqa: BLE001
        _note("audit_mismatch.unmark", e)
    if marked:
        _log_change("audit-mismatch", None, None, None, None,
                    note=f"审计发现 {marked} 条入库频道漏登记扫描清单，已标记到候选清单")
    return {"marked": marked, "unmarked": unmarked, "urls": missing}


# ---------------------------------------------------------------- 读取（供前端/模块）
_WANT_COLS = ("seq", "url", "unicast_url", "remark_name", "group_title", "resolution",
              "video_codec", "audio_codec", "audio_channels", "audio_tracks",
              "frame_rate", "hdr",
              "status", "in_m3u", "include_xlsx", "baseline_version",
              "latest_scan_at", "last_online")


def _parse_tracks(raw) -> list:
    """把库里的 audio_tracks JSON 解析成列表（失败返回空列表，绝不抛异常）。"""
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    try:
        v = json.loads(raw)
        return v if isinstance(v, list) else []
    except Exception:
        return []


def _keep_multi() -> bool:
    """多音轨保护开关（keep_multi_audio_track，默认开启）。"""
    try:
        return str(load_config().get("keep_multi_audio_track", "1") or "1") == "1"
    except Exception:  # noqa: BLE001
        return True


def _db_cols() -> list[str]:
    """实际表列（兼容旧库缺列，避免 SELECT 报错导致整块空白）。"""
    try:
        rows = query_all("PRAGMA table_info(scan_list_channel)")
        have = {r["name"] for r in rows}
    except Exception:
        return list(_WANT_COLS)
    return [c for c in _WANT_COLS if c in have] or list(_WANT_COLS)


def _rows_from_db(baseline_only: bool = False) -> list[dict]:
    """从 DB 读取扫描清单明细（baseline_only=True 时只取已进入基准的条目）。"""
    if _count("scan_list_channel") == 0:
        return []
    cols = _db_cols()
    sql = ("SELECT " + ", ".join(cols) + " FROM scan_list_channel")
    params: tuple = ()
    if baseline_only and "baseline_version" in cols:
        ver = current_baseline_version()
        sql += " WHERE baseline_version=?"
        params = (ver,)
    sql += " ORDER BY " + ("seq ASC, id ASC" if "seq" in cols else "id ASC")
    rows = query_all(sql, params)
    out = []
    for r in rows:
        d = dict(r)
        if not (d.get("url") or "").strip():
            continue
        name = d.get("remark_name") or ""
        out.append({
            "url": d["url"],
            "norm_name": name, "display_name": name, "remark_name": name,
            "tvg_id": "", "tvg_name": name,
            "group_title": d.get("group_title") or "",   # 用户在入库前预设的分组
            "resolution": d.get("resolution"),
            "video_codec": d.get("video_codec") or "",
            "audio_codec": d.get("audio_codec") or "",
            "audio_channels": d.get("audio_channels") or "",
            "audio_tracks": _parse_tracks(d.get("audio_tracks")),
            "frame_rate": d.get("frame_rate") or "",
            "hdr": d.get("hdr") or "",
            "status": d.get("status") or "",
            "unicast_url": d.get("unicast_url"),
            "include_xlsx": bool(d.get("include_xlsx")),
            "seq": d.get("seq") or 0,
            "in_m3u": bool(d.get("in_m3u")),
            "baseline_version": d.get("baseline_version") or 0,
            "latest_scan_at": d.get("latest_scan_at") or "",
            "_src": "db",
        })
    return out


def _rows_from_xlsx() -> list[dict]:
    """兜底：直接读 xlsx 并叠加 DB 订阅状态（保证 DB 为空时也可用）。"""
    rows = _read_xlsx_rows()
    if not rows:
        return []
    live = _live_urls()
    out = []
    for r in rows:
        name = r["remark_name"] or ""
        out.append({
            "url": r["url"],
            "norm_name": name, "display_name": name, "remark_name": name,
            "tvg_id": "", "tvg_name": name, "group_title": "",
            "resolution": r["resolution"],
            "video_codec": "", "audio_codec": "", "audio_channels": "", "audio_tracks": [],
            "frame_rate": "", "hdr": "", "status": "",
            "unicast_url": r["unicast_url"],
            "include_xlsx": bool(r["include_xlsx"]),
            "seq": r["seq"],
            "in_m3u": r["url"] in live,
            "baseline_version": 0, "latest_scan_at": "",
            "_src": "xlsx",
        })
    return out


def _rows_from_channel_table() -> list[dict]:
    """最后兜底：源 xlsx 不可用时，用 `channel` 表已知地址构建扫描清单。

    保证两个模块**永远有数据可展示**（不会因文件缺失而整页空白）。
    入库判定同样是「地址是否在在用列表(source='m3u')」。
    """
    try:
        rows = query_all(
            "SELECT url, unicast_url, remark_name, display_name, norm_name, "
            "resolution, source FROM channel WHERE url IS NOT NULL AND url<>''")
    except Exception:
        return []
    live = _live_urls()
    seen: set[str] = set()
    out = []
    for i, r in enumerate(rows, start=1):
        url = str(r["url"]).strip()
        if not url or url in seen:
            continue
        seen.add(url)
        name = (r["remark_name"] or r["display_name"] or r["norm_name"] or "")
        out.append({
            "url": url,
            "norm_name": name, "display_name": name, "remark_name": name,
            "tvg_id": "", "tvg_name": name, "group_title": "",
            "resolution": r["resolution"],
            "video_codec": "", "audio_codec": "", "audio_channels": "", "audio_tracks": [],
            "frame_rate": "", "hdr": "", "status": "",
            "unicast_url": r["unicast_url"],
            "include_xlsx": False, "seq": i,
            "in_m3u": url in live,
            "baseline_version": 0, "latest_scan_at": "",
            "_src": "channel",
        })
    return out


# 最近一次读取链的降级原因（供 /api/scan-list/debug 展示，便于定位"空白"）
LAST_ERROR: dict = {}


def _note(stage: str, e: Exception) -> None:
    LAST_ERROR[stage] = f"{type(e).__name__}: {e}"
    try:
        print(f"[scanlist] {stage} 失败：{type(e).__name__}: {e}", flush=True)
    except Exception:
        pass


def list_channels() -> list[dict]:
    """扫描清单频道列表（统一入口）。

    读取优先级：
      1) DB 已固化基准 → 取**基准快照**（分析稳定可追溯）；
      2) DB 有明细但未固化 → 取**最新明细**（并实时刷订阅状态）；
      3) DB 为空 → 触发**首次导入**（xlsx → DB）后再读；
      4) 仍为空 → 直接读 xlsx 兜底；
      5) xlsx 也不可用 → 用 `channel` 表已知地址兜底（保证不空白）。

    **铁律：本函数绝不向外抛异常**——任何一级失败都记入 LAST_ERROR 并降级到
    下一级，保证「扫描清单未入库 / 全量订阅 / 扫描清单分析」三个模块永远有数据
    或有明确原因，绝不会因异常导致接口 500、前端整块空白。
    """
    LAST_ERROR.clear()
    try:
        _ensure_initialized()
    except Exception as e:  # noqa: BLE001
        _note("ensure_initialized", e)
    if _count("scan_list_channel") > 0:
        try:
            sync_included_marks()   # 读取前刷新订阅状态（幂等 + 节流）
        except Exception as e:  # noqa: BLE001
            _note("sync_included_marks", e)
        try:
            rows = _rows_from_db(baseline_only=False)
        except Exception as e:  # noqa: BLE001
            _note("rows_from_db", e)
            rows = []
        if rows:
            return rows
    try:
        rows = _rows_from_xlsx()
    except Exception as e:  # noqa: BLE001
        _note("rows_from_xlsx", e)
        rows = []
    if rows:
        return rows
    try:
        return _rows_from_channel_table()
    except Exception as e:  # noqa: BLE001
        _note("rows_from_channel", e)
        return []


def reimport(force: bool = True) -> dict:
    """强制重建扫描清单：清空明细表并从源 xlsx 重新导入。

    供页面「重新导入」按钮调用，用于自愈（如早期版本未落库、或换了新的源清单）。
    返回导入结果；失败时带 `error` 字段便于前端提示。
    """
    try:
        with db() as conn:
            conn.execute("DELETE FROM scan_list_channel")
        res = import_from_xlsx(force=True)
        res["reimported"] = True
        try:
            sync_included_marks()
        except Exception:
            pass
        return res
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _ensure_initialized() -> None:
    """确保扫描清单已初始化：DB 为空则从 xlsx 首次导入。"""
    if _count("scan_list_channel") > 0:
        return
    try:
        import_from_xlsx(force=False)
    except Exception:
        pass


def not_included() -> list[dict]:
    """扫描清单中「未入库」（地址不在在用列表）的频道。"""
    return [r for r in list_channels() if not r["in_m3u"]]


def upsert_from_channel(row: dict) -> bool:
    """把 channel 表的一条扫描发现（source='scan'）写入 `scan_list_channel`。

    用于「忽略新增频道」：用户不采纳到在用清单，但希望该频道回到
    「扫描清单未入库」列表继续存在 —— 这里把它写进扫描清单明细
    （url 唯一：已存在则更新，不存在则新建），不改变在用清单。
    返回是否发生了写入。
    """
    url = (row.get("url") or "").strip()
    if not url:
        return False
    name = (row.get("remark_name") or row.get("norm_name") or "").strip()
    now = _now()
    status = row.get("status") or "unknown"
    if status == "unknown" and row.get("last_online"):
        status = "online"
    # 入库判定：source='m3u'（在用）→ 已入库；否则未入库。
    # 用于「忽略新增」（source='scan'，in_m3u=0）与「补登记」（source='m3u'，in_m3u=1）。
    in_m3u = 1 if (row.get("source") == "m3u") else 0
    trk = row.get("audio_tracks") or ""
    if isinstance(trk, list):
        try:
            trk = json.dumps(trk, ensure_ascii=False)
        except Exception:
            trk = ""
    with db() as conn:
        exist = conn.execute(
            "SELECT id FROM scan_list_channel WHERE url=?", (url,)).fetchone()
        if exist:
            conn.execute(
                """UPDATE scan_list_channel SET
                   remark_name=COALESCE(NULLIF(?,''),remark_name),
                   resolution=COALESCE(NULLIF(?,''),resolution),
                   video_codec=COALESCE(NULLIF(?,''),video_codec),
                   audio_codec=COALESCE(NULLIF(?,''),audio_codec),
                   audio_channels=COALESCE(NULLIF(?,''),audio_channels),
                   audio_tracks=COALESCE(NULLIF(?,''),audio_tracks),
                   frame_rate=COALESCE(NULLIF(?,''),frame_rate),
                   hdr=COALESCE(NULLIF(?,''),hdr),
                   status=?, in_m3u=?, latest_scan_at=?, updated_at=? WHERE id=?""",
                (name, row.get("resolution"), row.get("video_codec"),
                 row.get("audio_codec"), row.get("audio_channels"),
                 trk, row.get("frame_rate"), row.get("hdr"),
                 status, in_m3u, now, now, exist["id"]))
        else:
            conn.execute(
                """INSERT INTO scan_list_channel
                   (url, remark_name, resolution, video_codec, audio_codec,
                    audio_channels, audio_tracks, frame_rate, hdr, status, in_m3u,
                    baseline_version, latest_scan_at, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,0,?,?,?)""",
                (url, name, row.get("resolution"), row.get("video_codec"),
                 row.get("audio_codec"), row.get("audio_channels"),
                 trk, row.get("frame_rate"), row.get("hdr"), status, in_m3u,
                 now, now, now))
    return True


def delete_scan_channels(urls: list[str]) -> int:
    """从扫描清单明细里删除指定地址的频道（用于「扫描清单未入库」的删除）。

    返回实际删除条数。删除前会写变更日志（可追溯）。
    """
    urls = [str(u).strip() for u in (urls or []) if str(u).strip()]
    if not urls:
        return 0
    qs = ",".join("?" for _ in urls)
    names = {}
    try:
        rows = query_all(
            f"SELECT url, remark_name FROM scan_list_channel WHERE url IN ({qs})",
            tuple(urls))
        names = {r["url"]: r["remark_name"] or "" for r in rows}
    except Exception:
        pass
    with db() as conn:
        cur = conn.execute(
            f"DELETE FROM scan_list_channel WHERE url IN ({qs})", tuple(urls))
    n = cur.rowcount
    for u in urls:
        _log_change("delete", u, names.get(u, ""), "未入库", "已删除",
                    note="扫描清单未入库频道删除")
    return n


def update_item(url: str, remark_name: Optional[str] = None,
                group_title: Optional[str] = None) -> dict:
    """编辑「扫描清单未入库」里的一条频道（备注名称 / 预设分组）。

    只改人工维护字段，**不动**扫描回填的技术参数（分辨率/音视频/状态）与
    订阅状态（in_m3u）。返回该条更新后的数据。
    - remark_name / group_title 传 None → 该字段保持不变；传 "" → 清空。
    """
    url = (url or "").strip()
    if not url:
        raise ValueError("缺少播放地址")
    sets, vals = [], []
    if remark_name is not None:
        sets.append("remark_name=?"); vals.append(str(remark_name).strip())
    if group_title is not None:
        sets.append("group_title=?"); vals.append(str(group_title).strip())
    if not sets:
        raise ValueError("没有需要更新的字段")
    sets.append("updated_at=?"); vals.append(_now())
    vals.append(url)
    with db() as conn:
        cur = conn.execute(
            f"UPDATE scan_list_channel SET {', '.join(sets)} WHERE url=?",
            tuple(vals))
        if cur.rowcount == 0:
            raise ValueError("该地址不在扫描清单中")
        row = conn.execute(
            "SELECT url, remark_name, group_title FROM scan_list_channel "
            "WHERE url=?", (url,)).fetchone()
    d = dict(row) if row else {"url": url}
    _log_change("edit", url, d.get("remark_name") or "", None, None,
                note=("扫描清单编辑：" + "、".join(
                    s.split("=")[0] for s in sets if not s.startswith("updated"))))
    return d


# ---------------------------------------------------------------- 统计/分析
def stats() -> dict:
    """扫描清单分析：总量 / 已入库 / 未入库 / 分辨率分布。"""
    audit_mismatch()   # 审计：把「入库但漏登记」的差异频道标记到候选清单（不静默补齐）
    rows = list_channels()
    total = len(rows)
    included = sum(1 for r in rows if r["in_m3u"])
    dist: dict[str, dict] = {}
    for r in rows:
        res = r.get("resolution") or "未知"
        d = dist.setdefault(res, {"count": 0, "included": 0})
        d["count"] += 1
        if r["in_m3u"]:
            d["included"] += 1
    resolution_dist = []
    for k, v in sorted(dist.items(), key=lambda kv: (_RES_ORDER.get(kv[0], 99), kv[0])):
        resolution_dist.append({
            "resolution": k, "count": v["count"],
            "included": v["included"],
            "excluded": v["count"] - v["included"],
        })
    base = active_baseline()
    return {
        "total": total, "included": included, "excluded": total - included,
        "resolution_dist": resolution_dist,
        "source": (rows[0]["_src"] if rows else "db"),
        "baseline_version": current_baseline_version(),
        "baseline_at": (base or {}).get("created_at"),
    }


def build_all_m3u() -> str:
    """基于扫描清单**全部频道**生成 all.m3u（不分是否在用，group-title 区分）。"""
    rows = list_channels()
    lines = ["#EXTM3U"]
    for r in rows:
        name = r.get("remark_name") or r.get("norm_name") or "频道"
        res = r.get("resolution")
        disp = f"{name}-{res}" if res else name
        grp = "已入库" if r["in_m3u"] else "未入库"
        lines.append(
            f'#EXTINF:-1 tvg-id="{name}" tvg-name="{name}" '
            f'group-title="{grp}",{disp}')
        lines.append(r["url"])
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- 变更日志
def _log_change(kind: str, url: Optional[str], name: Optional[str],
                old: Optional[str], new: Optional[str],
                baseline_version: int = 0, scan_run_id: Optional[int] = None,
                note: str = "", conn=None) -> None:
    """写一条变更记录。

    注意：**绝不可在已持有 db() 连接的循环内再开连接**（SQLite 写锁会互相等待
    直至超时，造成假死）。因此支持传入既有 conn；未传时才自建连接。
    """
    if not _table_exists("scan_list_change"):
        return
    params = (_now(), kind, url, name, old, new,
              baseline_version, scan_run_id, note)
    sql = ("""INSERT INTO scan_list_change
              (changed_at, change_kind, url, name, old_value, new_value,
               baseline_version, scan_run_id, note)
              VALUES (?,?,?,?,?,?,?,?,?)""")
    if conn is not None:
        try:
            conn.execute(sql, params)
        except Exception:
            pass
        return
    try:
        with db() as c:
            c.execute(sql, params)
    except Exception:
        pass


def list_changes(limit: int = 200) -> list[dict]:
    if not _table_exists("scan_list_change"):
        return []
    rows = query_all(
        "SELECT * FROM scan_list_change ORDER BY id DESC LIMIT ?", (limit,))
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 基准固化快照
def _snapshot_rows(conn, version: int, rows: list[dict]) -> int:
    """把明细写入 `scan_list_baseline_item`（该版本的快照明细）。

    后续扫描拿这份快照与本次结果比对 → 新增 / 失效 / 分辨率变化。
    失败不抛异常（记录到 LAST_ERROR），返回成功写入条数。
    """
    try:
        conn.execute("DELETE FROM scan_list_baseline_item WHERE version=?",
                     (version,))
        data = []
        for r in rows:
            trk = r.get("audio_tracks")
            trk_s = (json.dumps(trk, ensure_ascii=False)
                     if isinstance(trk, list) else (trk or ""))
            data.append((version, r.get("url") or "", r.get("remark_name") or "",
                         r.get("resolution") or "", r.get("video_codec") or "",
                         r.get("audio_codec") or "",
                         r.get("audio_channels") or "", trk_s,
                         r.get("frame_rate") or "", r.get("hdr") or "",
                         r.get("status") or "",
                         1 if r.get("in_m3u") else 0, _now()))
        conn.executemany(
            """INSERT OR REPLACE INTO scan_list_baseline_item
               (version, url, remark_name, resolution, video_codec,
                audio_codec, audio_channels, audio_tracks, frame_rate, hdr,
                status, in_m3u, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""", data)
        return len(data)
    except Exception as e:  # noqa: BLE001
        _note("snapshot_rows", e)
        return 0


def ensure_baseline_snapshot() -> dict:
    """确保**当前生效基准**有明细快照；老库升级后自动补齐。

    迁移到 NAS 时若 DB 里已有 baseline_version 但没有 _item 明细
    （本版才引入），这里会用当前扫描清单明细补一版，避免首轮扫描
    把整网在线地址全报成「新增」。
    """
    b = active_baseline()
    if not b:
        return {"ok": False, "msg": "尚无基准版本", "items": 0}
    ver = b.get("version")
    existed = 0
    try:
        existed = query_one(
            "SELECT COUNT(*) c FROM scan_list_baseline_item WHERE version=?",
            (ver,))["c"]
    except Exception as e:  # noqa: BLE001
        _note("ensure_baseline_snapshot", e)
    if existed:
        return {"ok": True, "version": ver, "items": existed, "backfilled": False}
    rows = list_channels()
    if not rows:
        return {"ok": False, "version": ver, "items": 0, "msg": "扫描清单为空"}
    with db() as conn:
        n = _snapshot_rows(conn, ver, rows)
    if n:
        _log_change("baseline", None, None, None, f"v{ver}",
                    baseline_version=ver,
                    note=f"补齐扫描清单基准 v{ver} 的明细快照（{n} 条）")
    return {"ok": bool(n), "version": ver, "items": n, "backfilled": bool(n)}


def freeze_baseline(reason: str = "扫描清单固化",
                    source: str = "scan",
                    scan_run_id: Optional[int] = None) -> dict:
    """把**当前最新明细**固化为新的扫描清单基准快照（版本 +1）。

    步骤：计算当前统计 → 写入 `scan_list_baseline`（active=1，旧版置 0）
          → 把被固化的 url 标记 `baseline_version = 新版本号`
          → 记录变更（baseline）。
    返回 {ok, version, total, included, excluded, resolution_dist}。
    """
    _ensure_initialized()
    reconcile_live_channels()   # 固化前对账：快照明细必须完整覆盖在用清单
    rows = list_channels()
    if not rows:
        return {"ok": False, "msg": "扫描清单为空，无法固化"}
    st = stats()
    ver = 0
    with db() as conn:
        cur = conn.execute("SELECT MAX(version) v FROM scan_list_baseline").fetchone()
        ver = ((cur["v"] if cur and cur["v"] is not None else 0) or 0) + 1
        conn.execute("UPDATE scan_list_baseline SET active=0")
        conn.execute(
            """INSERT INTO scan_list_baseline
               (version, created_at, reason, source, scan_run_id,
                total, included, excluded, res_dist_json, active)
               VALUES (?,?,?,?,?,?,?,?,?,1)""",
            (ver, _now(), reason, source, scan_run_id,
             st["total"], st["included"], st["excluded"],
             json.dumps(st["resolution_dist"], ensure_ascii=False)))
        # 标记进入基准的明细
        conn.execute(
            "UPDATE scan_list_channel SET baseline_version=?, updated_at=?",
            (ver, _now()))
        # ---- 写入**明细快照**：后续扫描拿它比对，得出新增/失效/分辨率变化 ----
        _snapshot_rows(conn, ver, rows)
        try:
            # 只保留最近 5 版的明细快照，避免库无限膨胀
            conn.execute(
                "DELETE FROM scan_list_baseline_item WHERE version <= ?", (ver - 5,))
        except Exception as e:  # noqa: BLE001
            _note("freeze_baseline.prune", e)
    _log_change("baseline", None, None, None, f"v{ver}",
                baseline_version=ver, scan_run_id=scan_run_id,
                note=f"固化扫描清单基准 v{ver}（{reason}）："
                     f"共 {st['total']} 条，已入库 {st['included']}，未入库 {st['excluded']}")
    return {"ok": True, "version": ver, "total": st["total"],
            "included": st["included"], "excluded": st["excluded"],
            "resolution_dist": st["resolution_dist"], "source": source}


def ensure_first_baseline() -> dict:
    """首次扫描完成 / 首次固化时生成 v1 基准（若尚无基准）。

    若已有基准则跳过。返回 {created: bool, version, ...}。
    """
    if active_baseline():
        return {"created": False, "version": current_baseline_version()}
    res = freeze_baseline(reason="首次生成基准快照（初始导入）", source="xlsx")
    return {"created": bool(res.get("ok")), **res}


# ---------------------------------------------------------------- 扫描同步
def apply_scan_results(probe_map: dict, scan_run_id: Optional[int] = None) -> dict:
    """把一次扫描的探测结果同步进扫描清单明细。

    入参 probe_map：{url: {"ok":bool, "resolution":.., "video":.., "audio":..,
                          "channels":.., "frame_rate":..}}（由 scanner 提供）。
    行为：对清单内每个 url——
      - 命中且探测成功 → 回填 video/audio/channels/frame_rate/resolution，
        status='online'，latest_scan_at/last_online=now；
      - 命中但失败     → status='offline'，latest_scan_at=now；
      - 未命中         → status='offline'（本轮未探测到）。
    变更写入 `scan_list_change`（kind=status/res）。
    返回 {updated, online, offline, res_changed}。
    """
    _ensure_initialized()
    if _count("scan_list_channel") == 0:
        return {"updated": 0, "online": 0, "offline": 0, "res_changed": 0}
    now = _now()
    updated = online = offline = res_changed = 0
    with db() as conn:
        rows = conn.execute(
            "SELECT id, url, remark_name, resolution, status, "
            "audio_codec, audio_channels, audio_tracks FROM scan_list_channel"
        ).fetchall()
        for r in rows:
            pr = probe_map.get(r["url"])
            old_status = r["status"] or "unknown"
            if pr is None:
                new_status = "offline"
                if old_status != new_status:
                    conn.execute(
                        "UPDATE scan_list_channel SET status=?, latest_scan_at=?, "
                        "updated_at=? WHERE id=?",
                        (new_status, now, now, r["id"]))
                    _log_change("status", r["url"], r["remark_name"],
                                old_status, new_status, scan_run_id=scan_run_id,
                                note="本轮未探测到", conn=conn)
                    updated += 1
                else:
                    conn.execute(
                        "UPDATE scan_list_channel SET latest_scan_at=? WHERE id=?",
                        (now, r["id"]))
                offline += 1
                continue

            if not pr.get("ok"):
                new_status = "offline"
                conn.execute(
                    "UPDATE scan_list_channel SET status=?, latest_scan_at=?, "
                    "updated_at=? WHERE id=?",
                    (new_status, now, now, r["id"]))
                if old_status != new_status:
                    _log_change("status", r["url"], r["remark_name"],
                                old_status, new_status, scan_run_id=scan_run_id,
                                note="探测失败", conn=conn)
                offline += 1
                updated += 1
                continue

            # 在线：回填扫描结果
            new_res = (pr.get("resolution") or "").strip()
            old_res = (r["resolution"] or "").strip()
            # 多音轨明细（JSON）。**只有探测到音轨时才写**，
            # 传空串走 COALESCE 保留旧值，避免一次无声探测把历史明细清掉。
            _tracks = pr.get("audio_tracks") or []
            _audio = pr.get("audio")
            _chans = pr.get("channels")
            # 多音轨保护：库中已记录 ≥2 轨而本次只探到 1 轨 → 疑似采样漏轨，
            # 保留库中记录，避免把已确认的 AC3 5.1 降级成 MP2 2.0。
            try:
                _old_tracks = _parse_tracks(r["audio_tracks"])
            except Exception:  # noqa: BLE001  # 旧库可能还没补列
                _old_tracks = []
            if len(_old_tracks) >= 2 and len(_tracks) == 1 and _keep_multi():
                _tracks = _old_tracks
                _audio = r["audio_codec"] or _audio
                _chans = r["audio_channels"] or _chans
            try:
                trk = json.dumps(_tracks, ensure_ascii=False) if _tracks else ""
            except Exception:
                trk = ""
            conn.execute(
                """UPDATE scan_list_channel
                   SET status='online', video_codec=COALESCE(?,video_codec),
                       audio_codec=COALESCE(?,audio_codec),
                       audio_channels=COALESCE(?,audio_channels),
                       frame_rate=COALESCE(?,frame_rate),
                       hdr=COALESCE(NULLIF(?,''),hdr),
                       audio_tracks=COALESCE(NULLIF(?,''),audio_tracks),
                       resolution=COALESCE(NULLIF(?,''),resolution),
                       latest_scan_at=?, last_online=?, updated_at=?
                   WHERE id=?""",
                (pr.get("video"), _audio, _chans,
                 pr.get("frame_rate"), pr.get("hdr"), trk, new_res,
                 now, now, now, r["id"]))
            online += 1
            updated += 1
            if old_res and new_res and old_res != new_res:
                res_changed += 1
                _log_change("res", r["url"], r["remark_name"],
                            old_res, new_res, scan_run_id=scan_run_id,
                            note="扫描分辨率与清单基准不一致", conn=conn)
            if old_status != "online":
                _log_change("status", r["url"], r["remark_name"],
                            old_status, "online", scan_run_id=scan_run_id,
                            note="探测在线", conn=conn)
    return {"updated": updated, "online": online,
            "offline": offline, "res_changed": res_changed}


# ---------------------------------------------------------------- 诊断
def debug() -> dict:
    """数据源诊断：DB 明细/基准状态 + xlsx 可读性（用于前端提示）。"""
    p = _xlsx_path()
    info: dict = {
        "path": str(p), "source_dir": str(SOURCE_DIR),
        "xlsx_exists": p.exists(), "xlsx_readable": False, "xlsx_rows": 0,
        "xlsx_readonly": False, "read_error": "",
        "db_total": _count("scan_list_channel"),
        "baseline_version": current_baseline_version(),
        "baseline_at": (active_baseline() or {}).get("created_at"),
        "live_count": 0, "total": 0, "included": 0, "excluded": 0,
        "source": "db",
    }
    if p.exists():
        try:
            import os as _os
            info["xlsx_readonly"] = not _os.access(str(p), _os.W_OK)
        except Exception:
            info["xlsx_readonly"] = True
        try:
            info["xlsx_rows"] = len(_read_xlsx_rows())
            info["xlsx_readable"] = True
        except Exception as e:  # noqa: BLE001
            info["read_error"] = f"{type(e).__name__}: {e}"
    else:
        info["read_error"] = f"未找到文件：{p}"
    try:
        info["live_count"] = query_one(
            "SELECT COUNT(*) c FROM channel WHERE source='m3u'")["c"]
    except Exception:
        pass
    st = stats()
    info.update({k: st[k] for k in ("total", "included", "excluded")})
    info["source"] = st["source"]
    # 向后兼容别名：旧前端读 exists / readable / readonly，这里同时给出，
    # 避免前后端版本不一致时误报「未找到扫描清单文件」。
    info["exists"] = info["xlsx_exists"]
    info["readable"] = info["xlsx_readable"]
    info["readonly"] = info["xlsx_readonly"]
    # 读取链降级原因（一级失败即记录，用于定位"空白"）
    info["last_error"] = dict(LAST_ERROR)
    try:
        import sys as _sys, platform as _plat
        info["python"] = _sys.version.split()[0]
        info["platform"] = _plat.platform()
        info["cwd"] = str(_sys.modules['__main__'].__file__ or "")
    except Exception:
        pass
    try:
        info["source_dir_listing"] = sorted(
            q.name for q in SOURCE_DIR.glob("*"))[:40] if SOURCE_DIR.exists() else []
    except Exception as e:  # noqa: BLE001
        info["source_dir_listing"] = [f"列目录失败：{e}"]
    return info
