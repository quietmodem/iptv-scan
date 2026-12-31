"""冒烟：本轮 5 项需求的针对性验证。

覆盖：
  1) 失效判定修复：基准快照 status 为空（xlsx 首次固化场景）时，
     本次探测过但失败的地址必须报「失效」（旧逻辑永远报 0 —— 用户反馈的 bug）
  2) 分辨率筛选：/api/channels?res=2160P 与 res=unknown 计数正确
  3) 全量扫描取消：run_scan(cancel_cb=...) 中途取消 → 报告 cancelled=True、
     scan_run 标记 discarded、**不产生**任何频道变化（半轮脏数据不入库）
  4) 健康扫描取消：/api/probe/start → /api/probe/stop → 任务标记 cancelled 且提前结束
  5) size 上限：size=5000 可用（导出列表依赖）
"""
import os
import sys
import json
import time
import shutil
import tempfile
import sqlite3
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="iptv_feat_")
SRC = os.path.join(TMP, "源数据")
shutil.copytree(os.path.join(ROOT, "源数据"), SRC)
DATA = os.path.join(TMP, "data")
os.makedirs(DATA, exist_ok=True)
with open(os.path.join(DATA, "config.json"), "w", encoding="utf-8") as f:
    json.dump({
        "scan_concurrency": "2", "scan_timeout": "8",
        "unicast_prefix": "http://127.0.0.1/rtp/", "scan_ports": "4056",
        "scan_cidr": "10.0.0.0/29",
        "probe_retries": "0", "probe_retry_delay": "0", "probe_throttle_ms": "0",
        "risk_change_ratio": "0.01", "risk_change_abs": "0",
    }, f, ensure_ascii=False)

os.environ.update({
    "IPTV_BASE_DIR": os.path.join(TMP, "base"),
    "IPTV_SOURCE_DIR": SRC,
    "IPTV_DATA_DIR": DATA,
    "IPTV_OUTPUT_DIR": os.path.join(TMP, "out"),
})

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app  # noqa: E402
from app.config import DB_PATH  # noqa: E402
import app.scan.scanner as S  # noqa: E402
import app.scan.health as H  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f" | {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


class FakeRes:
    def __init__(self, ok=True, res="1080P"):
        self.ok = ok
        self.resolution = res if ok else None
        self.width, self.height = 1920, 1080
        self.video_codec = "H264" if ok else None
        self.audio_codec = "AC3" if ok else None
        self.audio_channels = "5.1" if ok else None
        self.frame_rate = "25" if ok else None
        self.error = None if ok else "fake offline"
        self.audio_tracks = []
        self.audio_track_count = 0
        self.attempts, self.retried = 1, False


with TestClient(app) as c:
    # ================= 1) 失效判定修复 =================
    print("=== 1) 失效判定：基准 status 为空也能报出失效 ===")
    # 构造一版基准快照（status 全空 —— 模拟 xlsx 首次固化、从未扫描过的库）
    FAKE_IPS = ["10.0.0.1", "10.0.0.2", "10.0.0.3", "10.0.0.4"]
    U = {ip: S.build_url(ip, "http://127.0.0.1/rtp/", "4056") for ip in FAKE_IPS}
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute("UPDATE scan_list_baseline SET active=0")
        VBASE = conn.execute(
            "SELECT COALESCE(MAX(version),0)+1 FROM scan_list_baseline").fetchone()[0]
        conn.execute(
            """INSERT INTO scan_list_baseline
               (version, created_at, reason, source, total, active)
               VALUES (?,?,?,?,?,1)""",
            (VBASE, "2026-01-01 00:00:00", "冒烟基准(status空)", "scan", len(FAKE_IPS)))
        # 4 条基准明细，status 全为空字符串；u1/u2/u4 上版分辨率 1080P
        rows = [(VBASE, U["10.0.0.1"], "u1", "1080P", "", "2026-01-01 00:00:00"),
                (VBASE, U["10.0.0.2"], "u2", "1080P", "", "2026-01-01 00:00:00"),
                (VBASE, U["10.0.0.3"], "u3", "720P", "", "2026-01-01 00:00:00"),
                (VBASE, U["10.0.0.4"], "u4", "1080P", "", "2026-01-01 00:00:00")]
        conn.executemany(
            """INSERT OR REPLACE INTO scan_list_baseline_item
               (version, url, remark_name, resolution, status, created_at)
               VALUES (?,?,?,?,?,?)""", rows)
        # 已有扫描结果列要清掉（防止上一轮 smoke 残留）
        conn.execute("DELETE FROM channel WHERE source!='m3u'")

    # 本次探测：u1 在线 1080P（无变化）、u2 在线 720P（分辨率变化）、
    #           u3 失效（基准里但探不通）、u4 失效
    PROBE = {U["10.0.0.1"]: (True, "1080P"), U["10.0.0.2"]: (True, "720P"),
             U["10.0.0.3"]: (False, None), U["10.0.0.4"]: (False, None)}

    def fake_probe(url, timeout=8, **kw):
        ok, res = PROBE.get(url, (False, None))
        return FakeRes(ok, res or "1080P")

    S.probe = fake_probe
    S.selftest = lambda: {"ok": True, "ffprobe": "/fake", "version": "fake", "error": None}
    report = S.run_scan()
    check("失效 = 2（u3/u4，基准 status 为空也参与判定）",
          report["offline_count"] == 2, str(report["offline_count"]))
    check("分辨率变化 = 1（u2 1080P→720P）", report["res_count"] == 1,
          str(report["res_count"]))
    check("新增 = 0（全部在基准内）", report["new_count"] == 0,
          str(report["new_count"]))
    with sqlite3.connect(str(DB_PATH)) as conn:
        dead = [r[0] for r in conn.execute(
            "SELECT url FROM channel WHERE change_type='dead' AND handled=0").fetchall()]
        res_rows = [r[0] for r in conn.execute(
            "SELECT url FROM channel WHERE change_type='res' AND handled=0").fetchall()]
    check("dead 落到 channel 表", set(dead) == {U["10.0.0.3"], U["10.0.0.4"]}, str(dead))
    check("res 落到 channel 表", res_rows == [U["10.0.0.2"]], str(res_rows))

    # ================= 2) 分辨率筛选 =================
    print("=== 2) /api/channels?res= 分辨率筛选 ===")
    # 断言口径：API 计数必须与 channel 表实际数据一致（m3u 频道的 xlsx 基准
    # 分辨率本来就有分布，因此不硬编码期望值，而是与 SQL 对比）
    with sqlite3.connect(str(DB_PATH)) as conn:
        n1080 = conn.execute(
            "SELECT COUNT(*) FROM channel WHERE source='m3u' AND resolution='1080P'"
        ).fetchone()[0]
        n2160 = conn.execute(
            "SELECT COUNT(*) FROM channel WHERE source='m3u' AND resolution='2160P'"
        ).fetchone()[0]
    j1080 = c.get("/api/channels?m3u_only=1&res=1080P").json()
    j2160 = c.get("/api/channels?m3u_only=1&res=2160P").json()
    junk = c.get("/api/channels?m3u_only=1&res=unknown").json()
    check(f"res=1080P 命中 {n1080} 条（与 DB 一致）",
          j1080.get("total") == n1080, f"api={j1080.get('total')} db={n1080}")
    check(f"res=2160P 命中 {n2160} 条（与 DB 一致）",
          j2160.get("total") == n2160, f"api={j2160.get('total')} db={n2160}")
    check("res=unknown 可用（返回结构完整）", "total" in junk and "items" in junk,
          f"total={junk.get('total')}")
    check("全部=187（不受筛选影响）",
          c.get("/api/channels?m3u_only=1&size=1").json().get("total", 0) == 187,
          str(c.get("/api/channels?m3u_only=1&size=1").json().get("total")))

    # ================= 3) size 上限（导出依赖）=================
    print("=== 3) size=5000 可用 ===")
    j = c.get("/api/channels?m3u_only=1&size=5000").json()
    check("size=5000 返回 200 且结构完整", "items" in j and "total" in j,
          f"total={j.get('total')}")

    # ================= 4) 全量扫描取消 =================
    print("=== 4) run_scan 中途取消（cancel_cb）===")
    # 清掉上一轮的变化，避免干扰
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute("DELETE FROM channel WHERE change_type IS NOT NULL AND handled=0 "
                     "AND source!='m3u'")
        conn.execute("UPDATE channel SET change_type=NULL, handled=0 "
                     "WHERE change_type IS NOT NULL AND source='m3u'")
        conn.execute("DELETE FROM scan_item")
        conn.execute("DELETE FROM scan_run")
    # 慢探测：每个 0.3s；探测到第 2 个完成后取消
    SLOW_N = {"n": 0}

    def slow_probe(url, timeout=8, **kw):
        time.sleep(0.3)
        SLOW_N["n"] += 1
        return FakeRes(True)

    S.probe = slow_probe
    cancel_flag = {"on": False}

    def cancel_cb():
        return cancel_flag["on"]

    def canceller():
        # 0.7 秒后触发取消（此时约 2~4 个已完成）
        time.sleep(0.7)
        cancel_flag["on"] = True

    threading.Thread(target=canceller, daemon=True).start()
    rep = S.run_scan(cancel_cb=cancel_cb)
    check("报告标记 cancelled=True", rep.get("cancelled") is True, str(rep.get("cancelled")))
    check("取消时已探测数 < 总数", rep.get("scanned", 99) < 6,
          f"scanned={rep.get('scanned')}")
    check("取消轮无变化（new/offline/res 全 0）",
          rep.get("new_count") == 0 and rep.get("offline_count") == 0
          and rep.get("res_count") == 0,
          f"{rep.get('new_count')}/{rep.get('offline_count')}/{rep.get('res_count')}")
    with sqlite3.connect(str(DB_PATH)) as conn:
        disc = conn.execute("SELECT COALESCE(discarded,0) FROM scan_run "
                            "ORDER BY id DESC LIMIT 1").fetchone()[0]
        n_chg = conn.execute("SELECT COUNT(*) FROM channel WHERE change_type "
                             "IS NOT NULL AND handled=0").fetchone()[0]
    check("scan_run 标记 discarded=1", disc == 1, str(disc))
    check("取消轮不产生频道变化", n_chg == 0, f"变化={n_chg}")

    # ================= 5) 健康扫描取消（经 API）=================
    print("=== 5) /api/probe/stop 中途停止健康扫描 ===")
    H.probe = lambda u, timeout=8: (time.sleep(0.5), FakeRes(True))[1]
    with sqlite3.connect(str(DB_PATH)) as conn:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM channel WHERE source='m3u' LIMIT 8").fetchall()]
    r = c.post("/api/probe/start", json={"ids": ids})
    check("健康扫描启动 200", r.status_code == 200, r.text[:120])
    tid = r.json().get("task_id")
    time.sleep(1.2)   # 让它先探掉几个
    r2 = c.post("/api/probe/stop", json={"task_id": tid})
    check("停止接口 200", r2.status_code == 200, r2.text[:120])
    done = False
    st = {}
    for _ in range(30):
        time.sleep(0.3)
        st = c.get(f"/api/probe/status?task_id={tid}").json()
        if st.get("done") or st.get("error"):
            done = True
            break
    check("任务提前结束", done, str(st.get("error")))
    check("标记 cancelled=True", st.get("cancelled") is True, str(st.get("cancelled")))
    check("未探完全部（提前中断）", (st.get("finished") or 0) < len(ids),
          f"finished={st.get('finished')}/{len(ids)}")
    r3 = c.post("/api/probe/stop", json={"task_id": tid})
    check("已结束任务再停止返回 404", r3.status_code == 404, str(r3.status_code))

print("\n结果：" + ("全部通过" if not FAILS else f"失败 {len(FAILS)} 项 -> {FAILS}"))
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAILS else 0)
