"""单频道 / 批量健康扫描（体检）。

与「全量扫描」(`scanner.run_scan`) 的区别：
  - 全量扫描：遍历整个网段，产出新增/失效/分辨率变化，进「频道变化」清单并触发风险管控；
  - 健康扫描：**只探测用户指定的频道**（单个 / 多选 / 本页全选），
    用于核查有效性并回填分辨率 / 视频 / 音频 / 声道 / 帧率，
    **不产生频道变化、不触发风险告警、不固化基准、不改动 tvg-id/名称**。

任务模型：提交后立刻返回 task_id，后台线程并发探测，前端轮询进度。
这样探测 100 个频道（每个最长 8s）也不会把 HTTP 请求卡死。
"""
from __future__ import annotations

import datetime as _dt
import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional

from ..config import load_config
from ..db import db, query_all
from .prober import probe, selftest, throttle

# task_id -> {"total","finished","items","online","offline","done","error",
#             "started_at","finished_at","probe_health"}
_TASKS: dict[str, dict] = {}
_LOCK = threading.Lock()

# 探测结果字段（用于前后比对）
_FIELDS = ("resolution", "video_codec", "audio_codec", "audio_channels",
           "frame_rate", "hdr")


def _now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_tracks(raw) -> list:
    """把库里的 audio_tracks JSON 解析成列表（失败返回 []，绝不抛异常）。"""
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        v = json.loads(raw)
        return v if isinstance(v, list) else []
    except Exception:  # noqa: BLE001
        return []


def _cfg_int(key: str, default: int) -> int:
    try:
        return int(load_config().get(key, default) or default)
    except Exception:  # noqa: BLE001
        return default


# ---------------------------------------------------------------- 目标加载
def _load_by_ids(ids: list[int]) -> list[dict]:
    """在用清单（channel 表）按主键加载。"""
    if not ids:
        return []
    qs = ",".join("?" for _ in ids)
    rows = query_all(
        "SELECT id, url, remark_name, display_name, norm_name, resolution, "
        "video_codec, audio_codec, audio_channels, audio_tracks, frame_rate, hdr, source "
        f"FROM channel WHERE id IN ({qs})", tuple(ids))
    out = []
    for r in rows:
        d = dict(r)
        d["_scope"] = "m3u"
        d["_key"] = d["id"]
        d["_name"] = d.get("remark_name") or d.get("display_name") or d.get("norm_name") or ""
        d["_tracks"] = _parse_tracks(d.get("audio_tracks"))
        out.append(d)
    return out


def _load_by_urls(urls: list[str]) -> list[dict]:
    """候选频道（扫描清单 scan_list_channel）按地址加载；不在清单里则回落 channel 表。"""
    if not urls:
        return []
    urls = [u for u in urls if u]
    out, seen = [], set()
    qs = ",".join("?" for _ in urls)
    try:
        rows = query_all(
            "SELECT url, remark_name, resolution, video_codec, audio_codec, "
            f"audio_channels, audio_tracks, frame_rate, hdr "
            f"FROM scan_list_channel WHERE url IN ({qs})",
            tuple(urls))
    except Exception:
        rows = []
    for r in rows:
        d = dict(r)
        d["_scope"] = "scan"
        d["_key"] = d["url"]
        d["_name"] = d.get("remark_name") or ""
        d["_tracks"] = _parse_tracks(d.get("audio_tracks"))
        seen.add(d["url"])
        out.append(d)
    rest = [u for u in urls if u not in seen]
    if rest:
        qs2 = ",".join("?" for _ in rest)
        try:
            rows2 = query_all(
                "SELECT id, url, remark_name, display_name, norm_name, resolution, "
                "video_codec, audio_codec, audio_channels, audio_tracks, frame_rate, hdr "
                f"FROM channel WHERE url IN ({qs2})", tuple(rest))
        except Exception:
            rows2 = []
        for r in rows2:
            d = dict(r)
            d["_scope"] = "m3u"
            d["_key"] = d["id"]
            d["_name"] = d.get("remark_name") or d.get("display_name") or d.get("norm_name") or ""
            d["_tracks"] = _parse_tracks(d.get("audio_tracks"))
            out.append(d)
    return out


def _targets(ids: Optional[list], urls: Optional[list]) -> list[dict]:
    items: list[dict] = []
    got_ids = {t["id"] for t in _load_by_ids(ids or [])}
    items.extend(_load_by_ids(ids or []))
    got_urls = {t["_key"] for t in items if t["_scope"] == "scan"}
    for t in _load_by_urls([u for u in (urls or []) if u not in got_urls]):
        if t["_scope"] == "m3u" and t["id"] in got_ids:
            continue
        items.append(t)
    # 去重（同一 id / 同一 url 只保留一个）
    uniq, seen = [], set()
    for t in items:
        k = (t["_scope"], t["_key"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(t)
    return uniq


# ---------------------------------------------------------------- 结果落库
def _apply(item: dict, res) -> tuple[list[str], bool, list]:
    """把探测结果写回对应表。

    返回 (发生变化的字段列表, 是否触发了多音轨保护, 最终写入的音轨明细)。
    """
    before = {f: (item.get(f) or "") for f in _FIELDS}
    if res.ok:
        after = {
            "resolution": res.resolution or before["resolution"],
            "video_codec": res.video_codec or before["video_codec"],
            "audio_codec": res.audio_codec or before["audio_codec"],
            "audio_channels": res.audio_channels or before["audio_channels"],
            "frame_rate": res.frame_rate or before["frame_rate"],
            # hdr 用 getattr 兜底：探测结果对象缺该字段时按「未知」处理，
            # 不得让 AttributeError 把整条回填打掉（2026-10-12 修）。
            "hdr": getattr(res, "hdr", None) or before["hdr"],
        }
    else:
        after = dict(before)
    now = _now()

    tracks = getattr(res, "audio_tracks", None) or []

    # ---- 多音轨保护 ----------------------------------------------------
    # 库里已记录 ≥2 条音轨，而本次只探到 1 条 → 大概率是本次采样漏轨
    # （网络抖动 / probesize 不足），若开启保护则**保留库中记录不降级**，
    # 避免把已确认的 AC3 5.1 又被写回成 MP2 2.0。
    old_tracks = item.get("_tracks") or []
    protected = False
    if (res.ok and len(old_tracks) >= 2 and len(tracks) == 1
            and _cfg_int("keep_multi_audio_track", 1) == 1):
        after["audio_codec"] = before["audio_codec"] or after["audio_codec"]
        after["audio_channels"] = before["audio_channels"] or after["audio_channels"]
        tracks = old_tracks
        protected = True

    changed = [f for f in _FIELDS if str(before[f] or "") != str(after[f] or "")]
    try:
        trk_json = json.dumps(tracks, ensure_ascii=False) if tracks else ""
    except Exception:
        trk_json = ""

    with db() as conn:
        if item["_scope"] == "m3u":
            if res.ok:
                conn.execute(
                    """UPDATE channel SET resolution=?, video_codec=?, audio_codec=?,
                       audio_channels=?,
                       audio_tracks=COALESCE(NULLIF(?,''),audio_tracks),
                       frame_rate=?, hdr=COALESCE(NULLIF(?,''),hdr),
                       last_online=?, abnormal=0,
                       updated_at=? WHERE id=?""",
                    (after["resolution"], after["video_codec"], after["audio_codec"],
                     after["audio_channels"], trk_json, after["frame_rate"],
                     after["hdr"], now, now, item["id"]))
            else:
                # 探测失败只标记异常，保留原有技术参数（不抹掉）
                conn.execute(
                    "UPDATE channel SET abnormal=1, updated_at=? WHERE id=?",
                    (now, item["id"]))
        else:
            conn.execute(
                """UPDATE scan_list_channel SET status=?, latest_scan_at=?,
                   video_codec=?, audio_codec=?, audio_channels=?,
                   audio_tracks=COALESCE(NULLIF(?,''),audio_tracks),
                   frame_rate=?, hdr=COALESCE(NULLIF(?,''),hdr),
                   resolution=COALESCE(NULLIF(?,''),resolution),
                   last_online=?, updated_at=? WHERE url=?""",
                ("online" if res.ok else "offline", now,
                 after["video_codec"], after["audio_codec"],
                 after["audio_channels"], trk_json, after["frame_rate"],
                 after["hdr"],
                 after["resolution"] if res.ok else "",
                 now if res.ok else (item.get("last_online") or ""),
                 now, item["url"]))
    return changed, protected, tracks


# ---------------------------------------------------------------- 任务入口
def start(ids: Optional[list] = None, urls: Optional[list] = None) -> dict:
    """提交一次健康扫描任务，立即返回 task_id。"""
    try:
        items = _targets(ids, urls)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    if not items:
        return {"ok": False, "error": "没有匹配到任何频道"}
    cfg = load_config()
    concurrency = max(1, min(int(cfg.get("scan_concurrency", "4") or 4), 16))
    timeout = int(cfg.get("scan_timeout", "8") or 8)
    st = selftest()

    tid = uuid.uuid4().hex[:12]
    task = {
        "task_id": tid, "total": len(items), "finished": 0, "items": [],
        "online": 0, "offline": 0, "done": False, "error": "",
        "cancelled": False,
        "started_at": _now(), "finished_at": "",
        "probe_health": st, "concurrency": concurrency, "timeout": timeout,
    }
    with _LOCK:
        _TASKS[tid] = task
        # 只保留最近 20 个任务，避免长期运行内存膨胀
        for k in list(_TASKS)[:-20]:
            _TASKS.pop(k, None)

    def _run():
        results = {}
        cancelled = False
        try:
            with ThreadPoolExecutor(max_workers=concurrency) as ex:
                def _probe_one(u):
                    throttle()          # 并发启动错峰（配置关闭时为空操作）
                    return probe(u, timeout=timeout)   # 内含失败重试 + 退避

                futs = {ex.submit(_probe_one, it["url"]): it for it in items}
                for fut in as_completed(futs):
                    with _LOCK:
                        cancelled = bool(task.get("cancelled"))
                    if cancelled:
                        # 尽量取消还没开始的探测任务
                        for f in futs:
                            f.cancel()
                        break
                    it = futs[fut]
                    try:
                        res = fut.result()
                    except Exception as e:  # noqa: BLE001
                        res = None
                        err = f"{type(e).__name__}: {e}"
                    else:
                        err = ""
                    if res is None:
                        results[it["_key"]] = (it, None, err)
                    else:
                        results[it["_key"]] = (it, res, err)
                    with _LOCK:
                        task["finished"] = len(results)
        except Exception as e:  # noqa: BLE001
            with _LOCK:
                task["error"] = f"{type(e).__name__}: {e}"

        out = []
        skipped = 0
        for it in items:
            _it, res, err = results.get(it["_key"], (it, None, "未执行"))
            if res is None:
                # 已取消时，未探测到的频道**跳过**（不计入失败，避免误导）
                with _LOCK:
                    if task.get("cancelled"):
                        skipped += 1
                        continue
                out.append({
                    "id": it.get("id"), "url": it["url"], "name": it["_name"],
                    "scope": it["_scope"], "ok": False, "error": err or "探测失败",
                    "resolution": "", "video_codec": "", "audio_codec": "",
                    "audio_channels": "", "frame_rate": "", "changed": [],
                    "audio_tracks": [], "audio_track_count": 0,
                    "audio_protected": False,
                })
                continue
            try:
                changed, _prot, _trks = _apply(it, res)
            except Exception as e:  # noqa: BLE001
                changed, _prot, _trks = [], False, []
                err = f"写库失败：{type(e).__name__}: {e}"
            out.append({
                "id": it.get("id"), "url": it["url"], "name": it["_name"],
                "scope": it["_scope"],                 "ok": res.ok,
                # 写库失败必须可见（2026-10-12 修）：此前 res.ok 时恒置空，
                # _apply 抛错会被静默吞掉，表现为「任务显示在线但没回填」。
                "error": (res.error or "") if not res.ok else (err or ""),
                "resolution": res.resolution or "", "video_codec": res.video_codec or "",
                # 触发多音轨保护时，回显的是**最终落库**的音轨（即库中原有记录）
                "audio_codec": (it.get("audio_codec") or res.audio_codec or "")
                               if _prot else (res.audio_codec or ""),
                "audio_channels": (it.get("audio_channels") or res.audio_channels or "")
                                  if _prot else (res.audio_channels or ""),
                "frame_rate": res.frame_rate or "",
                "audio_tracks": _trks or [],
                "audio_track_count": len(_trks or []),
                "audio_protected": _prot,
                "attempts": getattr(res, "attempts", 1) or 1,
                "retried": bool(getattr(res, "retried", False)),
                "changed": changed,
            })
        online = sum(1 for x in out if x["ok"])
        with _LOCK:
            task["items"] = out
            task["online"] = online
            task["offline"] = len(out) - online
            task["done"] = True
            task["finished"] = len(out)
            task["skipped"] = skipped
            task["finished_at"] = _now()
        try:
            from ..safety import log_change
            if cancelled:
                log_change("health-check",
                           f"健康扫描被用户停止：已探测 {len(out)}/{task['total']} "
                           f"（在线 {online}，离线 {len(out) - online}，"
                           f"跳过 {skipped}）")
            else:
                log_change("health-check",
                           f"健康扫描 {len(out)} 个频道：在线 {online}，"
                           f"离线 {len(out) - online}")
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True, name=f"health-{tid}").start()
    return {"ok": True, "task_id": tid, "total": len(items),
            "concurrency": concurrency, "timeout": timeout, "probe_health": st}


def cancel(task_id: str) -> bool:
    """请求停止一个健康扫描任务。返回是否已标记（任务不存在返回 False）。"""
    with _LOCK:
        t = _TASKS.get(task_id)
        if not t or t.get("done"):
            return False
        t["cancelled"] = True
        return True


def status(task_id: str) -> dict:
    with _LOCK:
        t = _TASKS.get(task_id)
        if not t:
            return {"ok": False, "error": "任务不存在或已过期"}
        return {
            "ok": True, "task_id": task_id, "done": t["done"],
            "total": t["total"], "finished": t["finished"],
            "online": t["online"], "offline": t["offline"],
            "cancelled": bool(t.get("cancelled")),
            "skipped": int(t.get("skipped") or 0),
            "error": t["error"], "started_at": t["started_at"],
            "finished_at": t["finished_at"], "probe_health": t["probe_health"],
            "items": t["items"],
        }
