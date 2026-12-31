"""REST API 路由。"""
from __future__ import annotations

import datetime as _dt
import json
import threading
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, File, HTTPException, Query, UploadFile
from fastapi.responses import PlainTextResponse

from ..config import M3U_OUTPUT, load_config, save_config
from ..db import db, query_all, query_one
from ..ingest.merge import import_all, match_catchup
from ..m3u.generator import generate_m3u
from ..models import (BatchGroupUpdate, ChannelEdit, ChannelSortUpdate,
                      ChannelUpdate, ConfigUpdate)
from ..notify.telegram import push
from ..safety import (KIND_LIVE, backup_list, list_backups, log_change,
                      mark_daily_change, nightly_backup, pending_daily,
                      read_log, restore_backup)
from ..scan.scanner import build_display, run_scan

router = APIRouter()

# 构建版本（用于确认容器跑的是不是最新代码：
# 访问 http://<host>:8912/api/version ，若返回 404 说明镜像是旧的，需要 --build 重建）
BUILD_ID = "2026.12.31.4"

# 扫描状态（单例内存标记）
SCAN_STATE = {
    "running": False,
    "last": None,
    # 实时进度：{"done","total","online","phase","started_at","updated_at"}
    "progress": None,
    # 中途取消标志：/api/scan/stop 置 True，run_scan 在探测循环里检查
    "cancel": False,
}

# 固化串行锁：避免并发处理变化时重复固化
_FREEZE_LOCK = threading.Lock()


def _now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@router.get("/api/version")
def api_version():
    """构建版本探针：确认容器运行的是不是最新代码（404 = 旧镜像，需 --build 重建）。"""
    from ..scanlist import debug as sl_debug
    try:
        d = sl_debug()
    except Exception as e:  # noqa: BLE001
        d = {"error": f"{type(e).__name__}: {e}"}
    return {
        "build": BUILD_ID,
        "port": 8912,
        "scan_list": {
            "total": d.get("total"), "included": d.get("included"),
            "excluded": d.get("excluded"), "source": d.get("source"),
            "db_total": d.get("db_total"), "live_count": d.get("live_count"),
            "xlsx_exists": d.get("xlsx_exists"), "xlsx_readable": d.get("xlsx_readable"),
            "xlsx_rows": d.get("xlsx_rows"), "read_error": d.get("read_error"),
            "path": d.get("path"), "last_error": d.get("last_error"),
        },
    }


def _maybe_auto_freeze() -> dict | None:
    """若「频道变化」清单已全部处理完成，自动固化当前扫描+在用清单为下一轮基准。

    判定依据：最近一次扫描产生了变化（new_count / offline > 0），且当前无待处理变化，
    且该轮扫描尚未固化过（活动版本的 created_at 严格晚于扫描完成时间）。
    返回固化结果；未满足条件返回 None。
    """
    with _FREEZE_LOCK:
        try:
            from ..baseline import freeze_status, freeze_baseline, active_version
            st = freeze_status()
            # 仍有待处理 → 不固化
            if st["pending"] > 0:
                return None
            # 本轮已被「一键清空/忽略」→ 明确不固化
            if st.get("discarded"):
                return None
            # 最近一次扫描是否有变化
            run = query_one(
                "SELECT id, finished_at, new_count, offline, res_count, "
                "COALESCE(discarded,0) AS discarded FROM scan_run "
                "ORDER BY id DESC LIMIT 1")
            if not run:
                return None
            if run["discarded"]:
                return None
            if not (run["new_count"] or run["offline"] or run["res_count"]):
                return None
            # 若已对该次扫描固化过（活动版本时间晚于扫描时间）→ 不重复固化
            act = active_version()
            if act and (act.get("created_at") or "") >= (run["finished_at"] or ""):
                return None
            # 固化后由 freeze_baseline 内部统一备份两类清单（有变化才备）
            res = freeze_baseline(reason="频道变化全部处理完成，自动固化")
            log_change("freeze", f"自动固化为 v{res['version']}（在用 {res['live_count']}、扫描 {res['scan_count']}）")
            try:
                import_all(reset=True, backup=False)
                generate_m3u(str(M3U_OUTPUT))
            except Exception:
                pass
            return res
        except Exception:
            return None


# ---------------- 统计 ----------------
@router.get("/api/stats")
def stats():
    # 在用清单 = source='m3u'
    live = query_one("SELECT COUNT(*) c FROM channel WHERE source='m3u'")["c"]
    catchup = query_one(
        "SELECT COUNT(*) c FROM channel WHERE source='m3u' AND support_catchup=1")["c"]
    abnormal = query_one(
        "SELECT COUNT(*) c FROM channel WHERE source='m3u' AND abnormal=1")["c"]
    # 频道变化：待处理 / 全部
    pending = query_one(
        "SELECT COUNT(*) c FROM channel WHERE change_type IS NOT NULL AND handled=0")["c"]
    change_new = query_one(
        "SELECT COUNT(*) c FROM channel WHERE change_type='new' AND handled=0")["c"]
    change_dead = query_one(
        "SELECT COUNT(*) c FROM channel WHERE change_type='dead' AND handled=0")["c"]
    change_res = query_one(
        "SELECT COUNT(*) c FROM channel WHERE change_type='res' AND handled=0")["c"]
    change_missing = query_one(
        "SELECT COUNT(*) c FROM channel WHERE change_type='missing' AND handled=0")["c"]
    groups = query_all(
        "SELECT group_title g, COUNT(*) c FROM channel WHERE source='m3u' AND enabled=1 "
        "GROUP BY group_title ORDER BY c DESC"
    )
    # 最近一次扫描的风险等级（用于前端告警横幅）
    last_run = query_one(
        "SELECT id, finished_at, risk_level, new_count, offline, "
        "COALESCE(discarded,0) AS discarded FROM scan_run "
        "ORDER BY id DESC LIMIT 1")
    risk_level = (last_run["risk_level"] if last_run else None) or "ok"
    # 「一键清空」丢弃本轮后，风险告警应同步清除（不再展示 warn 横幅）
    if last_run and last_run["discarded"]:
        risk_level = "ok"
    try:
        from ..baseline import freeze_status
        fs = freeze_status()
    except Exception:
        fs = {"pending": pending, "ready_to_freeze": False, "current_version": 0}
    # 频道总数 = 扫描清单（含 xlsx 基准 + 扫描发现）固化后的总条数
    try:
        from ..scanlist import stats as _scanlist_stats
        scan_total = int((_scanlist_stats() or {}).get("total", 0) or 0)
    except Exception:
        scan_total = 0
    return {
        "total": live, "enabled": live, "catchup": catchup,
        "scan_total": scan_total,
        "abnormal": abnormal,
        # 兼容旧字段：candidates/new = 待处理变化总数
        "candidates": pending, "new": change_new,
        "pending": pending, "change_new": change_new, "change_dead": change_dead,
        "change_res": change_res, "change_missing": change_missing,
        "risk_level": risk_level,
        "last_scan": dict(last_run) if last_run else None,
        "freeze": fs,
        "groups": [{"group": r["g"], "count": r["c"]} for r in groups],
        "generated_at": _now(),
    }


# ---------------- 频道 ----------------
@router.get("/api/channels")
def list_channels(
    q: Optional[str] = None,
    exact: int = 0,
    group: Optional[str] = None,
    enabled: Optional[int] = None,
    new_only: int = 0,
    candidate: int = 0,
    change: int = 0,
    change_type: Optional[str] = None,
    pending_only: int = 0,
    m3u_only: int = 0,
    source: Optional[str] = None,
    abnormal: Optional[int] = None,
    res: Optional[str] = None,
    catchup: Optional[int] = None,
    page: int = 1,
    size: int = Query(100, le=5000),
):
    where, params = [], []
    if q:
        # exact=1：精确匹配（完整名称全等，避免 CCTV1 命中 CCTV11）；
        # 否则模糊匹配。字段覆盖 标准名称(tvg_name)/备注名称(display_name)/
        # 备注(remark_name)/规范化名称(norm_name)/tvg-id。
        cols = ("norm_name", "remark_name", "display_name", "tvg_name", "tvg_id")
        if exact:
            where.append("(" + " OR ".join(f"{c}=?" for c in cols) + ")")
            params += [q] * len(cols)
        else:
            where.append("(" + " OR ".join(f"{c} LIKE ?" for c in cols) + ")")
            params += [f"%{q}%"] * len(cols)
    if group:
        where.append("group_title=?")
        params.append(group)
    if enabled is not None:
        where.append("enabled=?")
        params.append(enabled)
    if new_only:
        where.append("is_new=1")
    # 变化清单：待处理的变化（含新增 new / 失效 dead）
    if candidate or change:
        where.append("change_type IS NOT NULL AND handled=0")
    elif m3u_only:
        where.append("source='m3u'")
    if change_type:
        where.append("change_type=?")
        params.append(change_type)
    if pending_only:
        where.append("change_type IS NOT NULL AND handled=0")
    if source:
        where.append("source=?")
        params.append(source)
    if abnormal is not None:
        where.append("abnormal=?")
        params.append(abnormal)
    if catchup is not None:
        # 回放筛选：1=已注入，0=未注入
        if catchup == 1:
            where.append("support_catchup=1")
        else:
            where.append("(support_catchup IS NULL OR support_catchup=0)")
    if res:
        # 分辨率筛选；"unknown" 表示未扫描到分辨率的频道
        if res == "unknown":
            where.append("(resolution IS NULL OR resolution='')")
        else:
            where.append("resolution=?")
            params.append(res)
    wsql = ("WHERE " + " AND ".join(where)) if where else ""
    total = query_one(f"SELECT COUNT(*) c FROM channel {wsql}", params)["c"]
    # 变化清单：新增在前、分辨率变化居中、失效在后，便于处理
    order = "ORDER BY sort_order ASC, id ASC"
    if candidate or change:
        order = ("ORDER BY CASE change_type WHEN 'new' THEN 0 "
                 "WHEN 'res' THEN 1 WHEN 'dead' THEN 2 ELSE 3 END, id ASC")
    rows = query_all(
        f"SELECT * FROM channel {wsql} {order} LIMIT ? OFFSET ?",
        params + [size, (page - 1) * size],
    )
    return {"total": total, "page": page, "size": size,
            "items": [_with_tracks(r) for r in rows]}


def _tracks_json(v) -> str:
    """把音轨数组序列化成 JSON 字符串（非法输入返回空串，绝不抛异常）。"""
    if not v:
        return ""
    if isinstance(v, str):
        return v
    try:
        return json.dumps(v, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        return ""


def _with_tracks(row) -> dict:
    """把 audio_tracks 的 JSON 字符串解析成数组（失败也不抛异常，返回空数组）。

    频道可能有多组音频（如 AC3 5.1 + MP2 2.0），库里存 JSON，
    接口统一解析后输出，前端无需再 JSON.parse。
    """
    d = dict(row)
    raw = d.get("audio_tracks")
    if isinstance(raw, list):
        d["audio_tracks"] = raw
        d["audio_track_count"] = d.get("audio_track_count") or len(raw)
    else:
        try:
            d["audio_tracks"] = json.loads(raw) if raw else []
        except Exception:  # noqa: BLE001
            d["audio_tracks"] = []
        d["audio_track_count"] = len(d["audio_tracks"])
    # prev_meta：技术参数变化的旧值明细（JSON），解析成对象供前端展示六项 delta
    pm = d.get("prev_meta")
    if isinstance(pm, str):
        try:
            d["prev_meta"] = json.loads(pm) if pm else None
        except Exception:  # noqa: BLE001
            d["prev_meta"] = None
    return d


@router.get("/api/channels/{cid}")
def get_channel(cid: int):
    row = query_one("SELECT * FROM channel WHERE id=?", (cid,))
    if not row:
        raise HTTPException(404, "频道不存在")
    return _with_tracks(row)


@router.patch("/api/channels/{cid}")
def update_channel(cid: int, body: ChannelUpdate):
    fields = {k: v for k, v in body.model_dump().items() if v is not None}
    if not fields:
        raise HTTPException(400, "无更新字段")
    fields["updated_at"] = _now()
    sets = ", ".join(f"{k}=?" for k in fields)
    with db() as conn:
        cur = conn.execute(
            f"UPDATE channel SET {sets} WHERE id=?",
            list(fields.values()) + [cid],
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "频道不存在")
    return {"ok": True, "id": cid}


def _move_to_group_end(conn, cid: int, group_title: str) -> int:
    """把频道移动到**指定分组的末尾**，并落库，返回新 sort_order。

    排序铁律（用户明确约定）：
    - 列表顺序完全由 sort_order 决定，除非「手动拖动排序」或本函数的显式移动，
      任何操作都**不得**改变既有频道的相对顺序。
    - 新增频道 / 修改分组的频道 → 一律落到目标分组内最后一条的位置。

    实现：取「目标分组当前最大 sort_order」为目标插入点，
    把该点之后（含插入点）的所有在用频道顺延 +1 腾出空位，再把 cid 塞进去。
    这样既实现了「插到分组末尾」，又完全不改变其他频道的相对先后。
    """
    group = group_title or "未分组"
    gmax = conn.execute(
        "SELECT COALESCE(MAX(sort_order), -1) s FROM channel "
        "WHERE source='m3u' AND group_title=? AND id<>?",
        (group, cid)).fetchone()["s"]
    if gmax < 0:
        # 目标分组当前没有其他频道 → 直接落到全局末尾（列表最后一条）
        gmax = conn.execute(
            "SELECT COALESCE(MAX(sort_order), -1) s FROM channel "
            "WHERE source='m3u' AND id<>?", (cid,)).fetchone()["s"]
        new_sort = gmax + 1
    else:
        # 目标分组有频道：插入到该组末尾（gmax+1），后续频道顺延 +1 腾位
        target = gmax + 1
        conn.execute(
            "UPDATE channel SET sort_order=sort_order+1 "
            "WHERE source='m3u' AND sort_order>=? AND id<>?", (target, cid))
        new_sort = target
    # 把 cid 自己落到目标位置
    conn.execute("UPDATE channel SET sort_order=? WHERE id=?", (new_sort, cid))
    return new_sort


@router.post("/api/channels/{cid}/edit")
def edit_channel(cid: int, body: ChannelEdit):
    """「修改」弹窗：标准名称 / 备注名称 / 分组 / tvg-id / 回放参数。

    字段语义（与首页表头对齐）：
      - tvg_name     标准名称 → m3u 的 tvg-name
      - display_name 备注名称 → #EXTINF 逗号后的显示名
      - tvg_id       m3u 的 tvg-id
      - remark_name  内部备注（保留兼容）
      - group_title  分组；变化时按分组规则重新排序
      - 回放：support_catchup / catchup_mode / catchup_days / catchup_source

    对「原有频道」而言，m3u 输出优先使用 raw_extinf 原样行。因此当标准名称/
    备注名称/tvg-id 被修改时，必须同步改写 raw_extinf，否则改动不会体现在输出里。
    """
    row = query_one("SELECT * FROM channel WHERE id=?", (cid,))
    if not row:
        raise HTTPException(404, "频道不存在")
    payload = body.model_dump(exclude_unset=True)
    fields: dict = {}

    # --- 名称 / tvg-id ---
    if "tvg_name" in payload:
        fields["tvg_name"] = (body.tvg_name or "").strip()
    if "tvg_id" in payload:
        fields["tvg_id"] = (body.tvg_id or "").strip()
    if "display_name" in payload:
        dn = (body.display_name or "").strip()
        fields["display_name"] = dn or (row["norm_name"] or "")
    if "remark_name" in payload:
        fields["remark_name"] = (body.remark_name or "").strip()

    # --- 分组 ---
    group_changed = False
    if "group_title" in payload:
        gt = (body.group_title or "").strip()
        fields["group_title"] = gt
        group_changed = gt != (row["group_title"] or "")

    # --- 回放参数 ---
    if "support_catchup" in payload:
        fields["support_catchup"] = 1 if body.support_catchup else 0
    if "catchup_mode" in payload:
        fields["catchup_mode"] = (body.catchup_mode or "").strip() or None
    if "catchup_days" in payload:
        try:
            cd = int(body.catchup_days) if body.catchup_days not in (None, "") else None
        except (TypeError, ValueError):
            cd = None
        fields["catchup_days"] = cd
    if "catchup_source" in payload:
        fields["catchup_source"] = (body.catchup_source or "").strip() or None

    # 关闭回放时清空其余回放字段，避免残留脏数据
    if fields.get("support_catchup") == 0:
        fields["catchup_mode"] = None
        fields["catchup_days"] = None
        fields["catchup_source"] = None

    if not fields:
        return {"ok": True, "id": cid, "changed": 0, "msg": "无改动"}

    # 名称类改动 → 同步改写 raw_extinf，确保 m3u 输出体现（原有频道以 raw_extinf 为准）
    name_keys = {"tvg_name", "tvg_id", "display_name"}
    if row["raw_extinf"] and (name_keys & set(fields)):
        eff = {k: (fields.get(k, row[k]) or "") for k in ("tvg_id", "tvg_name")}
        eff_disp = fields.get("display_name", row["display_name"]) or row["norm_name"] or ""
        group = fields.get("group_title", row["group_title"]) or ""
        fields["raw_extinf"] = (
            f'#EXTINF:-1 tvg-id="{eff["tvg_id"]}" tvg-name="{eff["tvg_name"]}" '
            f'group-title="{group}",{eff_disp}')

    fields["updated_at"] = _now()
    sets = ", ".join(f"{k}=?" for k in fields)
    with db() as conn:
        conn.execute(f"UPDATE channel SET {sets} WHERE id=?",
                     list(fields.values()) + [cid])
        # 分组变化 → 把该频道移动到「新组末尾」，不改动其他频道顺序
        if group_changed and row["source"] == "m3u":
            new_gt = fields.get("group_title", row["group_title"]) or ""
            _move_to_group_end(conn, cid, new_gt)
    reseq = 1 if group_changed else 0
    try:
        generate_m3u(str(M3U_OUTPUT))
    except Exception:
        pass
    # 不涉及频道增减的修改：不即时备份，仅记「当天有调整」，扫描前批量备份一次
    if row["source"] == "m3u":
        mark_daily_change("修改")
    log_change("edit", f"#{cid} 修改: " + "、".join(
        f"{k}={v}" for k, v in fields.items() if k != "updated_at"))
    return {"ok": True, "id": cid, "changed": len(fields) - 1,
            "resequenced": reseq, "group_changed": group_changed}


@router.post("/api/channels/sort")
def sort_channels(body: ChannelSortUpdate):
    """拖动排序：按提交的 id → sort_order 落库（仅影响在用清单）。

    不即时备份，仅记「当天有调整」，夜间批量备份一次组播清单。
    """
    if not body.items:
        raise HTTPException(400, "无排序数据")
    with db() as conn:
        for it in body.items:
            conn.execute(
                "UPDATE channel SET sort_order=?, updated_at=? "
                "WHERE id=? AND source='m3u'",
                (int(it.sort_order), _now(), int(it.id)))
    try:
        generate_m3u(str(M3U_OUTPUT))
    except Exception:
        pass
    mark_daily_change("拖动排序")
    log_change("sort", f"拖动排序 {len(body.items)} 条")
    return {"ok": True, "count": len(body.items)}


@router.post("/api/channels/group")
def batch_group(body: BatchGroupUpdate):
    """批量改分组：把 ids 统一改为 group_title，并逐个移动到新组末尾。

    排序铁律：改分组只把频道移动到「新组末尾」，不改动其他频道顺序。
    不即时备份，仅记「当天有调整」，夜间批量备份一次组播清单。
    """
    if not body.ids:
        raise HTTPException(400, "未选择频道")
    gt = (body.group_title or "").strip()
    with db() as conn:
        for cid in body.ids:
            conn.execute(
                "UPDATE channel SET group_title=?, updated_at=? "
                "WHERE id=? AND source='m3u'",
                (gt, _now(), int(cid)))
            _move_to_group_end(conn, int(cid), gt)
    try:
        generate_m3u(str(M3U_OUTPUT))
    except Exception:
        pass
    mark_daily_change("修改分组")
    log_change("group", f"批量改分组 {len(body.ids)} 条 → {gt or '未分组'}")
    return {"ok": True, "count": len(body.ids), "resequenced": 1}


@router.get("/api/groups")
def list_groups(ordered: int = 0):
    """已在用清单中出现过的分组名（供下拉/联想）。

    ordered=1 时按「当前展示顺序」（组内最小 sort_order 升序）返回，
    供「分组排序」弹窗按实际顺序展示分组。
    """
    if ordered:
        rows = query_all(
            "SELECT group_title g, MIN(sort_order) mn FROM channel "
            "WHERE source='m3u' AND group_title IS NOT NULL AND group_title<>'' "
            "GROUP BY group_title ORDER BY mn ASC")
        return {"items": [r["g"] for r in rows]}
    rows = query_all(
        "SELECT DISTINCT group_title g FROM channel "
        "WHERE source='m3u' AND group_title IS NOT NULL AND group_title<>'' "
        "ORDER BY group_title")
    return {"items": [r["g"] for r in rows]}


@router.post("/api/groups/order")
def reorder_groups(body: dict):
    """分组排序：按给定分组顺序全量重排分组（组内顺序不变）。

    入参：{"groups": ["分组A", "分组B", ...]}，为移动后的完整分组顺序。
    后端把每个分组聚合成连续块，按给定顺序重排 sort_order，
    组内频道相对顺序保持不变（交错分组会被「整理」为连续块）。
    """
    groups = body.get("groups") if isinstance(body, dict) else None
    if not isinstance(groups, list) or not groups:
        raise HTTPException(400, "缺少分组顺序")
    with db() as conn:
        rows = conn.execute(
            "SELECT id, group_title, sort_order FROM channel "
            "WHERE source='m3u' ORDER BY sort_order ASC, id ASC").fetchall()
        # 按「组内顺序」收集每个分组的频道 id
        by_group: dict[str, list] = {}
        for r in rows:
            g = r["group_title"] or "未分组"
            by_group.setdefault(g, []).append(r["id"])
        # 目标顺序：仅处理提交里出现的分组（未知分组忽略），
        # 再追加「未提交」的分组（保持原相对顺序），避免漏频道。
        ordered_ids: list = []
        used: set = set()
        for g in groups:
            gk = g or "未分组"
            if gk in by_group and gk not in used:
                ordered_ids.extend(by_group[gk])
                used.add(gk)
        for g, ids in by_group.items():
            if g not in used:
                ordered_ids.extend(ids)
        # 重排 sort_order
        for i, cid in enumerate(ordered_ids):
            conn.execute(
                "UPDATE channel SET sort_order=?, updated_at=? WHERE id=?",
                (i, _now(), cid))
        changed = len(ordered_ids)
    try:
        generate_m3u(str(M3U_OUTPUT))
    except Exception:
        pass
    mark_daily_change("分组排序")
    log_change("group-sort", f"分组排序：重排 {len(groups)} 个分组（{changed} 条频道）")
    return {"ok": True, "count": changed}


# 技术参数变化字段 → channel 表列名映射（用于回滚/还原旧值）
_TECH_COL_MAP = {
    "resolution": "resolution",
    "video_codec": "video_codec",
    "frame_rate": "frame_rate",
    "hdr": "hdr",
    "audio_codec": "audio_codec",
    "audio_channels": "audio_channels",
}


def _rollback_tech_change(conn, cid: int) -> None:
    """回滚一条「技术参数变化」（change_type='res'）到旧值。

    旧值来源：prev_resolution（分辨率）+ prev_meta（JSON，其余项 old 值）。
    回滚后清除 prev_resolution / prev_meta / change_type，标记 handled=1。
    """
    row = conn.execute(
        "SELECT prev_resolution, prev_meta FROM channel WHERE id=?", (cid,)
    ).fetchone()
    if not row:
        return
    sets = ["change_type=NULL", "handled=1", "prev_resolution=NULL",
            "prev_meta=NULL", "updated_at=?"]
    vals = [_now()]
    # 分辨率回滚
    if row["prev_resolution"]:
        sets.insert(0, "resolution=?")
        vals.insert(0, row["prev_resolution"])
    # 其余五项回滚（prev_meta JSON）
    meta = row["prev_meta"]
    if meta:
        try:
            obj = json.loads(meta) if isinstance(meta, str) else meta
            for field, col in _TECH_COL_MAP.items():
                if field == "resolution":
                    continue
                if isinstance(obj, dict) and field in obj:
                    old_v = obj[field].get("old") if isinstance(obj[field], dict) else obj[field]
                    if old_v:
                        sets.insert(0, f"{col}=?")
                        vals.insert(0, old_v)
        except Exception:
            pass
    conn.execute(
        f"UPDATE channel SET {', '.join(sets)} WHERE id=?", vals + [cid])


def _apply_adopt_edits(cid: int, body: dict) -> list[str]:
    """把「纳入清单」弹窗里用户填的字段先写回频道，返回实际更新的字段名。

    规则（沿用后台既有约定）：
      - 只填了**名称** → tvg-id / tvg-name 同步为该名称，显示名按
        「名称-分辨率(-帧率，仅2160P)-视频-音频_声道」自动拼装；
      - 显式填了 tvg_id / tvg_name / display_name / group_title 则以用户填写为准。
    先落库再纳入，这样**回放匹配用的是新名称**。
    """
    if not body:
        return []
    r = query_one(
        "SELECT remark_name, resolution, video_codec, audio_codec, "
        "audio_channels, frame_rate FROM channel WHERE id=?", (cid,))
    if not r:
        return []
    sets, vals = [], []
    name = str(body.get("remark_name") or "").strip()
    if name and name != (r["remark_name"] or ""):
        sets.append("remark_name=?")
        vals.append(name)
        if not str(body.get("tvg_id") or "").strip():
            sets.append("tvg_id=?")
            vals.append(name)
        if not str(body.get("tvg_name") or "").strip():
            sets.append("tvg_name=?")
            vals.append(name)
        if not str(body.get("display_name") or "").strip():
            sets.append("display_name=?")
            vals.append(build_display(
                name, r["resolution"], r["video_codec"], r["audio_codec"],
                r["audio_channels"], r["frame_rate"]))
    for k in ("display_name", "tvg_id", "tvg_name", "group_title"):
        v = str(body.get(k) or "").strip()
        if v:
            sets.append(f"{k}=?")
            vals.append(v)
    if not sets:
        return []
    with db() as conn:
        conn.execute(
            f"UPDATE channel SET {', '.join(sets)}, updated_at=? WHERE id=?",
            vals + [_now(), cid])
    return [s.split("=")[0] for s in sets]


@router.post("/api/channels/{cid}/enable")
def enable_channel(cid: int, body: Optional[dict] = None):
    """纳入清单：把「变化-新增」频道加入在用清单；或接受「变化-分辨率」的新分辨率。

    新增：若回放来源里存在对应回放数据，**自动注入 catchup 参数**。
    分辨率变化：保留探测到的新分辨率，清除变化标记。

    body（可选，「纳入清单」弹窗提交）支持字段：
      remark_name / display_name / tvg_id / tvg_name / group_title
    ——先落库再纳入，保证回放匹配用的是新名称。
    """
    row = query_one(
        "SELECT remark_name, norm_name, tvg_id, tvg_name, change_type, source, "
        "enabled, resolution, prev_resolution FROM channel WHERE id=?", (cid,))
    if not row:
        raise HTTPException(404, "频道不存在")

    # 「重新启用」路径：频道已在用清单（source='m3u'）且非「频道变化」流程
    # （change_type 为空）。此时仅需 enabled=1，不得移动顺序、不得触发固化、
    # 不得改写 is_new/change_type/handled。与「纳入清单」（change_type='new'）区分开。
    if row["source"] == "m3u" and not row["change_type"]:
        with db() as conn:
            conn.execute("UPDATE channel SET enabled=1, updated_at=? WHERE id=?",
                         (_now(), cid))
        return {"ok": True, "enabled": True, "msg": "已重新启用"}

    edited = _apply_adopt_edits(cid, body or {})
    if edited:
        # 名称/分组改过了 → 重新读取，后续回放匹配与日志都用新值
        row = query_one(
            "SELECT remark_name, norm_name, tvg_id, tvg_name, change_type, source, "
            "resolution, prev_resolution FROM channel WHERE id=?", (cid,)) or row
    label = row["remark_name"] or row["norm_name"]
    is_change_res = row["change_type"] == "res"

    # 技术参数变化：仅接受新参数并清除变化标记（频道本就在用清单内）
    if is_change_res:
        with db() as conn:
            conn.execute(
                """UPDATE channel SET change_type=NULL, handled=1, abnormal=0,
                prev_resolution=NULL, prev_meta=NULL, updated_at=? WHERE id=?""",
                (_now(), cid))
        log_change("accept-res",
                   f"#{cid} {label} 保留新参数 {row['prev_resolution']}→{row['resolution']}")
        frozen = _maybe_auto_freeze()
        return {"ok": True, "res_accepted": True, "frozen": frozen,
                "msg": f"已保留新参数（{row['prev_resolution']}→{row['resolution']}）"}

    # 纳入/保留分辨率 属于「频道变化」流程：不即时备份，
    # 待「频道变化」页全部处理完成后再统一固化+备份（见 baseline.freeze_baseline）。

    # 回放自动注入：按名称在回放来源里匹配
    cap = None
    try:
        cap = match_catchup(label) or match_catchup(row["tvg_id"] or "")
    except Exception:
        cap = None

    now = _now()
    # 纳入后转为在用清单成员（source='m3u'），使其写入基准并保序输出。
    # 排序规则（用户约定）：新增频道落到**该分组末尾**，不改变既有频道顺序。
    # 分组取值：用户刚编辑的分组 > 频道现有分组 > 「新增频道」。
    cur_row = query_one("SELECT group_title FROM channel WHERE id=?", (cid,)) or {}
    target_group = (str((body or {}).get("group_title") or "").strip()
                    or (cur_row.get("group_title") or "").strip()
                    or "新增频道")
    with db() as conn:
        _move_to_group_end(conn, cid, target_group)
        if cap:
            conn.execute(
                """UPDATE channel SET enabled=1, is_new=0, change_type=NULL,
                handled=1, source='m3u',
                group_title=CASE WHEN group_title IS NULL OR group_title IN ('','待分组')
                    THEN '新增频道' ELSE group_title END,
                support_catchup=1, catchup_mode=?, catchup_days=?,
                catchup_source=?, catchup_slug=?, catchup_entry_id=?,
                updated_at=?
                WHERE id=?""",
                (cap["mode"], cap["days"], cap["source"], cap["slug"],
                 cap.get("entry_id"), now, cid))
        else:
            conn.execute(
                """UPDATE channel SET enabled=1, is_new=0, change_type=NULL,
                handled=1, source='m3u',
                group_title=CASE WHEN group_title IS NULL OR group_title IN ('','待分组')
                    THEN '新增频道' ELSE group_title END,
                updated_at=? WHERE id=?""",
                (now, cid))
    # 同步写入「扫描清单」：纳入在用清单的频道必须进入扫描清单明细
    # （scan_list_channel），否则下一轮固化基准（scan_list_baseline_item）不含它，
    # 下轮扫描会把它在线却不在基准里的地址重复判为「新增」。
    # 注意：需放在 with db() 块外执行，避免持有连接时再开连接（SQLite 写锁假死）。
    try:
        from ..scanlist import upsert_from_channel
        full = dict(query_one("SELECT * FROM channel WHERE id=?", (cid,)) or {})
        if full:
            upsert_from_channel(full)
    except Exception as e:  # noqa: BLE001
        log_change("adopt-scanlist",
                   f"#{cid} {label} 纳入清单但同步扫描清单失败：{e}")

    log_change("adopt", f"#{cid} {label} 纳入清单"
               + (f"（自动注入回放 {cap['slug']}）" if cap else "（无回放数据）"))
    frozen = _maybe_auto_freeze()
    return {"ok": True, "catchup_injected": bool(cap),
            "catchup_slug": cap["slug"] if cap else None,
            "edited": edited, "frozen": frozen,
            "msg": (f"已纳入，并自动注入回放（{cap['slug']}）" if cap
                    else "已纳入（回放来源无对应回放数据）")}


@router.post("/api/channels/{cid}/reconcile")
def reconcile_channel(cid: int):
    """补登记：把「缺失登记」的入库频道补进扫描清单，清除差异标记。

    用于候选清单里 change_type='missing' 的频道（已在在用清单、但扫描清单漏登记）。
    补登记后该频道同时出现在「入库频道」与「扫描清单」里，统计恢复自洽。
    """
    row = query_one("SELECT * FROM channel WHERE id=?", (cid,))
    if not row:
        raise HTTPException(404, "频道不存在")
    url = (row["url"] or "").strip()
    label = row["remark_name"] or row["norm_name"] or url
    from ..scanlist import upsert_from_channel
    try:
        upsert_from_channel(dict(row))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"补登记失败：{e}")
    with db() as conn:
        conn.execute(
            "UPDATE channel SET change_type=NULL, handled=1, updated_at=? WHERE id=?",
            (_now(), cid))
    log_change("reconcile-channel", f"#{cid} {label} 补登记进扫描清单")
    return {"ok": True, "msg": f"已补登记进扫描清单（{label}）"}


@router.post("/api/channels/{cid}/disable")
def disable_channel(cid: int):
    with db() as conn:
        conn.execute("UPDATE channel SET enabled=0, updated_at=? WHERE id=?",
                     (_now(), cid))
    return {"ok": True}


@router.post("/api/channels/{cid}/ignore")
def ignore_change(cid: int, body: Optional[dict] = None):
    """忽略该条频道变化。

    - 新增类（change_type='new'）：
      * 支持 body 携带频道信息（remark_name/display_name/tvg_id/tvg_name/group_title，
        与「纳入清单」同一个编辑框），先落库名称再处理；
      * 频道**转入扫描清单**（scan_list_channel），出现在「扫描清单未入库」列表，
        而不是被直接丢弃；随后从 channel 表删除该条候选记录。
    - 失效类：保留在用清单条目，仅清除变化标记
    - 分辨率变化：回滚为原分辨率，仅清除变化标记
    """
    row = query_one(
        "SELECT remark_name, norm_name, change_type, source, "
        "resolution, prev_resolution FROM channel WHERE id=?",
        (cid,))
    if not row:
        raise HTTPException(404, "频道不存在")
    label = row["remark_name"] or row["norm_name"]

    if row["change_type"] == "new":
        # 先落库用户填的名称/分组（若有），再转入扫描清单
        if body:
            _apply_adopt_edits(cid, body or {})
            row = query_one(
                "SELECT remark_name, norm_name, change_type, source, "
                "resolution, prev_resolution FROM channel WHERE id=?",
                (cid,)) or row
        from ..scanlist import upsert_from_channel
        full = dict(query_one("SELECT * FROM channel WHERE id=?", (cid,)) or {})
        try:
            upsert_from_channel(full)
            log_change("ignore-new",
                       f"#{cid} {label} 忽略并转入扫描清单（未入库）")
        except Exception as e:  # noqa: BLE001
            log_change("ignore-new", f"#{cid} {label} 忽略但转入扫描清单失败：{e}")
        with db() as conn:
            conn.execute("DELETE FROM channel WHERE id=?", (cid,))
    elif row["change_type"] == "res":
        # 忽略技术参数变化 → 回滚为旧值（分辨率 + 视频/帧率/动态范围/音频/声道）
        with db() as conn:
            _rollback_tech_change(conn, cid)
    else:
        with db() as conn:
            conn.execute(
                "UPDATE channel SET change_type=NULL, handled=1, updated_at=? WHERE id=?",
                (_now(), cid))
    log_change("ignore", f"#{cid} {label}（{row['change_type']}）已忽略")
    frozen = _maybe_auto_freeze()
    return {"ok": True, "msg": "已忽略", "frozen": frozen}


@router.post("/api/changes/clear")
def clear_changes():
    """一键清空「频道变化」清单 —— 忽略本次扫描结果。

    语义（用户要求）：
      - 不做任何频道增删改，不纳入新增、不删除失效、不回滚分辨率；
      - 不回滚已改动的在用清单（直接丢弃本次变化标记）；
      - **不进行数据固化**（本轮扫描标记 discarded，等待下一次扫描）。
    主要用于扫描出现大量异常（网络抖动/源异常）时，一次性放弃本轮结果。
    """
    with _FREEZE_LOCK:
        pending = query_one(
            "SELECT COUNT(*) c FROM channel "
            "WHERE change_type IN ('new','dead','res') AND handled=0")["c"]
        with db() as conn:
            # 1) 丢弃「变化」条目，恢复到扫描前的基准状态：
            #    - 新增类（source!='m3u'）：从未纳入在用清单 → 删除
            #    - 技术参数变化：回滚为旧值（本次扫描结果不予采纳）
            #    - 失效类：清除 abnormal 与变化标记，保留在用条目
            #    注意：只清扫描产生的 new/dead/res，「缺失登记」（missing）不在清空范围
            conn.execute(
                "DELETE FROM channel WHERE change_type IN ('new','dead','res') "
                "AND handled=0 AND source!='m3u'")
            # 逐个回滚 source='m3u' 的技术参数变化（分辨率 + 其余五项旧值）
            res_ids = conn.execute(
                "SELECT id FROM channel WHERE change_type='res' "
                "AND handled=0 AND source='m3u'").fetchall()
            for rr in res_ids:
                _rollback_tech_change(conn, rr["id"])
            # 失效类：清除变化标记，保留在用条目
            conn.execute(
                "UPDATE channel SET change_type=NULL, abnormal=0, updated_at=? "
                "WHERE change_type IN ('new','dead','res') AND handled=0 AND source='m3u'",
                (_now(),))
            # 2) 标记本轮扫描为已丢弃 → 不触发/不参与自动固化
            run = conn.execute(
                "SELECT id FROM scan_run ORDER BY id DESC LIMIT 1").fetchone()
            if run:
                conn.execute(
                    "UPDATE scan_run SET discarded=1 WHERE id=?", (run["id"],))
    log_change("clear", f"一键清空频道变化 {pending} 条（忽略本次扫描，不固化）")
    # 被忽略的轮次同样备份两类清单，文件名追加「-忽略」便于事后排查
    bk = {}
    try:
        from ..safety import backup_both
        bk = backup_both(reason=f"一键清空（忽略 {pending} 条变化）",
                         skip_if_same=True, discarded=True)
    except Exception as e:  # noqa: BLE001
        bk = {"error": str(e)}
    return {"ok": True, "msg": f"已清空 {pending} 条变化（不固化，等待下次扫描）",
            "cleared": pending, "backup": bk}


# ---------------- 候选频道：基准扫描未入库 ----------------
@router.get("/api/benchmark-scan")
def benchmark_scan(q: Optional[str] = None, exact: int = 0,
                   resolution: Optional[str] = None,
                   abnormal: int = 0,
                   page: int = 1, size: int = Query(100, le=5000)):
    """原始扫描清单中，**按播放地址匹配后仍未加入在用列表**的频道。

    返回附带扫描清单统计（总量 / 已入库 / 未入库 / 分辨率分布）。
    每次查询都会先按播放地址刷新 xlsx 的「是否纳入m3u列表」标记，保证标记与实际入库一致。
    abnormal=1 → 只返回「异常」频道（扫描探测失败、status='offline'）。
    """
    from ..scanlist import (debug as scan_list_debug, not_included,
                            stats as _sl_stats, sync_included_marks)
    mark_synced = True
    sync_error = ""
    try:
        sync_included_marks()   # 先按播放地址刷新订阅状态（幂等，落库）
    except Exception as e:  # noqa: BLE001
        mark_synced = False
        sync_error = f"{type(e).__name__}: {e}"
    # 主查询异常不得吞掉：返回带 error 字段的 200 结构，前端据此显示真实原因
    try:
        items = not_included()
    except Exception as e:  # noqa: BLE001
        import traceback
        return {"total": 0, "page": page, "size": size, "items": [],
                "stats": {}, "source": {"error": f"{type(e).__name__}: {e}"},
                "mark_synced": mark_synced, "sync_error": sync_error,
                "error": f"not_included 失败：{type(e).__name__}: {e}",
                "traceback": traceback.format_exc()[-2000:]}
    if q:
        if exact:
            items = [it for it in items if q in (
                it.get("norm_name", ""), it.get("display_name", ""),
                it.get("remark_name", ""), it.get("tvg_name", ""), it.get("url", ""))]
        else:
            ql = q.lower()
            items = [it for it in items if ql in " ".join(str(it.get(k) or "")
                     for k in ("norm_name", "display_name", "remark_name",
                               "tvg_name", "url")).lower()]
    if resolution:
        items = [it for it in items if (it.get("resolution") or "") == resolution]
    if abnormal:
        items = [it for it in items if (it.get("status") or "") == "offline"]
    total = len(items)
    start = (page - 1) * size
    try:
        stats = _sl_stats()
    except Exception as e:  # noqa: BLE001
        stats = {"error": f"{type(e).__name__}: {e}"}
    try:
        src = scan_list_debug()
    except Exception as e:  # noqa: BLE001
        src = {"error": f"{type(e).__name__}: {e}"}
    return {"total": total, "page": page, "size": size,
            "items": items[start:start + size], "stats": stats,
            "source": src,
            "mark_synced": mark_synced, "sync_error": sync_error}


@router.post("/api/benchmark-scan/adopt")
def benchmark_scan_adopt(body: dict):
    """把选中的「基准扫描未入库」频道批量加入在用清单。

    入参：{"urls": [...], "group_title": "可选分组"}。
    行为：为每个 URL 在 channel 表创建/启用为 source='m3u' 的在用条目，
          按回放来源自动注入回放（如可匹配），追加到分组末尾。
    备份：属于「在用清单调整」，不即时备份；标记当天有调整，
          在**下次扫描前**统一备份组播清单 + 扫描数据。
    """
    from ..scanlist import not_included
    from ..ingest.merge import match_catchup
    urls = [str(u).strip() for u in (body.get("urls") or []) if str(u).strip()]
    if not urls:
        raise HTTPException(400, "未选择频道")
    group = (body.get("group_title") or "").strip()
    pool = {it.get("url"): it for it in not_included()}
    adopted, skipped = [], []
    now = _now()
    with db() as conn:
        for url in urls:
            it = pool.get(url)
            if not it:
                skipped.append(url)
                continue
            # 已存在同 url 记录 → 直接启用并转 m3u；否则新建
            exist = conn.execute(
                "SELECT id FROM channel WHERE url=?", (url,)).fetchone()
            label = it.get("remark_name") or it.get("norm_name") or url
            cap = None
            try:
                cap = match_catchup(label) or match_catchup(it.get("tvg_id") or "")
            except Exception:
                cap = None
            gtitle = group or it.get("group_title") or "新增频道"
            disp = it.get("display_name") or it.get("norm_name") or label
            if exist:
                sets = ["enabled=1", "is_new=0", "change_type=NULL", "handled=1",
                        "source='m3u'", "group_title=?", "updated_at=?"]
                vals = [gtitle, now]
                _tj = _tracks_json(it.get("audio_tracks"))
                if _tj:
                    sets.append("audio_tracks=?")
                    vals.append(_tj)
                if cap:
                    sets += ["support_catchup=1", "catchup_mode=?", "catchup_days=?",
                             "catchup_source=?", "catchup_slug=?", "catchup_entry_id=?"]
                    vals += [cap["mode"], cap["days"], cap["source"], cap["slug"],
                             cap.get("entry_id")]
                vals.append(exist["id"])
                conn.execute(f"UPDATE channel SET {', '.join(sets)} WHERE id=?", vals)
                cid = exist["id"]
            else:
                # 先落库（临时 sort_order=全局末尾），再移动到分组末尾
                tmp_sort = conn.execute(
                    "SELECT COALESCE(MAX(sort_order), -1)+1 s FROM channel "
                    "WHERE source='m3u'").fetchone()["s"]
                cur = conn.execute(
                    """INSERT INTO channel
                       (norm_name, display_name, remark_name, tvg_id, tvg_name,
                        group_title, resolution, video_codec, audio_codec,
                        audio_channels, audio_tracks, frame_rate, enabled, is_new,
                        source, url, sort_order, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,0,'m3u',?,?,?,?)""",
                    (it.get("norm_name") or label, disp, it.get("remark_name"),
                     it.get("tvg_id"), it.get("tvg_name") or it.get("norm_name"),
                     gtitle, it.get("resolution"), it.get("video_codec"),
                     it.get("audio_codec"), it.get("audio_channels"),
                     _tracks_json(it.get("audio_tracks")),
                     it.get("frame_rate"), url, tmp_sort, now, now))
                cid = cur.lastrowid
                if cap:
                    conn.execute(
                        """UPDATE channel SET support_catchup=1, catchup_mode=?,
                           catchup_days=?, catchup_source=?, catchup_slug=?,
                           catchup_entry_id=? WHERE id=?""",
                        (cap["mode"], cap["days"], cap["source"], cap["slug"],
                         cap.get("entry_id"), cid))
            # 移动到「该分组末尾」，不改动其他频道顺序（排序铁律）
            _move_to_group_end(conn, cid, gtitle)
            adopted.append({"id": cid, "url": url, "label": label,
                            "catchup": bool(cap)})
    try:
        generate_m3u(str(M3U_OUTPUT))
    except Exception:
        pass
    # 刷新扫描清单订阅状态：加入在用列表后，地址匹配将自动标记为「已入库」
    marked = 0
    try:
        from ..scanlist import sync_included_marks
        sync_included_marks()
        marked = len(adopted)
    except Exception as e:  # noqa: BLE001
        log_change("adopt", f"警告：刷新扫描清单订阅状态失败：{e}")
    mark_daily_change("补充候选频道")
    log_change("adopt", f"从原始扫描清单补入 {len(adopted)} 条"
               + f"（分组 {group or '默认'}，已标记入库 {marked} 条）")
    frozen = _maybe_auto_freeze()
    return {"ok": True, "adopted": len(adopted), "skipped": skipped,
            "marked": marked, "items": adopted, "frozen": frozen,
            "msg": f"已纳入清单 {len(adopted)} 条"
                   + (f"，扫描清单标记入库 {marked} 条" if marked else "")}


@router.post("/api/scan-list/promote")
def scan_list_promote(body: dict):
    """把选中的「扫描清单未入库」频道**提升为候选清单**（不再直接进在用清单）。

    入参：{"urls": [...]}。
    行为：为每个 URL 在 channel 表创建/置为 source='scan'、change_type='new'、
          handled=0 的候选条目（携带名称/分辨率/音视频等技术参数），
          之后在「候选清单」页主动「纳入清单」才会进入在用清单。
    已在用清单（source='m3u'）的地址自动跳过。
    """
    from ..scanlist import list_channels
    urls = [str(u).strip() for u in (body.get("urls") or []) if str(u).strip()]
    if not urls:
        raise HTTPException(400, "未选择频道")
    pool = {it.get("url"): it for it in list_channels()}
    promoted, skipped = [], []
    now = _now()
    with db() as conn:
        for url in urls:
            it = pool.get(url)
            if not it:
                skipped.append(url)
                continue
            exist = conn.execute(
                "SELECT id, source FROM channel WHERE url=?", (url,)).fetchone()
            name = it.get("remark_name") or it.get("norm_name") or url.rsplit("/", 1)[-1]
            if exist and exist["source"] == "m3u":
                skipped.append(url)   # 已在用清单，跳过
                continue
            gtitle = it.get("group_title") or "待分组"
            tj = _tracks_json(it.get("audio_tracks"))
            if exist:
                conn.execute(
                    """UPDATE channel SET source='scan', change_type='new', handled=0,
                       is_new=1, enabled=0, abnormal=0, group_title=?,
                       resolution=COALESCE(NULLIF(?,''),resolution),
                       video_codec=COALESCE(NULLIF(?,''),video_codec),
                       audio_codec=COALESCE(NULLIF(?,''),audio_codec),
                       audio_channels=COALESCE(NULLIF(?,''),audio_channels),
                       audio_tracks=COALESCE(NULLIF(?,''),audio_tracks),
                       frame_rate=COALESCE(NULLIF(?,''),frame_rate),
                       updated_at=? WHERE id=?""",
                    (gtitle, it.get("resolution"), it.get("video_codec"),
                     it.get("audio_codec"), it.get("audio_channels"), tj,
                     it.get("frame_rate"), now, exist["id"]))
                cid = exist["id"]
            else:
                cur = conn.execute(
                    """INSERT INTO channel
                       (norm_name, display_name, remark_name, tvg_id, tvg_name,
                        group_title, resolution, video_codec, audio_codec,
                        audio_channels, audio_tracks, frame_rate, enabled, is_new,
                        abnormal, change_type, handled, source, url, first_seen,
                        last_online, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,1,0,'new',0,'scan',?,?,?,?,?)""",
                    (name, name, it.get("remark_name") or name, "", name, gtitle,
                     it.get("resolution"), it.get("video_codec") or "",
                     it.get("audio_codec") or "", it.get("audio_channels") or "",
                     tj, it.get("frame_rate") or "", url, now, now, now, now))
                cid = cur.lastrowid
            promoted.append({"id": cid, "url": url, "label": name})
    log_change("promote", f"从扫描清单提升 {len(promoted)} 条到候选清单"
               + (f"（跳过 {len(skipped)} 条）" if skipped else ""))
    return {"ok": True, "promoted": len(promoted), "skipped": skipped,
            "items": promoted, "msg": f"已加入候选清单 {len(promoted)} 条"}


@router.post("/api/scan-list/delete")
def scan_list_delete(body: dict):
    """删除「扫描清单未入库」里的**失效**频道（仅 status='offline' 可删）。

    入参：{"urls": [...], "backup": 0}。backup=1 时删除前先备份一份扫描清单。
    有效（online/unknown）频道不支持删除——它们默认仍有效，只能退库或忽略。
    """
    from ..scanlist import delete_scan_channels
    urls = [str(u).strip() for u in (body.get("urls") or []) if str(u).strip()]
    if not urls:
        raise HTTPException(400, "未选择频道")
    # 校验：只允许删除失效（offline）频道
    qs = ",".join("?" for _ in urls)
    rows = query_all(
        f"SELECT url, status FROM scan_list_channel WHERE url IN ({qs})", tuple(urls))
    status_map = {r["url"]: (r["status"] or "") for r in rows}
    for u in urls:
        st = status_map.get(u)
        if st != "offline":
            raise HTTPException(400, f"仅失效（不在线）频道可删除；「{u}」状态为 {st or '未知'}")
    if body.get("backup"):
        from ..safety import KIND_SCAN
        try:
            backup_list(KIND_SCAN, reason="删除扫描清单失效频道前备份",
                        skip_if_same=True)
        except Exception as e:  # noqa: BLE001
            log_change("delete", f"删除扫描清单频道前备份失败：{e}")
    n = delete_scan_channels(urls)
    log_change("delete-scan-channel", f"删除扫描清单失效频道 {n} 条")
    return {"ok": True, "deleted": n, "msg": f"已删除 {n} 条"}


@router.post("/api/scan-list/item/edit")
def scan_list_item_edit(body: dict):
    """编辑「扫描清单未入库」里的一条频道（备注名称 / 预设分组）。

    入参：{"url": "...", "remark_name": "...", "group_title": "..."}。
    未出现的字段保持不变；技术参数（分辨率/音视频）与订阅状态不受影响。
    预设的分组会在「加入候选清单 → 纳入清单」时自动带入在用清单。
    """
    from ..scanlist import update_item
    url = str(body.get("url") or "").strip()
    if not url:
        raise HTTPException(400, "缺少播放地址")
    rn = body.get("remark_name") if "remark_name" in body else None
    gt = body.get("group_title") if "group_title" in body else None
    if rn is None and gt is None:
        raise HTTPException(400, "没有需要更新的字段")
    try:
        d = update_item(url, remark_name=rn, group_title=gt)
    except ValueError as e:
        raise HTTPException(400, str(e))
    log_change("scan-item-edit", f"编辑扫描清单频道：{d.get('remark_name') or url}")
    return {"ok": True, "item": d, "msg": "已保存"}


@router.delete("/api/channels/{cid}")
def delete_channel(cid: int, backup: int = 0):
    """删除频道（按场景区分语义）。

    - 失效频道（change_type='dead'）：**彻底删除** —— 同时从 channel 与扫描清单移除。
    - 其他（入库清单 / 分辨率变化 / 缺失登记）：**退库** —— 仅从在用清单移除，
      频道保留在扫描清单（未入库、仍有效），仍留在「全量频道」里，默认有效。
    """
    row = query_one("SELECT * FROM channel WHERE id=?", (cid,))
    if not row:
        raise HTTPException(404, "频道不存在")
    url = (row["url"] or "").strip()
    label = row["remark_name"] or row["norm_name"] or url
    is_dead = row["change_type"] == "dead"
    backup_info = None
    if backup and row["source"] == "m3u":
        backup_info = backup_list(
            KIND_LIVE,
            reason=f"删除在用频道前（#{cid} {label}）",
            skip_if_same=True)
    with db() as conn:
        cur = conn.execute("DELETE FROM channel WHERE id=?", (cid,))
        if cur.rowcount == 0:
            raise HTTPException(404, "频道不存在")
    if url:
        if is_dead:
            # 彻底删除：同步从扫描清单移除
            try:
                from ..scanlist import delete_scan_channels
                delete_scan_channels([url])
            except Exception as e:  # noqa: BLE001
                log_change("delete-scanlist",
                           f"删除 #{cid} {label} 时同步清理扫描清单失败：{e}")
        else:
            # 退库：保留在扫描清单（in_m3u=0，未入库、仍有效）
            try:
                from ..scanlist import upsert_from_channel
                data = dict(row)
                data["source"] = "scan"   # 让 upsert 判定为未入库（in_m3u=0）
                upsert_from_channel(data)
            except Exception as e:  # noqa: BLE001
                log_change("unlist", f"退库 #{cid} {label} 时写扫描清单失败：{e}")
    if row["source"] == "m3u":
        log_change("delete", f"#{cid} {label} "
                   + ("已彻底删除（失效）" if is_dead else "已退库（迁移到未入库频道）")
                   + ("（已备份）" if backup else "（未备份）"))
    frozen = _maybe_auto_freeze()
    return {"ok": True, "frozen": frozen, "backup": backup_info,
            "unlisted": not is_dead}


# ---------------- 基准固化 / 版本 ----------------
@router.get("/api/baseline/status")
def baseline_status():
    from ..baseline import freeze_status
    return freeze_status()


@router.post("/api/baseline/freeze")
def baseline_freeze():
    """固化当前扫描+在用清单为下一轮基准（要求变化清单已全部处理完）。

    固化后自动备份两类清单（扫描清单 + 组播清单），内容无变化时跳过。
    """
    from ..baseline import freeze_status, freeze_baseline
    st = freeze_status()
    if st["pending"] > 0:
        return {"ok": False,
                "msg": f"还有 {st['pending']} 条频道变化未处理，无法固化",
                "pending": st["pending"]}
    res = freeze_baseline(reason="频道变化处理完成，人工/自动固化")
    log_change("freeze", f"基准固化为 v{res['version']}"
                         f"（在用 {res['live_count']}、扫描 {res['scan_count']}）")
    # 固化后以新的在用清单为基准重建，并生成 m3u
    try:
        import_all(reset=True, backup=False)
    except Exception as e:  # noqa: BLE001
        res["msg"] = f"固化成功但重建失败：{e}"
    generate_m3u(str(M3U_OUTPUT))
    return res


@router.get("/api/baseline/versions")
def baseline_versions(limit: int = 50):
    from ..baseline import list_versions
    return {"items": list_versions(limit)}


@router.post("/api/baseline/versions/{version}/restore")
def baseline_restore(version: int):
    from ..baseline import restore_version
    res = restore_version(version)
    if res.get("ok"):
        # 回退后重新导入 + 生成 m3u
        try:
            import_all(reset=True, backup=True)
            generate_m3u(str(M3U_OUTPUT))
        except Exception as e:  # noqa: BLE001
            res["msg"] += f"（重新导入失败：{e}）"
    return res


@router.delete("/api/baseline/versions/{version}")
def baseline_delete(version: int):
    """删除一个基准版本（活动版本不可删）。"""
    from ..baseline import delete_version
    res = delete_version(version)
    if not res.get("ok"):
        raise HTTPException(400, res.get("msg") or "删除失败")
    return res


# ---------------- 扫描 ----------------
def _scan_progress(done: int, total: int, online: int, phase: str = "探测"):
    """run_scan 的进度回调 → 写入 SCAN_STATE，供前端轮询展示。"""
    SCAN_STATE["progress"] = {
        "done": done, "total": total, "online": online,
        "phase": phase, "updated_at": _now(),
    }


def _scan_task():
    SCAN_STATE["running"] = True
    SCAN_STATE["cancel"] = False
    SCAN_STATE["progress"] = {"done": 0, "total": 0, "online": 0,
                              "phase": "准备", "started_at": _now(),
                              "updated_at": _now()}
    # 扫描前备份：当天有在用清单调整（重命名/拖动/分组等）时，先备份一份组播清单。
    # 这样既能在扫描可能带来变化之前留存「调整后、扫描前」的状态，也避免白天
    # 每次操作都产生备份垃圾。无调整时自动跳过。
    try:
        bk = nightly_backup(reason="扫描前备份")
        if bk.get("skipped"):
            log_change("backup", f"扫描前备份跳过：{bk.get('reason') or '当天无在用清单调整'}")
    except Exception as e:  # noqa: BLE001
        log_change("backup", f"扫描前备份失败：{e}")
    try:
        report = run_scan(progress_cb=_scan_progress,
                          cancel_cb=lambda: SCAN_STATE.get("cancel"))
        SCAN_STATE["last"] = report
        try:
            push(report)
        except Exception:
            pass
    finally:
        SCAN_STATE["running"] = False


@router.get("/api/scan/precheck")
def scan_precheck():
    """扫描前环境检查：确认 ffprobe 可用（NAS 部署常见问题提前拦截）。"""
    from ..scan.prober import selftest
    st = selftest()
    return st


@router.post("/api/scan/run")
def trigger_scan(background: BackgroundTasks, force: int = 0):
    """启动扫描。

    force=1 时跳过环境预检（用户在弹窗里选择「重试」/「仍要扫描」时用）。
    """
    if SCAN_STATE["running"]:
        return {"ok": False, "running": True, "msg": "扫描进行中"}
    if not force:
        from ..scan.prober import selftest
        st = selftest()
        if not st.get("ok"):
            return {"ok": False, "running": False, "probe_error": True,
                    "msg": f"探测工具不可用：{st.get('error')}", "detail": st}
    background.add_task(_scan_task)
    return {"ok": True, "running": True, "msg": "扫描已启动"}


@router.post("/api/scan/stop")
def stop_scan():
    """中途停止正在进行的全量扫描（已探测部分不写库，避免半轮脏数据）。"""
    if not SCAN_STATE["running"]:
        return {"ok": False, "running": False, "msg": "当前没有扫描在进行"}
    SCAN_STATE["cancel"] = True
    return {"ok": True, "msg": "正在停止扫描（探测完当前批次后中断）…"}


@router.get("/api/scan/status")
def scan_status():
    return {"running": SCAN_STATE["running"], "last": SCAN_STATE["last"],
            "progress": SCAN_STATE.get("progress")}


@router.get("/api/scan/runs")
def scan_runs(limit: int = 50):
    rows = query_all(
        "SELECT * FROM scan_run ORDER BY id DESC LIMIT ?", (limit,))
    return {"items": [dict(r) for r in rows]}


@router.get("/api/scan/runs/{rid}")
def scan_run_detail(rid: int):
    run = query_one("SELECT * FROM scan_run WHERE id=?", (rid,))
    if not run:
        raise HTTPException(404, "扫描批次不存在")
    items = query_all("SELECT * FROM scan_item WHERE run_id=?", (rid,))
    return {"run": dict(run), "items": [dict(r) for r in items]}


@router.delete("/api/scan/runs/{rid}")
def delete_scan_run(rid: int):
    """删除一条扫描历史（连同差异明细 scan_item 一起）。

    仅移除历史记录，**不影响**已产生的频道变化（channel.change_type）与在用清单。
    """
    run = query_one("SELECT id FROM scan_run WHERE id=?", (rid,))
    if not run:
        raise HTTPException(404, "扫描批次不存在")
    with db() as conn:
        conn.execute("DELETE FROM scan_item WHERE run_id=?", (rid,))
        conn.execute("DELETE FROM scan_run WHERE id=?", (rid,))
    log_change("delete-scan", f"删除扫描历史 run#{rid}")
    return {"ok": True, "msg": f"已删除扫描记录 #{rid}"}


@router.get("/api/scan/runs/{rid}/diff")
def scan_diff(rid: int):
    items = query_all(
        "SELECT * FROM scan_item WHERE run_id=? AND result IN ('new','offline','res')",
        (rid,))
    return {
        "new": [dict(r) for r in items if r["result"] == "new"],
        "offline": [dict(r) for r in items if r["result"] == "offline"],
        "res": [dict(r) for r in items if r["result"] == "res"],
    }


@router.post("/api/scan/runs/{rid}/compare")
def scan_compare(rid: int):
    """手动比对：把某条扫描历史的差异重新应用到候选清单（channel 变化）。

    读该 run 的 scan_item（new/offline/res），重新生成 change_type 待处理变化，
    效果等同把这次扫描重新比对一遍；会先清空当前未处理的变化避免叠加。
    不触发风险告警（用户主动操作）。
    """
    items = query_all(
        "SELECT * FROM scan_item WHERE run_id=? AND result IN ('new','offline','res')",
        (rid,))
    if not items:
        raise HTTPException(404, "该扫描历史无差异明细（或记录已删除）")
    from ..scan.scanner import build_display, build_suggest_name
    now = _now()
    new_cnt = offline_cnt = res_cnt = 0
    with db() as conn:
        # 先清掉当前未处理的变化（同 run_scan 的比对写库前清理；不动 missing 审计差异）
        conn.execute(
            "DELETE FROM channel WHERE change_type IN ('new','dead','res') "
            "AND handled=0 AND source!='m3u'")
        conn.execute(
            "UPDATE channel SET change_type=NULL, abnormal=0 "
            "WHERE change_type IN ('new','dead','res') AND handled=0 AND source='m3u'")
        for it in items:
            url = it["url"]
            if not url:
                continue
            rt = it["result"]
            if rt == "new":
                name = url.rsplit("/", 1)[-1]
                sug = build_suggest_name(it["probed_resolution"],
                                         it["probed_video"], it["probed_audio"],
                                         "", None)
                disp = build_display(name, it["probed_resolution"],
                                     it["probed_video"], it["probed_audio"],
                                     "", None)
                exist = conn.execute(
                    "SELECT id FROM channel WHERE url=?", (url,)).fetchone()
                if exist:
                    conn.execute(
                        """UPDATE channel SET source='scan', change_type='new',
                           handled=0, is_new=1, enabled=0, abnormal=0,
                           resolution=COALESCE(?,''), video_codec=COALESCE(?,''),
                           audio_codec=COALESCE(?,''), updated_at=? WHERE id=?""",
                        (it["probed_resolution"], it["probed_video"],
                         it["probed_audio"], now, exist["id"]))
                else:
                    conn.execute(
                        """INSERT INTO channel
                        (norm_name, display_name, remark_name, tvg_id, tvg_name,
                         group_title, resolution, video_codec, audio_codec,
                         enabled, is_new, abnormal, change_type, handled, source,
                         url, first_seen, last_online, created_at, updated_at)
                        VALUES (?,?,?,?,?,?,?,?,?,0,1,0,'new',0,'scan',?,?,?,?,?)""",
                        (name, disp, sug, None, sug, "待分组",
                         it["probed_resolution"], it["probed_video"],
                         it["probed_audio"], url, now, now, now, now))
                new_cnt += 1
            elif rt == "offline":
                cid = it["channel_id"]
                if not cid:
                    row = conn.execute(
                        "SELECT id FROM channel WHERE url=?", (url,)).fetchone()
                    cid = row["id"] if row else None
                if cid:
                    conn.execute(
                        "UPDATE channel SET change_type='dead', handled=0, "
                        "updated_at=? WHERE id=?", (now, cid))
                else:
                    name = it["name"] or url.rsplit("/", 1)[-1]
                    conn.execute(
                        """INSERT INTO channel
                        (norm_name, display_name, remark_name, group_title, enabled,
                         is_new, abnormal, change_type, handled, source, url,
                         first_seen, created_at, updated_at)
                        VALUES (?,?,?,?,0,0,0,'dead',0,'scan',?,?,?,?)""",
                        (name, name, name, "待分组", url, now, now, now))
                offline_cnt += 1
            elif rt == "res":
                cid = it["channel_id"]
                if not cid:
                    row = conn.execute(
                        "SELECT id FROM channel WHERE url=?", (url,)).fetchone()
                    cid = row["id"] if row else None
                if cid:
                    # prev_resolution 记录「变化前的旧分辨率」（当前库里的值），
                    # resolution 写入探测到的新分辨率
                    old = conn.execute(
                        "SELECT resolution FROM channel WHERE id=?",
                        (cid,)).fetchone()
                    old_res = (old["resolution"] if old else "") or ""
                    conn.execute(
                        """UPDATE channel SET change_type='res', handled=0,
                           prev_resolution=?, resolution=COALESCE(NULLIF(?,''),resolution),
                           updated_at=? WHERE id=?""",
                        (old_res or None, it["probed_resolution"], now, cid))
                    res_cnt += 1
    log_change("manual-compare",
               f"手动比对 run#{rid}：新增{new_cnt} 失效{offline_cnt} 分辨率{res_cnt}")
    return {"ok": True, "new": new_cnt, "offline": offline_cnt, "res": res_cnt,
            "msg": f"比对完成：新增{new_cnt} · 失效{offline_cnt} · 分辨率{res_cnt}"}


# ---------------- 健康扫描（单频道 / 多选 / 本页全选） ----------------
@router.post("/api/probe/start")
def probe_start(body: dict):
    """对**指定频道**做健康扫描（体检）。

    入参：{"ids": [频道主键...]}（在用清单）
          和/或 {"urls": ["http://..."]}（扫描清单候选频道）
    行为：并发 ffprobe 探测 → 回填 分辨率/视频/音频/声道/帧率 → 标记异常。
    **不产生频道变化、不触发风险告警、不固化基准、不改动名称与 tvg-id**。
    返回 task_id，前端轮询 /api/probe/status 取进度与结果。
    """
    from ..scan.health import start as health_start
    ids = [int(i) for i in (body.get("ids") or []) if str(i).strip().isdigit()]
    urls = [str(u).strip() for u in (body.get("urls") or []) if str(u).strip()]
    if not ids and not urls:
        raise HTTPException(400, "请先选择要体检的频道")
    res = health_start(ids=ids, urls=urls)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "健康检查启动失败")
    if not res.get("probe_health", {}).get("ok"):
        # ffprobe 不可用：仍返回任务，但把原因带给前端提示
        res["warning"] = res["probe_health"].get("error") or "ffprobe 不可用"
    return res


@router.get("/api/probe/status")
def probe_status(task_id: str = ""):
    """查询健康扫描任务进度 / 结果。"""
    from ..scan.health import status as health_status
    if not task_id:
        raise HTTPException(400, "缺少 task_id")
    return health_status(task_id)


@router.post("/api/probe/stop")
def probe_stop(body: dict):
    """中途停止健康扫描任务（未探测的频道不再处理，已完成的保留）。"""
    from ..scan.health import cancel as health_cancel
    tid = str(body.get("task_id") or "").strip()
    if not tid:
        raise HTTPException(400, "缺少 task_id")
    if not health_cancel(tid):
        raise HTTPException(404, "任务不存在或已结束")
    return {"ok": True, "msg": "正在停止健康扫描…"}


# ---------------- 导入 / m3u ----------------
@router.post("/api/ingest/reload")
def ingest_reload():
    res = import_all(reset=True, backup=True)  # 重新导入前备份（内容无变化时自动跳过）
    text = generate_m3u(str(M3U_OUTPUT))
    return {"ok": True, "stats": res, "m3u_bytes": len(text.encode("utf-8"))}


@router.post("/api/m3u/regenerate")
def regen_m3u(backup: int = 0):
    if backup:
        from ..safety import backup_list, KIND_LIVE
        backup_list(KIND_LIVE, reason="手动重新生成 m3u 前快照", skip_if_same=False)
    text = generate_m3u(str(M3U_OUTPUT))
    return {"ok": True, "path": str(M3U_OUTPUT),
            "count": text.count("#EXTINF")}


# ---------------- 回放（catchup）：来源管理 / 统一频道库 / 注入 ----------------
def _parse_ids(body) -> list[int]:
    return [int(x) for x in (body or {}).get("ids") or [] if str(x).isdigit()]


@router.get("/api/catchup/sources")
def catchup_sources():
    """列出回放来源（本地文件 / 远程订阅），含优先级与同步状态。"""
    from ..catchup import list_sources
    return {"items": list_sources()}


@router.post("/api/catchup/sources")
def catchup_source_add(body: dict):
    """新增回放来源：{"name","kind":"file|remote","path"}。新增后自动同步一次。"""
    from ..catchup import add_source
    name = str(body.get("name") or "").strip()
    kind = str(body.get("kind") or "file").strip()
    path = str(body.get("path") or "").strip()
    if not path:
        raise HTTPException(400, "来源地址/路径不能为空")
    try:
        src = add_source(name, kind, path)
    except ValueError as e:
        raise HTTPException(400, str(e))
    try:
        generate_m3u(str(M3U_OUTPUT))
    except Exception:
        pass
    return {"ok": True, "source": src}


@router.patch("/api/catchup/sources/{sid}")
def catchup_source_update(sid: int, body: dict):
    """编辑回放来源：name / kind / path / enabled / priority（部分字段）。"""
    from ..catchup import update_source
    try:
        src = update_source(sid, **body)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return {"ok": True, "source": src}


@router.delete("/api/catchup/sources/{sid}")
def catchup_source_delete(sid: int):
    from ..catchup import delete_source
    res = delete_source(sid)
    if not res.get("ok"):
        raise HTTPException(404, res.get("msg") or "来源不存在")
    try:
        generate_m3u(str(M3U_OUTPUT))
    except Exception:
        pass
    return res


@router.post("/api/catchup/sources/reorder")
def catchup_source_reorder(body: dict):
    """重排来源优先级：{"ids":[按优先级从高到低的 id 列表]}。"""
    from ..catchup import reorder_sources
    ids = [int(x) for x in (body.get("ids") or []) if str(x).isdigit()]
    if not ids:
        raise HTTPException(400, "缺少 ids")
    return reorder_sources(ids)


@router.post("/api/catchup/sources/{sid}/sync")
def catchup_source_sync(sid: int):
    """手动同步单个来源（重新解析其回放频道并入统一库）。"""
    from ..catchup import sync_source
    res = sync_source(sid)
    if not res.get("ok"):
        raise HTTPException(400, res.get("msg") or "同步失败")
    return res


@router.post("/api/catchup/sources/sync-all")
def catchup_source_sync_all():
    """同步全部已启用来源。"""
    from ..catchup import sync_all
    return sync_all()


@router.post("/api/catchup/sources/upload")
async def catchup_source_upload(file: UploadFile = File(...)):
    """上传本地回放 m3u 文件，保存到 data/回放数据/，返回可用于来源的路径。"""
    from ..catchup import CATCHUP_FILES_DIR
    import os as _os
    name = _os.path.basename(file.filename or "回放.m3u")
    if not name.lower().endswith((".m3u", ".m3u8", ".txt")):
        name += ".m3u"
    CATCHUP_FILES_DIR.mkdir(parents=True, exist_ok=True)
    dest = CATCHUP_FILES_DIR / name
    n = 1
    while dest.exists():
        stem, ext = _os.path.splitext(name)
        dest = CATCHUP_FILES_DIR / f"{stem}_{n}{ext}"
        n += 1
    data = await file.read()
    dest.write_bytes(data)
    return {"ok": True, "path": str(dest), "name": dest.name}


@router.get("/api/catchup/entries")
def catchup_entries():
    """统一回放频道库（按频道去重聚合），供「回放」页展示。"""
    from ..catchup import grouped_entries
    return {"items": grouped_entries()}


@router.get("/api/catchup/injectable")
def catchup_injectable():
    """「有回放参数的在用频道」列表（附带可选来源 + 当前注入），供回放页展示。"""
    from ..catchup import injectable_channels
    return {"items": injectable_channels()}


@router.get("/api/catchup/channel/{cid}/options")
def catchup_channel_options(cid: int):
    """返回某在用频道可选的回放来源列表 + 当前注入明细。"""
    from ..catchup import _entries_map
    from ..m3u.normalize import norm_key
    row = query_one(
        "SELECT id, tvg_id, tvg_name, remark_name, norm_name, "
        "catchup_entry_id, support_catchup, catchup_source "
        "FROM channel WHERE id=?", (cid,))
    if not row:
        raise HTTPException(404, "频道不存在")
    mp = _entries_map(enabled_only=True)
    keys = [norm_key(k) for k in (row["tvg_id"], row["tvg_name"],
                                  row["remark_name"], row["norm_name"]) if k]
    seen: set[int] = set()
    options = []
    for k in keys:
        for it in mp.get(k, []):
            if it["id"] in seen:
                continue
            seen.add(it["id"])
            options.append({
                "entry_id": it["id"], "source_id": it["source_id"],
                "source_name": it["source_name"], "source_kind": it["source_kind"],
                "catchup_mode": it["catchup_mode"], "catchup_days": it["catchup_days"],
                "catchup_source": it["catchup_source"], "slug": it["slug"],
            })
    return {"channel_id": cid, "current_entry_id": row["catchup_entry_id"],
            "support_catchup": bool(row["support_catchup"]),
            "options": options}


@router.post("/api/catchup/inject")
def inject_catchup_api(body: Optional[dict] = None):
    """注入回放参数：一键注入全部在用频道，或按 ids 选择注入。

    每个频道按回放来源优先级取第一个匹配参数注入。
    """
    from ..catchup import inject
    ids = _parse_ids(body)
    res = inject(ids or None)
    generate_m3u(str(M3U_OUTPUT))
    return {"ok": True, "injected": res["injected"], "total": res["total"]}


@router.post("/api/catchup/clear")
def clear_catchup(body: Optional[dict] = None):
    """清除回放参数注入：一键清除全部频道，或按 ids 选择清除。

    清除后自动重新生成 m3u（输出不再带回放参数）。
    """
    from ..catchup import clear
    ids = _parse_ids(body)
    n = clear(ids or None)
    generate_m3u(str(M3U_OUTPUT))
    return {"ok": True, "cleared": n}


@router.post("/api/catchup/channel/{cid}/inject")
def catchup_channel_inject(cid: int, body: Optional[dict] = None):
    """按频道手动选择回放注入参数。

    body：{"entry_id": <catchup_entry.id>} 注入指定来源；
         {"entry_id": 0} 清除该频道回放；
         缺省 / {"auto": true} 按优先级自动注入。
    """
    from ..catchup import set_channel_inject
    body = body or {}
    if body.get("auto"):
        entry_id = None
    else:
        entry_id = int(body.get("entry_id", 0))
    try:
        res = set_channel_inject(cid, entry_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
    generate_m3u(str(M3U_OUTPUT))
    return res


def _m3u_response(download: bool = False, view: bool = False):
    text = generate_m3u(str(M3U_OUTPUT))
    if view:
        # 以纯文本 txt 形式内联展示，便于在浏览器里直接阅读 m3u 内容
        return PlainTextResponse(text, media_type="text/plain; charset=utf-8",
                                 headers={"Content-Disposition":
                                          'inline; filename="multicast.m3u.txt"'})
    disp = "attachment" if download else "inline"
    return PlainTextResponse(text, media_type="audio/x-mpegurl",
                             headers={"Content-Disposition":
                                      f'{disp}; filename="multicast.m3u"'})


@router.get("/multicast.m3u", response_class=PlainTextResponse)
def get_multicast_m3u(dl: int = 0, view: int = 0):
    """订阅地址：http://<host>:<port>/multicast.m3u

    - 默认：以 m3u 媒体类型返回（播放器订阅用）
    - ?dl=1 ：以附件形式下载（Content-Disposition: attachment）
    - ?view=1：以 text/plain 内联展示（浏览器直接阅读内容）
    """
    return _m3u_response(download=bool(dl), view=bool(view))


@router.get("/multicast.m3u.txt", response_class=PlainTextResponse)
def get_multicast_txt():
    """纯文本查看地址：以 .txt 结尾 + text/plain。
    系统会按文本文件处理，即便浏览器把 .m3u 关联到播放器也能正常显示源码。"""
    return _m3u_response(view=True)


@router.get("/m3u", response_class=PlainTextResponse)
def get_m3u(dl: int = 0, view: int = 0):
    """兼容旧地址 /m3u。"""
    return _m3u_response(download=bool(dl), view=bool(view))


# ---------------- 扫描清单（数据层：DB 基准 → 最新明细 → xlsx 兜底）输出 + 分析 ----------------
def _scan_list_text(with_analysis: bool = True) -> str:
    """把扫描清单渲染成可读的 txt 文本（可选带分析头）。数据源走 scanlist DAO。"""
    from ..scanlist import list_channels, stats as _sl_stats, sync_included_marks
    try:
        sync_included_marks()
    except Exception:
        pass
    rows = list_channels()
    stats = _sl_stats()
    lines: list[str] = []
    if with_analysis:
        now = _now()
        lines.append("=" * 64)
        lines.append("IPTV 扫描清单分析")
        lines.append(f"生成时间：{now}")
        lines.append("=" * 64)
        lines.append(f"扫描频道总数：{stats['total']}")
        lines.append(f"已入库（在用列表中）：{stats['included']}")
        lines.append(f"未入库：{stats['excluded']}")
        if stats["total"]:
            pct = stats["included"] * 100.0 / stats["total"]
            lines.append(f"入库率：{pct:.1f}%")
        lines.append("")
        lines.append("分辨率分布（总数 / 已入库 / 未入库）：")
        for d in stats["resolution_dist"]:
            lines.append(f"  {d['resolution']:<8} 共 {d['count']:>3}  "
                         f"已入库 {d['included']:>3}  未入库 {d['excluded']:>3}")
        lines.append("")
        lines.append("-" * 64)
        lines.append("明细（序号 | 分辨率 | 库存 | 备注名称 | 地址）")
        lines.append("-" * 64)
    for r in rows:
        flag = "已入库" if r["in_m3u"] else "未入库"
        lines.append(f"{r.get('seq', 0):>4} | {r.get('resolution') or '-':<8} | "
                     f"{flag} | {r.get('remark_name') or '-':<28} | {r['url']}")
    return "\n".join(lines) + "\n"


def _scan_list_response(download: bool = False, view: bool = False):
    text = _scan_list_text()
    if download:
        return PlainTextResponse(
            text, media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition":
                     'attachment; filename="scan_list.txt"'})
    if view:
        return PlainTextResponse(
            text, media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition":
                     'inline; filename="scan_list.txt"'})
    return PlainTextResponse(text, media_type="text/plain; charset=utf-8")


@router.get("/api/scan-list/stats")
def scan_list_stats_api():
    """扫描清单分析（供前端展示）：总量、入库/未入库、分辨率分布。走 DAO。"""
    from ..scanlist import stats as _sl_stats, sync_included_marks
    try:
        sync_included_marks()
    except Exception:
        pass
    try:
        return _sl_stats()
    except Exception as e:  # noqa: BLE001
        # 任何异常都返回 0 值结构而不是 500，避免前端整块"没有数据"
        return {"total": 0, "included": 0, "excluded": 0,
                "resolution_dist": [], "source": "error",
                "error": f"{type(e).__name__}: {e}"}


@router.post("/api/scan-list/reimport")
def scan_list_reimport():
    """强制重建扫描清单：清空明细并从源清单重新导入（自愈用）。

    场景：早期版本未落库、换了新源清单、或误清空了明细表。
    """
    from ..scanlist import reimport, stats as _sl_stats
    res = reimport(force=True)
    try:
        res["stats"] = _sl_stats()
    except Exception as e:  # noqa: BLE001
        res["stats"] = {"total": 0, "error": str(e)}
    log_change("reimport", f"强制重建扫描清单：{res.get('imported', 0)} 条")
    return res


@router.get("/api/scan-list/debug")
def scan_list_debug_api():
    """扫描清单数据源诊断（DB / 源文件 / 在用列表），便于定位"没有数据"的原因。"""
    from ..scanlist import debug
    try:
        return debug()
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


@router.get("/scan_list.txt", response_class=PlainTextResponse)
def get_scan_list_txt(dl: int = 0, view: int = 0):
    """扫描清单（含分析）文本：/scan_list.txt?dl=1 下载 / ?view=1 内联查看。"""
    return _scan_list_response(download=bool(dl), view=bool(view))


# ---------------- 全量频道订阅 all.m3u ----------------
def _all_m3u_response(download: bool = False, view: bool = False):
    from ..scanlist import build_all_m3u
    text = build_all_m3u()
    if view:
        return PlainTextResponse(
            text, media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": 'inline; filename="all.m3u.txt"'})
    disp = "attachment" if download else "inline"
    return PlainTextResponse(text, media_type="audio/x-mpegurl",
                             headers={"Content-Disposition":
                                      f'{disp}; filename="all.m3u"'})


@router.get("/all.m3u", response_class=PlainTextResponse)
def get_all_m3u(dl: int = 0, view: int = 0):
    """订阅地址：http://<host>:<port>/all.m3u

    数据源：扫描清单数据层（DB 基准快照 → 最新明细 → xlsx 兜底），
    包含扫描到的所有频道（不分是否已在用），group-title 区分「已入库 / 未入库」。
    """
    return _all_m3u_response(download=bool(dl), view=bool(view))


@router.get("/all.m3u.txt", response_class=PlainTextResponse)
def get_all_m3u_txt():
    """all.m3u 纯文本查看。"""
    return _all_m3u_response(view=True)


# ---------------- 配置 ----------------
@router.get("/api/config")
def get_config():
    cfg = load_config()
    safe = dict(cfg)
    # 安全：完整 Token 永不下发前端，只给掩码与是否已配置
    t = safe.pop("tg_bot_token", "") or ""
    safe["tg_bot_token"] = ""
    safe["tg_bot_token_set"] = bool(t)
    safe["tg_bot_token_masked"] = (t[:8] + "***" if len(t) > 8 else "***") if t else "" 
    # 扫描目标：始终返回「当前生效」的 前缀+网段 组合（JSON），
    # 兼容旧配置（unicast_prefix + scan_cidr 自动转成等价组合）。
    from ..config import get_scan_targets
    safe["scan_targets"] = json.dumps(get_scan_targets(cfg), ensure_ascii=False)
    return safe


@router.put("/api/config")
def update_config(body: ConfigUpdate):
    cfg = load_config()
    for k, v in body.model_dump().items():
        if v is None:
            continue
        # Token 留空/掩码表示不修改，避免设置页保存时把已存 Token 冲掉
        if k == "tg_bot_token" and (not str(v).strip() or "***" in str(v)):
            continue
        cfg[k] = v
    # 旧配置清理：回放地址主机 / 扫描前缀 / 扫描网段 / 全局扫描端口 已取消或整合，
    # 一旦 scan_targets 有值就移除旧键，避免 config.json 残留混淆。
    if cfg.get("scan_targets"):
        for legacy in ("catchup_host", "unicast_prefix", "scan_cidr", "scan_ports"):
            cfg.pop(legacy, None)
    save_config(cfg)
    # 定时相关配置变更后立即重载调度器，避免必须重启容器
    try:
        from ..scheduler import start_scheduler
        start_scheduler()
    except Exception:
        pass
    safe = dict(cfg)
    t = safe.pop("tg_bot_token", "") or ""
    safe["tg_bot_token"] = ""
    safe["tg_bot_token_set"] = bool(t)
    safe["tg_bot_token_masked"] = (t[:8] + "***" if len(t) > 8 else "***") if t else ""
    return {"ok": True, "config": safe}


@router.post("/api/tg/test")
def tg_test():
    """Telegram 测试通知：模拟频道新增/失效/异常三类示例（备注「测试」）。"""
    from ..notify.telegram import test_notify
    res = test_notify()
    if res.get("results") and res["results"][0].get("skipped"):
        return {"ok": False, "msg": "未配置 Telegram Bot Token / Chat ID，"
                                    "请先在下方保存配置再测试",
                "results": res["results"]}
    if not res.get("ok"):
        return {"ok": False, "msg": "发送失败，请检查 Token / Chat ID 是否正确",
                "results": res["results"]}
    log_change("tg-test", f"发送 Telegram 测试通知 {res.get('count', 0)} 条")
    return {"ok": True, "msg": f"已发送 {res.get('count', 0)} 条测试通知",
            "results": res["results"]}


# ---------------- 备份 / 风险管控 ----------------
@router.get("/api/backups")
def backups(limit: int = 200):
    """列出备份（扫描清单 / 组播清单两类）。"""
    return {"items": list_backups(limit)}


@router.post("/api/backups/create")
def backup_now(kind: str = "both"):
    """手动备份。

    kind: scan（扫描清单）/ live（组播清单）/ both（默认，两类都备）
    """
    from ..safety import backup_both, backup_list, KIND_SCAN, KIND_LIVE
    if kind == "scan":
        res = {"scan": backup_list(KIND_SCAN, reason="手动备份",
                                   skip_if_same=False)}
    elif kind == "live":
        res = {"live": backup_list(KIND_LIVE, reason="手动备份",
                                   skip_if_same=False)}
    else:
        res = backup_both(reason="手动备份", skip_if_same=False)
    done = [v["name"] for v in res.values() if v and not v.get("skipped")]
    if not done:
        return {"ok": False, "msg": "没有可备份的内容", "detail": res}
    return {"ok": True, "files": done, "detail": res}


@router.post("/api/backups/nightly")
def backup_nightly(force: int = 0):
    """夜间批量备份：当天有「无声操作」（重命名/拖排序/分组）时备份组播清单。

    - force=1 忽略当天标记，强制备份一份组播清单。
    - 扫描清单不备份（无声操作不涉及扫描发现的变化）。
    """
    return nightly_backup(force=bool(force))


@router.get("/api/backups/pending")
def backups_pending():
    """查询今天是否有待夜间备份的在用清单调整。"""
    return pending_daily()


@router.post("/api/backups/migrate")
def backups_migrate():
    """把旧命名 m3u_*.m3u 迁移为 组播清单-YYYYmmddHHMM.m3u。"""
    from ..safety import migrate_legacy_backups
    moved = migrate_legacy_backups()
    return {"ok": True, "moved": moved, "count": len(moved)}


@router.delete("/api/backups/{name}")
def delete_backup(name: str):
    """删除一个备份（`.m3u`/`.csv`/`.txt` 三件一起删）。防目录穿越。"""
    from ..safety import delete_backup as _del
    res = _del(name)
    if not res.get("ok"):
        raise HTTPException(404, res.get("msg") or "备份不存在")
    return res


@router.get("/api/backups/{name}/download")
def download_backup(name: str):
    """下载备份文件（.m3u / .csv / .txt），供本地查看顺序与技术参数。

    防目录穿越：只取文件名；仅允许三类后缀。
    CSV 统一补 UTF-8 BOM → Excel 打开中文不乱码（历史备份也覆盖到）。
    """
    from pathlib import Path as _Path
    from urllib.parse import quote

    from fastapi.responses import Response

    from ..safety import BACKUP_DIR, ensure_csv_bom
    fname = _Path(name).name
    if _Path(fname).suffix.lower() not in (".m3u", ".csv", ".txt"):
        raise HTTPException(400, "仅支持下载 .m3u / .csv / .txt 文件")
    p = BACKUP_DIR / fname
    if not p.exists():
        raise HTTPException(404, f"备份不存在：{fname}")
    data = p.read_bytes()
    if p.suffix.lower() == ".csv":
        data = ensure_csv_bom(data)
    return Response(
        content=data, media_type="application/octet-stream",
        headers={"Content-Disposition":
                 f"attachment; filename*=utf-8''{quote(fname)}"})


@router.post("/api/backups/{name}/restore")
def restore(name: str):
    res = restore_backup(name)
    if res.get("ok"):
        # 恢复后重新生成一次，确保与文件一致
        try:
            generate_m3u(str(M3U_OUTPUT))
        except Exception:
            pass
    return res


@router.get("/api/risk/status")
def risk_status():
    """返回最近一次扫描的风险评估 + 变更日志。"""
    run = query_one(
        "SELECT id, finished_at, scanned, online, offline, new_count, risk_level, "
        "COALESCE(discarded,0) AS discarded FROM scan_run ORDER BY id DESC LIMIT 1")
    last = None
    if run:
        r = dict(run)
        # 本轮被「一键清空」丢弃 → 风险同步清除
        if r["discarded"]:
            r["risk_level"] = "ok"
            r["risk"] = {"level": "ok", "message": "本轮扫描结果已丢弃（一键清空）"}
        else:
            # 尝试从报告文件读取 risk 详情
            try:
                rep_path = query_one("SELECT report_json FROM scan_run WHERE id=?", (r["id"],))
                if rep_path and rep_path["report_json"]:
                    import json as _json
                    import os as _os
                    if _os.path.exists(rep_path["report_json"]):
                        with open(rep_path["report_json"], encoding="utf-8") as f:
                            rep = _json.load(f)
                        r["risk"] = rep.get("risk")
            except Exception:
                pass
        last = r
    return {"last_run": last, "log": read_log(30)}


@router.get("/api/changes")
def changes(limit: int = 100):
    return {"items": read_log(limit)}
