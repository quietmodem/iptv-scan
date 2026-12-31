"""扫描调度：并发探测 → 差异比对 → 写 scan_run/scan_item → 导出 JSON 报告。"""
from __future__ import annotations

import datetime as _dt
import ipaddress
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed

from ..config import OUTPUT_DIR, get_scan_targets, load_config
from ..db import db
from ..safety import check_risk, log_change
from .prober import probe, selftest, throttle

# 扫描网段（两段）。可用 config.scan_targets 覆盖（前缀 + 网段 一一对应）


def build_display(name: str, resolution, video, audio, channels,
                  frame_rate=None) -> str:
    """为新增频道拼装显示名（仅 2160P 带帧率）。"""
    parts = [name or ""]
    if resolution:
        parts.append(resolution)
    if resolution == "2160P" and frame_rate:
        parts.append(f"{frame_rate}帧")
    if video:
        parts.append(video)
    if audio:
        parts.append(f"{audio}_{channels}" if channels else audio)
    return "-".join(p for p in parts if p)


def build_suggest_name(resolution, video, audio, channels,
                       frame_rate=None) -> str:
    """为新增频道生成「未知频道-分辨率-视频-音频」建议名。

    用户在后台点「改名」时，输入框预填这个名字，只需把开头的「未知频道」
    改成真实频道名即可（例：未知频道-1080P-H264-MP2）。
    """
    return build_display("未知频道", resolution, video, audio, channels, frame_rate)


def _now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _iter_urls(scan_targets: list[dict]) -> list[str]:
    """按「前缀 + 网段 + 端口」三要素一一对应展开探测地址列表（去重）。

    每个组合把网段内每个主机 IP 拼成 `{prefix}/{ip}:{port}` 的完整单播地址。
    端口从组合内取（不再全局统一，支持多端口场景）。
    不同前缀/端口下的同名 IP 会产生不同地址，不会被误去重。
    """
    urls: list[str] = []
    seen: set[str] = set()
    for t in scan_targets:
        prefix = (t.get("prefix") or "").strip()
        cidr = (t.get("cidr") or "").strip()
        port = (t.get("port") or "").strip() or "4056"
        if not prefix or not cidr:
            continue
        try:
            net = ipaddress.ip_network(cidr, strict=False)
            for ip in net.hosts():
                url = build_url(str(ip), prefix, port)
                if url not in seen:
                    seen.add(url)
                    urls.append(url)
        except Exception:
            continue
    return urls


def build_url(ip: str, prefix: str, port: str) -> str:
    return f"{prefix.rstrip('/')}/{ip}:{port}"


def _baseline_snapshot() -> dict:
    """扫描变化的**比对基准**：上一版固化的扫描清单快照明细 {url: row}。

    还没固化过（首次扫描）时退回「当前扫描清单明细」，
    这样「新增」只报清单外的新地址，不会把整网在线地址全报成新增。
    """
    try:
        from ..scanlist import baseline_items, list_channels
        items = baseline_items()
        if items:
            return items
        return {
            r["url"]: {
                "url": r["url"],
                "remark_name": r.get("remark_name") or "",
                "resolution": r.get("resolution") or "",
                "video_codec": r.get("video_codec") or "",
                "audio_codec": r.get("audio_codec") or "",
                "audio_channels": r.get("audio_channels") or "",
                "frame_rate": r.get("frame_rate") or "",
                "hdr": r.get("hdr") or "",
                "status": r.get("status") or "",
            }
            for r in list_channels() if r.get("url")
        }
    except Exception:  # noqa: BLE001
        return {}


def _baseline_version() -> int:
    """当前生效的扫描清单基准版本号（0=尚未固化）。"""
    try:
        from ..scanlist import current_baseline_version
        return int(current_baseline_version() or 0)
    except Exception:  # noqa: BLE001
        return 0


def run_scan(verbose: bool = False,
             progress_cb=None,
             cancel_cb=None) -> dict:
    """执行一轮全量扫描。

    progress_cb: 可选回调 `cb(done, total, online, phase)`，每探测完一个地址
                 调用一次；阶段切换（探测→比对写库→同步清单）也会调用。
                 用于后台实时展示进度（前端轮询 /api/scan/status）。
                 回调内抛异常不会影响扫描本身。
    cancel_cb:   可选取消检查 `cb() -> bool`，每探测完一个地址调用一次；
                 返回 True 时**立即中断探测**，已探测部分不参与比对/写库
                 （避免半轮脏数据），scan_run 标记为 discarded。
    """
    cfg = load_config()
    concurrency = int(cfg.get("scan_concurrency", "4") or 4)
    timeout = int(cfg.get("scan_timeout", "8") or 8)
    scan_targets = get_scan_targets(cfg)

    started = _now()
    run_id = None
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO scan_run(started_at) VALUES (?)", (started,)
        )
        run_id = cur.lastrowid
        # channel 表全量索引（含在用清单与已入库的候选），
        # 用于把「变化」落到已有行上（UPDATE）或判定需要新建行（INSERT）。
        known = {r["url"]: dict(r) for r in conn.execute(
            "SELECT id, url, norm_name, remark_name, tvg_id, group_title, enabled, "
            "resolution, video_codec, audio_codec, audio_channels, frame_rate, source "
            "FROM channel"
        ).fetchall()}

    targets = _iter_urls(scan_targets)
    results: dict[str, dict] = {}

    def _work(url: str):
        throttle()                      # 并发启动错峰（配置关闭时为空操作）
        res = probe(url, timeout=timeout)   # 内含失败重试 + 退避
        return url, res

    # ---- 探测并实时上报进度 ----
    _done = 0
    _total = len(targets)
    _online = 0

    def _emit(phase: str = "探测"):
        if not progress_cb:
            return
        try:
            progress_cb(_done, _total, _online, phase)
        except Exception:  # noqa: BLE001  回调失败不影响扫描
            pass

    def _tick(ok: bool):
        nonlocal _done, _online
        _done += 1
        if ok:
            _online += 1
        _emit("探测")

    _emit("准备")

    cancelled = False
    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        futures = {ex.submit(_work, url): url for url in targets}
        for fut in as_completed(futures):
            if cancel_cb:
                try:
                    if cancel_cb():
                        cancelled = True
                        break
                except Exception:  # noqa: BLE001  取消检查失败不影响扫描
                    pass
            url, res = fut.result()
            results[url] = {
                "ok": res.ok, "resolution": res.resolution,
                "video": res.video_codec, "audio": res.audio_codec,
                "channels": res.audio_channels, "frame_rate": res.frame_rate,
                "hdr": getattr(res, "hdr", None),
                "error": res.error,
                # 多音轨明细（如 AC3 5.1 + MP2 2.0），供清单/详情展示
                "audio_tracks": getattr(res, "audio_tracks", []) or [],
                # 重试诊断：靠第几次才探通（attempts>1 说明链路有抖动）
                "attempts": getattr(res, "attempts", 1) or 1,
                "retried": bool(getattr(res, "retried", False)),
            }
            _tick(res.ok)
        if cancelled:
            # 尽量取消还没开始的探测任务
            for f in futures:
                f.cancel()

    online_urls = {u for u, r in results.items() if r["ok"]}

    # ---- 用户中途取消：已探测部分不参与比对/写库，避免半轮脏数据 ----
    if cancelled:
        now = _now()
        with db() as conn:
            conn.execute(
                "UPDATE scan_run SET finished_at=?, scanned=?, online=?, "
                "offline=0, new_count=0, res_count=0, risk_level='ok', "
                "discarded=1 WHERE id=?",
                (now, len(results), len(online_urls), run_id))
        log_change("scan-cancel",
                   f"run#{run_id} 扫描被用户取消：已探测 {len(results)}/{len(targets)}，"
                   f"本轮结果未入库")
        _emit("已取消")
        return {
            "run_id": run_id, "started_at": started, "finished_at": now,
            "scanned": len(results), "online": len(online_urls),
            "offline_count": 0, "new_count": 0, "res_count": 0,
            "baseline_total": 0, "baseline_version": 0,
            "baseline_source": "已取消（本轮结果未入库）",
            "cancelled": True,
            "cancelled_total": len(targets),
            "risk": {"level": "ok", "message": "扫描被用户取消，本轮结果未入库"},
            "probe_health": {"ok": True, "error": None,
                             "scanned": len(results),
                             "online": len(online_urls)},
            "new": [], "offline": [], "res": [],
        }

    # ---- 比对基准 = 上一版固化的「扫描清单」快照 ----
    # 用户要求：新增 / 失效 / 分辨率变化都相对**扫描清单的上一版本**计算，
    # 而不是相对「在用清单（组播清单）」。这样未入库但上版在线的频道
    # 掉线或分辨率变了，也能被发现。
    base = _baseline_snapshot()
    base_urls = set(base.keys())
    baseline_total = len(base_urls)
    base_version = _baseline_version()

    # 新发现 = 本次在线、但不在上一版扫描清单里
    new_urls = sorted(online_urls - base_urls)
    # 失效 = 上一版扫描清单里「上版在线或状态未知」、**本次实际探测过**却探测不到的地址。
    #  - 要求 `u in results`：地址必须在本次扫描网段内真的被探测过，
    #    否则不在扫描范围的地址会被误报失效。
    #  - 基准 status 为空（如 xlsx 首次固化、还没扫描过）视同「未知」，同样参与失效
    #    判定 —— 否则首次扫描永远报不出失效（用户反馈的 bug）。
    #  - 上版明确 offline 的不再重复报失效（避免噪音）。
    offline_urls = sorted(
        u for u, b in base.items()
        if u in results and not results[u]["ok"]
        and (b.get("status") or "") != "offline")

    # 技术参数变化 = 上版在线（或状态未知）且本次也在线，但以下任一技术参数
    # 与快照不同：分辨率 / 视频编码 / 帧率 / 动态范围 / 音频编码 / 声道。
    # 这样「未入库频道的分辨率变化」之外的参数漂移（如视频从 H264→H265、
    # 动态范围从 SDR→HLG）也能被发现。
    _TECH_FIELDS = (
        ("resolution", "resolution"),
        ("video_codec", "video"),
        ("frame_rate", "frame_rate"),
        ("hdr", "hdr"),
        ("audio_codec", "audio"),
        ("audio_channels", "channels"),
    )
    tech_changed: list[dict] = []   # [{url, old, new, changes:[...]}]
    for u in sorted(online_urls & base_urls):
        b = base[u]
        if (b.get("status") or "") == "offline":
            continue
        r = results[u]
        diffs = []
        for key, res_key in _TECH_FIELDS:
            old_v = (b.get(key) or "").strip()
            new_v = (r.get(res_key) or "").strip()
            if old_v and new_v and old_v != new_v:
                diffs.append({"field": key, "old": old_v, "new": new_v})
        if diffs:
            tech_changed.append({"url": u, "diffs": diffs})

    # 风险管控：相对基准清单的变动（新增+失效+技术参数变化）是否超阈值
    risk = check_risk(len(new_urls), len(offline_urls) + len(tech_changed),
                      baseline_total)
    anomalous = risk["level"] == "warn"
    if anomalous:
        log_change(
            "scan-risk",
            f"run#{run_id} 相对【{('扫描清单 v%s' % base_version) if base_version else '扫描清单'}】"
            f"变动 新增{len(new_urls)}/失效{len(offline_urls)}"
            f"/参数变化{len(tech_changed)}",
            risk,
        )

    now = _now()
    new_items, offline_items, res_items = [], [], []
    _emit("比对写库")

    def _row_id(conn, u: str, b: dict, change_type: str):
        """拿到 url 在 channel 表中的 id。

        未入库的清单频道（不在 channel 表）会被**新建**一条 source='scan' 的记录，
        这样「未入库频道失效 / 分辨率变化」也能出现在变化清单里供处理。
        返回 (id, 显示名)，拿不到 id 时返回 (None, 名称)。
        """
        info = known.get(u)
        if info:
            return info["id"], (info.get("remark_name")
                                or info.get("norm_name") or u)
        name = (b.get("remark_name") or "").strip() or u.rsplit("/", 1)[-1]
        conn.execute(
            """INSERT OR IGNORE INTO channel
               (norm_name, display_name, remark_name, tvg_id, tvg_name, group_title,
                resolution, video_codec, audio_codec, audio_channels, frame_rate,
                enabled, is_new, abnormal, change_type, handled, source, url,
                first_seen, last_online, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (u, name, name, None, name, "待分组",
             b.get("resolution") or "", b.get("video_codec") or "",
             b.get("audio_codec") or "", b.get("audio_channels") or "",
             b.get("frame_rate") or "",
             0, 0, 0, change_type, 0, "scan", u, now, "", now, now),
        )
        row = conn.execute("SELECT id FROM channel WHERE url=?", (u,)).fetchone()
        return (row["id"] if row else None), name

    with db() as conn:
        # 先把上一轮**未处理完**的频道变化清掉，保证「变化清单」只反映最近一次扫描。
        # 已处理的（handled=1）保留（其中新增已转为在用清单，不再属于变化）。
        # 注意：只清扫描产生的 new/dead/res，不动「缺失登记」（missing，审计差异）。
        conn.execute(
            "DELETE FROM channel WHERE change_type IN ('new','dead','res') "
            "AND handled=0 AND source!='m3u'")
        conn.execute(
            "UPDATE channel SET change_type=NULL, abnormal=0 "
            "WHERE change_type IN ('new','dead','res') AND handled=0 AND source='m3u'")

        # ---- 新增频道：入库为「变化-新增」，待人工纳入/忽略 ----
        for u in new_urls:
            r = results[u]
            name = u.rsplit("/", 1)[-1]
            # 建议名：未知频道-分辨率-视频-音频（用户改名时预填，只需替换开头）
            sug = build_suggest_name(r["resolution"], r["video"],
                                     r["audio"], r["channels"], r["frame_rate"])
            disp = build_display(name, r["resolution"], r["video"],
                                 r["audio"], r["channels"], r["frame_rate"])
            conn.execute(
                """INSERT OR IGNORE INTO channel
                (norm_name, display_name, remark_name, tvg_id, tvg_name, group_title,
                 resolution, video_codec, audio_codec, audio_channels, frame_rate, hdr,
                 enabled, is_new, abnormal, change_type, handled, source, url,
                 first_seen, last_online, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (u, disp, sug, None, sug, "待分组", r["resolution"], r["video"],
                 r["audio"], r["channels"], r["frame_rate"], r.get("hdr"),
                 0, 1, 0, "new", 0, "scan", u, now, now, now, now),
            )
            new_items.append({"url": u, **r})
            conn.execute(
                """INSERT INTO scan_item(run_id, url, name, result,
                probed_resolution, probed_video, probed_audio) VALUES (?,?,?,?,?,?,?)""",
                (run_id, u, u, "new", r["resolution"], r["video"], r["audio"]),
            )

        # ---- 失效频道：标记为「变化-失效」，待人工删除/忽略 ----
        for u in offline_urls:
            b = base.get(u) or {}
            cid, label = _row_id(conn, u, b, "dead")
            if not cid:
                continue
            conn.execute(
                "UPDATE channel SET change_type='dead', handled=0, updated_at=? "
                "WHERE id=?",
                (now, cid),
            )
            offline_items.append({"url": u, "name": label})
            conn.execute(
                """INSERT INTO scan_item(run_id, channel_id, url, name, result)
                VALUES (?,?,?,?,?)""",
                (run_id, cid, u, label, "offline"),
            )

        # ---- 技术参数变化：标记为「变化-参数」，待人工决定保留/回滚/忽略 ----
        # 六项（分辨率/视频/帧率/动态范围/音频/声道）任一变化都记一条，
        # 旧值存 prev_resolution（分辨率）+ prev_meta（JSON，全部变化明细）。
        for tc in tech_changed:
            u = tc["url"]
            b = base.get(u) or {}
            cid, label = _row_id(conn, u, b, "res")
            if not cid:
                continue
            r = results[u]
            diffs = tc["diffs"]
            old_res = next((d["old"] for d in diffs if d["field"] == "resolution"), "")
            new_res = r.get("resolution") or ""
            meta = {
                d["field"]: {"old": d["old"], "new": d["new"]} for d in diffs
            }
            conn.execute(
                """UPDATE channel SET change_type='res', handled=0,
                   prev_resolution=?, prev_meta=?, resolution=?,
                   video_codec=COALESCE(?,video_codec),
                   audio_codec=COALESCE(?,audio_codec),
                   audio_channels=COALESCE(?,audio_channels),
                   frame_rate=COALESCE(?,frame_rate), hdr=COALESCE(?,hdr),
                   updated_at=? WHERE id=?""",
                (old_res, json.dumps(meta, ensure_ascii=False),
                 new_res, r.get("video"), r.get("audio"), r.get("channels"),
                 r.get("frame_rate"), r.get("hdr"), now, cid),
            )
            res_items.append({"url": u, "name": label,
                              "old": old_res, "new": new_res, "diffs": diffs})
            conn.execute(
                """INSERT INTO scan_item(run_id, channel_id, url, name, result,
                probed_resolution) VALUES (?,?,?,?,?,?)""",
                (run_id, cid, u, label, "res", new_res),
            )

        # 在线频道：刷新 last_online + 回填探测元数据（只更新 channel 表里已有的行）
        tech_changed_urls = {tc["url"] for tc in tech_changed}
        for u in sorted(online_urls):
            info = known.get(u)
            if not info:
                continue
            r = results[u]
            if u in tech_changed_urls:
                # 参数变化条目已在上面处理（保留 change_type，不重复覆盖）
                conn.execute(
                    "UPDATE channel SET last_online=?, abnormal=0, updated_at=? WHERE id=?",
                    (now, now, info["id"]),
                )
                continue
            conn.execute(
                """UPDATE channel SET last_online=?, abnormal=0,
                resolution=COALESCE(?,resolution), video_codec=COALESCE(?,video_codec),
                audio_codec=COALESCE(?,audio_codec), audio_channels=COALESCE(?,audio_channels),
                frame_rate=COALESCE(?,frame_rate), hdr=COALESCE(?,hdr),
                updated_at=? WHERE id=?""",
                (now, r["resolution"], r["video"], r["audio"], r["channels"],
                 r.get("frame_rate"), r.get("hdr"), now, info["id"]),
            )

        scanned = len(targets)
        online = len(online_urls)
        offline = len(offline_urls)
        new_count = len(new_urls)
        res_count = len(tech_changed)
        finished = _now()

        # 探测健康度：区分「网络/源确实不可达」与「探测环境异常」。
        # 若本次扫到了地址、却一条都没探测成功，视为探测环境异常，需提示用户。
        probe_ok = online
        probe_fail = scanned - online
        probe_env_error = ""
        st = selftest()
        if not st.get("ok"):
            probe_env_error = st.get("error") or "ffprobe 不可用"
        elif scanned > 0 and online == 0:
            probe_env_error = (
                "本次扫描未探测到任何可用频道。可能是网络不可达、"
                "或 rtp2httpd 单播地址/端口配置有误。"
            )
        probe_health = {
            "ok": not probe_env_error,
            "ffprobe": st.get("ffprobe"),
            "version": st.get("version"),
            "scanned": scanned,
            "online": probe_ok,
            "failed": probe_fail,
            "error": probe_env_error,
        }

        report_path = os.path.join(
            OUTPUT_DIR, f"扫描报告_{_dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        )
        report = {
            "run_id": run_id, "started_at": started, "finished_at": finished,
            "scanned": scanned, "online": online,
            "offline_count": offline, "new_count": new_count,
            "res_count": res_count,
            "baseline_total": baseline_total,
            # 比对基准：上一版**扫描清单**（不是在用清单）
            "baseline_version": base_version,
            "baseline_source": (f"扫描清单 v{base_version}" if base_version
                                else "扫描清单（未固化，用当前明细）"),
            "risk": risk,
            "probe_health": probe_health,
            "new": new_items, "offline": offline_items, "res": res_items,
        }
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)

        conn.execute(
            """UPDATE scan_run SET finished_at=?, scanned=?, online=?,
            offline=?, new_count=?, res_count=?, report_json=?, risk_level=? WHERE id=?""",
            (finished, scanned, online, offline, new_count, res_count, report_path,
             risk["level"], run_id),
        )

    # 同步扫描结果到「扫描清单」数据层（回填 视频/音频/声道/帧率/状态 + 基准版本追溯）
    _emit("同步扫描清单")
    try:
        from ..scanlist import apply_scan_results
        sync = apply_scan_results(results, scan_run_id=run_id)
        report["scanlist_sync"] = sync
    except Exception as e:  # noqa: BLE001
        report["scanlist_sync"] = {"error": str(e)}

    _emit("完成")
    return report
