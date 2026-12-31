"""回放（catchup）统一数据层。

背景（用户要求，2026-10-12 重构）：
  原「回放」模块只支持本地「catchup.m3u」注入，回放地址靠 `catchup_host + slug`
  拼装。现改为：

  1) 回放来源可以是**本地文件**（kind='file'）或**远程订阅链接**（kind='remote'），
     在「回放」页勾选启用、可调优先级排序。
  2) 所有来源解析出的回放频道按 **channel_key（归一化频道名）统一入库**，
     一个频道有多个来源时按来源优先级排序，默认取第一个注入。
  3) 回放地址直接取**源 m3u 的完整地址**（不再用 catchup_host 拼装），
     存 `catchup_source`（绝对 URL）。
  4) 支持定时同步回放订阅（scheduler 里另加一个 cron 任务）。

数据表：
  catchup_source —— 回放来源（本地文件 / 远程订阅）
  catchup_entry  —— 统一回放频道明细（channel_key 去重匹配）
"""
from __future__ import annotations

import datetime as _dt
import os
import re
from typing import Optional

from .config import DATA_DIR, M3U_CATCHUP_FILE, SOURCE_DIR, load_config
from .db import db
from .ingest.m3u_parser import extract_slug, parse_m3u_text
from .m3u.normalize import norm_key
from .safety import log_change

# 回放文件（上传的本地回放 m3u）存放目录
CATCHUP_FILES_DIR = DATA_DIR / "回放数据"

# 回放来源 tvg-id → 组播 tvg-id 别名（归一化后仍无法直接命中的）
ALIAS_TVGID = {
    "CGTN英语": "CGTN",
    "CCTV16": "CCTV16-4K",
}


def _now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------- 完整回放地址 ----------------

def build_catchup_url(live_url: str, catchup_source_attr: str) -> str:
    """把源 m3u 里的「直播地址 + catchup-source」拼成**完整回放地址**。

    规则（不再依赖 catchup_host）：
      - catchup-source 为空 → 直接用直播地址（无追加参数）；
      - catchup-source 已是绝对 http(s) → 直接用；
      - catchup-source 以 `?` / `&` 开头 → 直播地址 + 追加参数；
      - 其它 → 直播地址 + catchup-source（相对路径或其它后缀）。
    """
    attr = (catchup_source_attr or "").strip()
    if not attr:
        return (live_url or "").strip()
    if attr.lower().startswith(("http://", "https://")):
        return attr
    base = (live_url or "").strip()
    if not base:
        return attr
    return base + attr


# ---------------- 来源解析 ----------------

def _fetch_text(path: str, kind: str) -> str:
    """读取回放来源内容：kind='file' 读本地文件，'remote' 拉取远程订阅。"""
    if kind == "remote":
        import requests
        r = requests.get(path, timeout=20,
                         headers={"User-Agent": "IPTV-Scanner/1.0"})
        r.raise_for_status()
        # 兼容 GBK / UTF-8 等编码
        r.encoding = r.apparent_encoding or r.encoding or "utf-8"
        return r.text
    # 本地文件：支持绝对路径 / 相对 BASE_DIR 的路径
    p = path
    if not os.path.isabs(p):
        p = os.path.join(SOURCE_DIR.parent, path)
    with open(p, encoding="utf-8", errors="replace") as f:
        return f.read()


def _default_days() -> int:
    try:
        return int(load_config().get("catchup_days", "7") or 7)
    except Exception:
        return 7


def parse_catchup_entries(text: str, days: Optional[int] = None) -> list[dict]:
    """解析回放 m3u 文本 → 回放频道明细列表（只收录真正声明了 catchup 的条目）。

    每项返回：{channel_key, tvg_id, tvg_name, display_name, group_title,
              catchup_mode, catchup_days, catchup_source, live_url, slug}
    """
    days = _default_days() if days is None else days
    out: list[dict] = []
    for e in parse_m3u_text(text):
        cap_mode = (e.attrs.get("catchup") or "").strip()
        if not cap_mode:
            # 无 catchup 属性 → 纯直播源，不支持回放，跳过
            continue
        tvg_id = e.tvg_id or ""
        tvg_name = e.tvg_name or ""
        disp = e.title or tvg_name or tvg_id
        # 回放天数：以源自身 catchup-days 为准；未写则回落配置默认天数
        try:
            own_days = int(str(e.attrs.get("catchup-days") or "").strip() or 0)
        except Exception:
            own_days = 0
        eff_days = own_days if own_days > 0 else days
        full = build_catchup_url(e.url, e.attrs.get("catchup-source", ""))
        # 模式归一（2026-10-12）：catchup_source 存的是**完整回放地址**
        # （build_catchup_url 已把直播地址拼好）。若沿用源里的 append，
        # 播放器会把该完整地址再拼一次直播地址 → 回放无法播放。
        # 故绝对 http(s) 地址一律注入为 default（默认/覆盖模式）。
        if full.lower().startswith(("http://", "https://")):
            cap_mode = "default"
        key = norm_key(tvg_id or tvg_name or disp)
        if not key:
            continue
        out.append({
            "channel_key": key,
            "tvg_id": tvg_id,
            "tvg_name": tvg_name,
            "display_name": disp,
            "group_title": e.group_title or "",
            "catchup_mode": cap_mode,
            "catchup_days": eff_days,
            "catchup_source": full,
            "live_url": e.url,
            "slug": extract_slug(full) or "",
        })
    return out


# ---------------- 来源 CRUD ----------------

def list_sources() -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM catchup_source ORDER BY priority ASC, id ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def get_source(sid: int) -> Optional[dict]:
    with db() as conn:
        r = conn.execute("SELECT * FROM catchup_source WHERE id=?",
                         (sid,)).fetchone()
    return dict(r) if r else None


def add_source(name: str, kind: str, path: str,
               enabled: int = 1, priority: Optional[int] = None) -> dict:
    name = (name or "").strip() or "未命名来源"
    kind = "file" if kind != "remote" else "remote"
    path = (path or "").strip()
    if not path:
        raise ValueError("来源地址/路径不能为空")
    now = _now()
    with db() as conn:
        if priority is None:
            p = conn.execute(
                "SELECT COALESCE(MAX(priority),0)+1 p FROM catchup_source"
            ).fetchone()["p"]
        else:
            p = int(priority)
        cur = conn.execute(
            """INSERT INTO catchup_source
               (name, kind, path, enabled, priority, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?)""",
            (name, kind, path, 1 if enabled else 0, p, now, now))
        sid = cur.lastrowid
    log_change("catchup-source-add", f"新增回放来源 #{sid} {name}（{kind}: {path}）")
    sync_source(sid)
    return get_source(sid) or {"id": sid, "name": name}


def update_source(sid: int, **fields) -> dict:
    row = get_source(sid)
    if not row:
        raise ValueError(f"来源 #{sid} 不存在")
    allowed = {"name", "kind", "path", "enabled", "priority"}
    sets, vals = [], []
    for k, v in fields.items():
        if k not in allowed or v is None:
            continue
        if k == "enabled":
            v = 1 if v else 0
        elif k == "priority":
            v = int(v)
        else:
            v = str(v).strip()
        sets.append(f"{k}=?")
        vals.append(v)
    if not sets:
        return row
    sets.append("updated_at=?")
    vals.append(_now())
    vals.append(sid)
    with db() as conn:
        conn.execute(f"UPDATE catchup_source SET {', '.join(sets)} WHERE id=?",
                     vals)
    log_change("catchup-source-edit", f"修改回放来源 #{sid}：{', '.join(fields)}")
    return get_source(sid)


def delete_source(sid: int) -> dict:
    row = get_source(sid)
    if not row:
        return {"ok": False, "msg": f"来源 #{sid} 不存在"}
    with db() as conn:
        conn.execute("DELETE FROM catchup_entry WHERE source_id=?", (sid,))
        conn.execute("DELETE FROM catchup_source WHERE id=?", (sid,))
    log_change("catchup-source-del",
               f"删除回放来源 #{sid} {row['name']}（含其回放明细）")
    return {"ok": True, "msg": f"已删除来源 {row['name']}"}


def reorder_sources(ids: list[int]) -> dict:
    """按给定 id 顺序重排优先级（排在前面的 priority 更小 = 更优先）。"""
    ids = [int(x) for x in ids]
    with db() as conn:
        for i, sid in enumerate(ids):
            conn.execute("UPDATE catchup_source SET priority=?, updated_at=? "
                         "WHERE id=?", (i, _now(), sid))
    log_change("catchup-source-order", f"重排回放来源优先级：{ids}")
    return {"ok": True, "count": len(ids)}


# ---------------- 同步（解析来源 → 统一入库） ----------------

def sync_source(sid: int) -> dict:
    """解析单个来源，重建其回放明细（先删旧再插入），更新来源同步状态。"""
    row = get_source(sid)
    if not row:
        return {"ok": False, "msg": f"来源 #{sid} 不存在"}
    now = _now()
    try:
        text = _fetch_text(row["path"], row["kind"])
        entries = parse_catchup_entries(text)
    except Exception as e:  # noqa: BLE001
        with db() as conn:
            conn.execute(
                "UPDATE catchup_source SET last_status=?, updated_at=? WHERE id=?",
                (f"同步失败: {type(e).__name__}: {e}", now, sid))
        return {"ok": False, "msg": f"同步失败：{e}", "error": str(e)}

    with db() as conn:
        conn.execute("DELETE FROM catchup_entry WHERE source_id=?", (sid,))
        for en in entries:
            conn.execute(
                """INSERT INTO catchup_entry
                   (source_id, channel_key, tvg_id, tvg_name, display_name,
                    group_title, catchup_mode, catchup_days, catchup_source,
                    live_url, slug, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sid, en["channel_key"], en["tvg_id"], en["tvg_name"],
                 en["display_name"], en["group_title"], en["catchup_mode"],
                 en["catchup_days"], en["catchup_source"], en["live_url"],
                 en["slug"], now, now))
        conn.execute(
            "UPDATE catchup_source SET last_sync_at=?, last_status=?, "
            "entry_count=?, updated_at=? WHERE id=?",
            (now, "同步成功", len(entries), now, sid))
    log_change("catchup-sync", f"同步回放来源 #{sid} {row['name']}：{len(entries)} 个回放频道")
    return {"ok": True, "source_id": sid, "entries": len(entries)}


def sync_all() -> dict:
    """同步所有已启用来源；返回各来源结果汇总。"""
    results = []
    for s in list_sources():
        if not s.get("enabled"):
            continue
        results.append({"id": s["id"], "name": s["name"],
                        **sync_source(s["id"])})
    ok = sum(1 for r in results if r.get("ok"))
    return {"ok": True, "synced": ok, "total": len(results), "results": results}


def ensure_default_source() -> dict:
    """首次启动迁移：把本地「catchup.m3u」登记为默认回放来源（若来源表为空）。"""
    with db() as conn:
        n = conn.execute("SELECT COUNT(*) c FROM catchup_source").fetchone()["c"]
    if n > 0:
        return {"ok": True, "msg": "已有回放来源，跳过默认迁移", "created": False}
    path = os.path.join(SOURCE_DIR, M3U_CATCHUP_FILE)
    if not os.path.exists(path):
        # 兼容旧部署的回放文件名：取源目录里除组播清单外的第一个 m3u
        try:
            for fn in sorted(os.listdir(SOURCE_DIR)):
                if fn.lower().endswith(".m3u") and fn != "组播播放列表.m3u":
                    path = os.path.join(SOURCE_DIR, fn)
                    break
        except Exception:
            pass
    src = add_source("本地回放来源", "file", path, enabled=1, priority=0)
    return {"ok": True, "created": True, "source": src,
            "msg": f"已登记默认回放来源：本地回放来源{path}"}


# ---------------- 统一回放频道库 ----------------

def list_entries(enabled_only: bool = True) -> list[dict]:
    """列出统一回放频道明细（含来源信息），按来源优先级 + 频道键排序。"""
    sql = """
        SELECT ce.*, cs.name AS source_name, cs.kind AS source_kind,
               cs.priority AS source_priority, cs.enabled AS source_enabled
        FROM catchup_entry ce
        JOIN catchup_source cs ON cs.id = ce.source_id
    """
    if enabled_only:
        sql += " WHERE cs.enabled=1"
    sql += " ORDER BY cs.priority ASC, ce.channel_key ASC, ce.id ASC"
    with db() as conn:
        rows = conn.execute(sql).fetchall()
    return [dict(r) for r in rows]


def grouped_entries(enabled_only: bool = True) -> list[dict]:
    """按频道（channel_key）聚合回放数据，用于「回放」页统一频道列表。

    每个分组返回：channel_key / 显示名 / tvg_id / 来源数 / 来源明细列表
    （按来源优先级排序，第一个即默认注入参数）。
    """
    items = list_entries(enabled_only=enabled_only)
    groups: dict[str, dict] = {}
    for it in items:
        k = it["channel_key"]
        g = groups.get(k)
        if g is None:
            g = groups[k] = {
                "channel_key": k,
                "display_name": it["display_name"] or it["tvg_name"] or it["tvg_id"] or k,
                "tvg_id": it["tvg_id"] or "",
                "tvg_name": it["tvg_name"] or "",
                "group_title": it["group_title"] or "",
                "source_count": 0,
                "sources": [],
            }
        g["source_count"] += 1
        g["sources"].append({
            "entry_id": it["id"],
            "source_id": it["source_id"],
            "source_name": it["source_name"],
            "source_kind": it["source_kind"],
            "source_priority": it["source_priority"],
            "catchup_mode": it["catchup_mode"],
            "catchup_days": it["catchup_days"],
            "catchup_source": it["catchup_source"],
            "slug": it["slug"],
        })
    return list(groups.values())


# ---------------- 匹配 / 注入 ----------------

def _entries_map(enabled_only: bool = True) -> dict[str, list[dict]]:
    """channel_key → 回放明细列表（已按来源优先级排序）。"""
    mp: dict[str, list[dict]] = {}
    for it in list_entries(enabled_only=enabled_only):
        mp.setdefault(it["channel_key"], []).append(it)
    return mp


def _lookup(mp: dict, key: str, tvg_id: str) -> Optional[dict]:
    hit = mp.get(key)
    if not hit:
        alias = ALIAS_TVGID.get(tvg_id or "", None)
        if alias:
            hit = mp.get(norm_key(alias))
    return hit[0] if hit else None


def _opt_dict(it: dict) -> dict:
    """把回放明细转成前端选项结构（含来源名 / 完整回放地址）。"""
    return {
        "entry_id": it["id"], "source_id": it["source_id"],
        "source_name": it["source_name"], "source_kind": it["source_kind"],
        "catchup_mode": it["catchup_mode"], "catchup_days": it["catchup_days"],
        "catchup_source": it["catchup_source"], "slug": it["slug"],
    }


def injectable_channels() -> list[dict]:
    """返回「有回放参数的在用频道」列表（供回放页展示）。

    每个频道附带 `options`（可选的回放来源，按优先级排序，第一个为默认注入项）
    与当前注入状态。只返回至少命中一个回放来源的频道。
    """
    mp = _entries_map(enabled_only=True)
    with db() as conn:
        rows = conn.execute(
            "SELECT id, norm_name, display_name, remark_name, tvg_id, tvg_name, "
            "group_title, support_catchup, catchup_source, catchup_slug, "
            "catchup_entry_id, catchup_mode, catchup_days "
            "FROM channel WHERE source='m3u' ORDER BY sort_order ASC, id ASC"
        ).fetchall()
    out: list[dict] = []
    for r in rows:
        names = [r["tvg_id"], r["tvg_name"], r["remark_name"], r["norm_name"]]
        opts: list[dict] = []
        seen: set[int] = set()
        for name in names:
            if not name:
                continue
            for it in mp.get(norm_key(name), []):
                if it["id"] in seen:
                    continue
                seen.add(it["id"])
                opts.append(_opt_dict(it))
            alias = ALIAS_TVGID.get(name or "", None)
            if alias:
                for it in mp.get(norm_key(alias), []):
                    if it["id"] in seen:
                        continue
                    seen.add(it["id"])
                    opts.append(_opt_dict(it))
        if not opts:
            continue
        out.append({
            "channel_id": r["id"],
            "name": r["display_name"] or r["remark_name"] or r["norm_name"],
            "tvg_id": r["tvg_id"] or "",
            "group_title": r["group_title"] or "",
            "support_catchup": bool(r["support_catchup"]),
            "current_entry_id": r["catchup_entry_id"],
            "current_source": r["catchup_source"],
            "catchup_mode": r["catchup_mode"],
            "catchup_days": r["catchup_days"],
            "catchup_slug": r["catchup_slug"],
            "options": opts,
        })
    return out


def match_for_channel(*names: str) -> Optional[dict]:
    """按频道名（tvg_id / tvg_name / remark_name / norm_name）匹配最高优先级的回放参数。

    命中返回 {mode, days, source, slug, tvg_id, entry_id, source_id, source_name}；
    未命中返回 None。供「新增频道纳入时自动注入回放」与批量注入使用。
    """
    mp = _entries_map(enabled_only=True)
    if not mp:
        return None
    for name in names:
        if not name:
            continue
        key = norm_key(name)
        hit = mp.get(key)
        if not hit:
            alias = ALIAS_TVGID.get(name, None)
            if alias:
                hit = mp.get(norm_key(alias))
        if hit:
            it = hit[0]
            return {
                "mode": it["catchup_mode"],
                "days": it["catchup_days"],
                "source": it["catchup_source"],
                "slug": it["slug"],
                "tvg_id": it["tvg_id"],
                "entry_id": it["id"],
                "source_id": it["source_id"],
                "source_name": it["source_name"],
            }
    return None


def inject(ids: Optional[list[int]] = None) -> dict:
    """批量注入回放：对在用清单频道（或指定 ids）匹配统一回放库，命中写入参数。

    每个频道取**最高优先级来源**的第一个回放参数（默认注入）。
    返回 {injected, total}。
    """
    mp = _entries_map(enabled_only=True)
    now = _now()
    injected = total = 0
    with db() as conn:
        if ids:
            qs = ",".join("?" for _ in ids)
            rows = conn.execute(
                f"SELECT id, tvg_id, tvg_name, remark_name, norm_name FROM channel "
                f"WHERE source='m3u' AND id IN ({qs})", ids).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, tvg_id, tvg_name, remark_name, norm_name FROM channel "
                "WHERE source='m3u'").fetchall()
        total = len(rows)
        for row in rows:
            hit = _lookup(mp, norm_key(row["tvg_id"] or row["norm_name"]),
                          row["tvg_id"] or "")
            if not hit:
                hit = _lookup(mp, norm_key(row["tvg_name"] or ""),
                              row["tvg_id"] or "")
            if not hit:
                hit = _lookup(mp, norm_key(row["remark_name"] or ""),
                              row["tvg_id"] or "")
            if not hit:
                continue
            conn.execute(
                """UPDATE channel SET support_catchup=1, catchup_mode=?,
                   catchup_days=?, catchup_source=?, catchup_slug=?,
                   catchup_entry_id=?, updated_at=? WHERE id=?""",
                (hit["catchup_mode"], hit["catchup_days"], hit["catchup_source"],
                 hit["slug"], hit["id"], now, row["id"]))
            injected += 1
    log_change("catchup-inject",
               f"注入回放参数 {injected}/{total} 个频道"
               + ("（选中）" if ids else "（全部）"))
    return {"injected": injected, "total": total}


def clear(ids: Optional[list[int]] = None) -> int:
    """清除回放注入（support_catchup 归零 + 清空回放字段）。返回清除条数。"""
    now = _now()
    with db() as conn:
        if ids:
            qs = ",".join("?" for _ in ids)
            cur = conn.execute(
                f"UPDATE channel SET support_catchup=0, catchup_mode=NULL, "
                f"catchup_days=NULL, catchup_source=NULL, catchup_slug=NULL, "
                f"catchup_entry_id=NULL, updated_at=? WHERE id IN ({qs})",
                [now] + ids)
        else:
            cur = conn.execute(
                "UPDATE channel SET support_catchup=0, catchup_mode=NULL, "
                "catchup_days=NULL, catchup_source=NULL, catchup_slug=NULL, "
                "catchup_entry_id=NULL, updated_at=?", (now,))
    n = cur.rowcount
    log_change("catchup-clear", f"清除回放参数 {n} 个频道"
               + ("（选中）" if ids else "（全部）"))
    return n


def set_channel_inject(cid: int, entry_id: Optional[int] = None) -> dict:
    """按频道手动选择回放注入参数。

    entry_id 为 None → 按优先级自动注入（等价批量注入该频道）；
    entry_id 为 0 → 清除该频道回放；
    其它 → 注入指定的回放明细（catchup_entry）。
    """
    row = None
    with db() as conn:
        row = conn.execute(
            "SELECT id, tvg_id, tvg_name, remark_name, norm_name FROM channel "
            "WHERE id=?", (cid,)).fetchone()
    if not row:
        raise ValueError(f"频道 #{cid} 不存在")

    if entry_id == 0:
        clear([cid])
        return {"ok": True, "cleared": True, "msg": "已清除该频道回放参数"}

    if entry_id is None:
        inject([cid])
        return {"ok": True, "injected": True, "msg": "已按优先级自动注入"}

    with db() as conn:
        en = conn.execute(
            """SELECT ce.*, cs.enabled AS source_enabled
               FROM catchup_entry ce
               JOIN catchup_source cs ON cs.id=ce.source_id
               WHERE ce.id=?""", (entry_id,)).fetchone()
    if not en:
        raise ValueError(f"回放明细 #{entry_id} 不存在")
    now = _now()
    with db() as conn:
        conn.execute(
            """UPDATE channel SET support_catchup=1, catchup_mode=?,
               catchup_days=?, catchup_source=?, catchup_slug=?,
               catchup_entry_id=?, updated_at=? WHERE id=?""",
            (en["catchup_mode"], en["catchup_days"], en["catchup_source"],
             en["slug"], en["id"], now, cid))
    log_change("catchup-set", f"#{cid} 手动选择回放来源（entry #{entry_id}）")
    return {"ok": True, "msg": "已更新该频道的回放注入参数"}
