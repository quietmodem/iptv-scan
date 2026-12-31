"""基准固化与版本管理。

用户要求：
  当「频道变化」清单被全部处理完成（人工新增 / 删除 / 忽略完所有条目）后，
  把当前**扫描结果**与**在用组播列表**固化为下一轮扫描的**比对基准**，
  同时备份上一版基准，且至少保留最近 10 个历史版本。

固化内容：
  - 在用组播列表快照  → 基准数据/baseline_v{N}/组播播放列表.m3u
  - 扫描原始数据快照  → 基准数据/baseline_v{N}/扫描原始数据.json
  - 元信息           → 基准数据/baseline_v{N}/meta.json

版本记录写入数据库表 baseline_version；active=1 表示当前生效基准。

保留策略：KEEP_VERSIONS = 10（可在 config 覆盖 keep_baseline_versions）。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
from pathlib import Path

from .config import BASE_DIR, M3U_LIVE_FILE, SOURCE_DIR, load_config
from .db import db, query_all, query_one

# 基准数据根目录（与 data/ 同级，随数据卷迁移）
BASELINE_DIR = BASE_DIR / "基准数据"
KEEP_VERSIONS = 10


def _now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _keep() -> int:
    cfg = load_config()
    try:
        return max(2, int(cfg.get("keep_baseline_versions") or KEEP_VERSIONS))
    except Exception:
        return KEEP_VERSIONS


def current_version() -> int:
    row = query_one("SELECT MAX(version) v FROM baseline_version")
    return (row["v"] or 0) if row else 0


def active_version() -> dict | None:
    row = query_one(
        "SELECT * FROM baseline_version WHERE active=1 ORDER BY version DESC LIMIT 1")
    return dict(row) if row else None


def list_versions(limit: int = 50) -> list[dict]:
    rows = query_all(
        "SELECT * FROM baseline_version ORDER BY version DESC LIMIT ?", (limit,))
    return [dict(r) for r in rows]


# ---------------- 扫描清单数据访问 ----------------
# 自「扫描清单数据层重构」起，扫描清单的唯一数据源是数据库
# （scan_list_channel / scan_list_baseline / scan_list_change），
# 读写统一走 app.scanlist（DAO）。本模块不再保留任何 xlsx 耦合的薄封装；
# 需要扫描清单能力的地方请直接 `from . import scanlist`。

def _dump_channel_snapshot(path: Path) -> int:
    """把当前在用清单（source='m3u'）导出为 m3u 快照文件。

    复用 `safety.render_live_m3u`（同一条渲染逻辑，避免两处实现不一致）：
    回放参数以 DB 状态为准，先剥离 raw_extinf 里残留的 catchup 再按 support_catchup 重建，
    避免把历史遗留的错误回放带入下一轮基准。
    """
    from .safety import render_live_m3u
    text = render_live_m3u()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return text.count("#EXTINF")


def _dump_scan_snapshot(path: Path) -> int:
    """把当前扫描发现（source='scan'，含已处理与未处理）导出为 JSON 快照。"""
    rows = query_all(
        """SELECT url, norm_name, remark_name, display_name, group_title,
                  resolution, video_codec, audio_codec, audio_channels,
                  frame_rate, enabled, is_new, change_type, handled, source
           FROM channel WHERE source='scan'""")
    data = [dict(r) for r in rows]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(data)


def freeze_baseline(reason: str = "频道变化处理完成",
                    discarded: bool = False) -> dict:
    """固化当前扫描结果 + 在用组播列表为下一轮比对基准。

    步骤：写入活动基准快照文件 → 版本 +1 → 标记旧版本非活动 →
          把新的在用组播列表覆盖回 源数据/组播播放列表.m3u（作为下一轮比对基准）。
          固化后按「有变化才备份」规则备份两类清单（扫描清单 + 组播清单）。
    """
    ver = current_version() + 1
    vdir = BASELINE_DIR / f"baseline_v{ver}"
    vdir.mkdir(parents=True, exist_ok=True)

    live_file = vdir / "组播播放列表.m3u"
    scan_file = vdir / "扫描原始数据.json"
    live_count = _dump_channel_snapshot(live_file)
    scan_count = _dump_scan_snapshot(scan_file)

    meta = {
        "version": ver, "created_at": _now(), "reason": reason,
        "live_count": live_count, "scan_count": scan_count,
        "discarded": bool(discarded),
    }
    (vdir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    with db() as conn:
        # 旧版本全部置为非活动
        conn.execute("UPDATE baseline_version SET active=0")
        conn.execute(
            """INSERT INTO baseline_version
               (version, created_at, reason, live_count, scan_count,
                live_file, scan_file, active)
               VALUES (?,?,?,?,?,?,?,1)""",
            (ver, _now(), reason, live_count, scan_count,
             str(live_file), str(scan_file)),
        )
        # 把新的在用清单写回「源数据/组播播放列表.m3u」作为下一轮比对基准
        try:
            shutil.copy2(live_file, os.path.join(SOURCE_DIR, M3U_LIVE_FILE))
        except Exception:
            pass

    # 固化后备份两类清单（内容无变化时自动跳过）
    backup_info = {}
    try:
        from .safety import backup_both
        backup_info = backup_both(
            reason=f"基准固化 v{ver}（{reason}）",
            skip_if_same=True, discarded=discarded)
    except Exception as e:  # noqa: BLE001
        backup_info = {"error": str(e)}

    _prune_versions()

    # 同步固化「扫描清单基准快照」：后续两个模块一律以该基准读取/比对/分析。
    scanlist_base = {}
    try:
        from .scanlist import freeze_baseline as sl_freeze
        scanlist_base = sl_freeze(
            reason=f"随在用基准 v{ver} 固化（{reason}）",
            source="scan")
    except Exception as e:  # noqa: BLE001
        scanlist_base = {"error": str(e)}

    return {"ok": True, "version": ver, "live_count": live_count,
            "scan_count": scan_count, "dir": str(vdir),
            "backup": backup_info, "scanlist_baseline": scanlist_base}


def _prune_versions() -> None:
    """只保留最近 KEEP_VERSIONS 个版本（含文件目录）。"""
    keep = _keep()
    rows = query_all(
        "SELECT id, version FROM baseline_version ORDER BY version DESC")
    for r in rows[keep:]:
        vdir = BASELINE_DIR / f"baseline_v{r['version']}"
        if vdir.exists():
            shutil.rmtree(vdir, ignore_errors=True)
        with db() as conn:
            conn.execute("DELETE FROM baseline_version WHERE id=?", (r["id"],))


def restore_version(version: int) -> dict:
    """把指定版本的基准回退：覆盖 源数据/组播播放列表.m3u，标记该版本为活动。"""
    row = query_one("SELECT * FROM baseline_version WHERE version=?", (version,))
    if not row:
        return {"ok": False, "msg": f"版本 {version} 不存在"}
    lf = row["live_file"]
    if not lf or not Path(lf).exists():
        return {"ok": False, "msg": f"版本 {version} 的快照文件缺失"}
    shutil.copy2(lf, os.path.join(SOURCE_DIR, M3U_LIVE_FILE))
    with db() as conn:
        conn.execute("UPDATE baseline_version SET active=0")
        conn.execute("UPDATE baseline_version SET active=1 WHERE version=?", (version,))
    return {"ok": True, "msg": f"已回退到基准 v{version}",
            "live_count": row["live_count"]}


def delete_version(version: int) -> dict:
    """删除一个基准版本（目录 + 数据库记录）。活动版本不允许删除。

    删除前把目录移入 基准数据/.trash/ 兜底，便于误删找回。
    """
    row = query_one("SELECT * FROM baseline_version WHERE version=?", (version,))
    if not row:
        return {"ok": False, "msg": f"版本 {version} 不存在"}
    if row["active"]:
        return {"ok": False, "msg": f"v{version} 是当前活动基准，不能删除；"
                                    f"请先固化新版本或回退到其它版本"}
    vdir = BASELINE_DIR / f"baseline_v{version}"
    if vdir.exists():
        trash = BASELINE_DIR / ".trash"
        trash.mkdir(parents=True, exist_ok=True)
        dst = trash / vdir.name
        n = 1
        while dst.exists():
            dst = trash / f"{vdir.name}_{n}"
            n += 1
        try:
            shutil.move(str(vdir), str(dst))
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "msg": f"删除失败：{e}"}
    with db() as conn:
        conn.execute("DELETE FROM baseline_version WHERE version=?", (version,))
    try:
        from .safety import log_change
        log_change("delete-baseline", f"删除基准版本 v{version}（已移入 .trash）")
    except Exception:
        pass
    return {"ok": True, "msg": f"已删除基准 v{version}"}


def freeze_status() -> dict:
    """返回固化状态：是否有待处理的频道变化、当前/历史版本。"""
    pending = query_one(
        "SELECT COUNT(*) c FROM channel WHERE change_type IS NOT NULL AND handled=0")["c"]
    total_change = query_one(
        "SELECT COUNT(*) c FROM channel WHERE change_type IS NOT NULL")["c"]
    run = query_one(
        "SELECT finished_at, new_count, offline, COALESCE(discarded,0) AS discarded "
        "FROM scan_run ORDER BY id DESC LIMIT 1")
    # 本轮扫描被用户「一键清空/忽略」→ 视为无变化，不参与固化判定
    discarded = bool(run and run["discarded"])
    round_has_change = bool(run and (run["new_count"] or run["offline"]) and not discarded)
    act = active_version()
    # 该轮扫描是否已固化：活动版本时间 >= 扫描完成时间
    frozen_for_round = bool(
        act and run and (act.get("created_at") or "") >= (run["finished_at"] or ""))
    ready = bool(round_has_change and pending == 0 and not frozen_for_round)
    return {
        "pending": pending,
        "total_change": total_change,
        "round_has_change": round_has_change,
        "discarded": discarded,
        "frozen_for_round": frozen_for_round,
        "ready_to_freeze": ready,
        "current_version": current_version(),
        "active": act,
        "keep": _keep(),
    }
