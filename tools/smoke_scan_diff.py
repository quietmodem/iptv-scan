"""冒烟：扫描变化比对基准 + 加入清单编辑 + 扫描进度 + 探测重试。

覆盖（对应本轮 4 项需求）：
  1) 扫描变化（新增/失效/分辨率变化）**相对上一版扫描清单快照**计算，
     而不是相对在用清单（未入库频道的失效与分辨率变化也要能报出来）
  2) 「加入清单」可携带编辑字段：名称同步 tvg-id/tvg-name、显示名自动拼装、分组生效
  3) run_scan 的 progress_cb 实时上报 done/total/online 与各阶段
  4) prober 失败重试：前 N-1 次失败、第 N 次成功 → 结果 ok 且 attempts=N
"""
import os
import sys
import json
import tempfile
import shutil
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="iptv_diff_")
SRC = os.path.join(TMP, "源数据")
shutil.copytree(os.path.join(ROOT, "源数据"), SRC)
DATA = os.path.join(TMP, "data")
os.makedirs(DATA, exist_ok=True)
# 固定扫描参数，避免依赖真实网段
with open(os.path.join(DATA, "config.json"), "w", encoding="utf-8") as f:
    json.dump({
        "scan_concurrency": "2", "scan_timeout": "8",
        "unicast_prefix": "http://127.0.0.1/rtp/", "scan_ports": "4056",
        "scan_cidr": "10.0.0.0/30",
        "probe_retries": "2", "probe_retry_delay": "0",
    }, f, ensure_ascii=False)

os.environ.update({
    "IPTV_BASE_DIR": os.path.join(TMP, "base"),
    "IPTV_SOURCE_DIR": SRC,
    "IPTV_DATA_DIR": DATA,
    "IPTV_OUTPUT_DIR": os.path.join(TMP, "out"),
    "IPTV_BACKUP_DIR": os.path.join(TMP, "bk"),
    "IPTV_BASELINE_DIR": os.path.join(TMP, "bl"),
})

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app  # noqa: E402
from app.config import DB_PATH  # noqa: E402
import app.scan.scanner as S  # noqa: E402
import app.scan.prober as P  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f" | {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


IPS = ["10.0.0.1", "10.0.0.2", "10.0.0.3", "10.0.0.4"]
U = {ip: S.build_url(ip, "http://127.0.0.1/rtp/", "4056") for ip in IPS}
# 基准快照（上一版扫描清单 v1）：
#   u1 上版在线 1080P → 本次在线 1080P  → 无变化
#   u2 上版在线 720P  → 本次在线 1080P  → 分辨率变化
#   u3 上版在线 1080P → 本次离线        → 失效
#   u4 不在基准      → 本次在线 720P   → 新增
BASE = {
    U["10.0.0.1"]: ("u1", "1080P", "online"),
    U["10.0.0.2"]: ("u2", "720P", "online"),
    U["10.0.0.3"]: ("u3", "1080P", "online"),
}
PROBE = {
    U["10.0.0.1"]: (True, "1080P"),
    U["10.0.0.2"]: (True, "1080P"),
    U["10.0.0.3"]: (False, None),
    U["10.0.0.4"]: (True, "720P"),
}


class FakeRes:
    def __init__(self, ok, res):
        self.ok = ok
        self.resolution = res
        self.width, self.height = 1920, 1080
        self.video_codec = "H264" if ok else None
        self.audio_codec = "AC3" if ok else None
        self.audio_channels = "5.1" if ok else None
        self.frame_rate = "25" if ok else None
        self.error = None if ok else "fake offline"
        self.audio_tracks = ([{"codec": "AC3", "channels": "5.1",
                               "channel_count": 6, "score": 66}] if ok else [])
        self.audio_track_count = len(self.audio_tracks)
        self.attempts, self.retried = 1, False


def fake_probe(url, timeout=8, **kw):
    ok, res = PROBE.get(url, (False, None))
    return FakeRes(ok, res)


with TestClient(app) as c:
    # ---- 造一版基准快照（直接写库，模拟「上一版扫描清单」）----
    # 注意：lifespan 已完成首次导入并自动固化出 v1（274 条 xlsx 明细），
    # 这里必须**新起一个版本**并置为 active，否则会和 v1 混在一起。
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute("UPDATE scan_list_baseline SET active=0")
        VBASE = conn.execute(
            "SELECT COALESCE(MAX(version),0)+1 FROM scan_list_baseline").fetchone()[0]
        conn.execute(
            """INSERT INTO scan_list_baseline
               (version, created_at, reason, source, total, included, excluded, active)
               VALUES (?,?,?,?,?,?,?,1)""",
            (VBASE, "2026-01-01 00:00:00", "冒烟基准", "scan",
             len(BASE), 0, len(BASE)))
        conn.executemany(
            """INSERT OR REPLACE INTO scan_list_baseline_item
               (version, url, remark_name, resolution, status, created_at)
               VALUES (?,?,?,?,?,?)""",
            [(VBASE, u, nm, rs, st, "2026-01-01 00:00:00")
             for u, (nm, rs, st) in BASE.items()])

    print("=== 1) 比对基准 = 上一版扫描清单快照 ===")
    snap = S._baseline_snapshot()
    check("读到基准快照 %d 条" % len(BASE), len(snap) == len(BASE), str(len(snap)))
    check("快照含 u1/u2/u3", set(snap) == set(BASE), str(sorted(snap)))
    check("快照版本 = 新起版本", S._baseline_version() == VBASE,
          f"{S._baseline_version()} vs {VBASE}")

    # ---- 跑一轮扫描（可控目标 + 假探测 + 进度回调）----
    S._iter_urls = lambda targets: [U[ip] for ip in IPS]
    S.probe = fake_probe
    progress = []
    report = S.run_scan(progress_cb=lambda d, t, o, ph: progress.append(
        {"done": d, "total": t, "online": o, "phase": ph}))

    check("新增 = 1（u4 不在基准里）", report["new_count"] == 1,
          str(report["new_count"]))
    check("失效 = 1（u3 上版在线、本次离线）", report["offline_count"] == 1,
          str(report["offline_count"]))
    check("分辨率变化 = 1（u2 720P→1080P）", report["res_count"] == 1,
          str(report["res_count"]))
    check("报告标注了基准版本", report.get("baseline_version") == VBASE,
          f"{report.get('baseline_version')}/{report.get('baseline_source')}")

    print("=== 2) 变化清单落到 channel 表（含未入库频道）===")
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            "SELECT url, change_type, source, prev_resolution, resolution "
            "FROM channel WHERE change_type IS NOT NULL AND handled=0")]
    by = {r["url"]: r for r in rows}
    check("共 3 条变化", len(rows) == 3, str([(r["url"], r["change_type"]) for r in rows]))
    check("u4 标为 new", (by.get(U["10.0.0.4"]) or {}).get("change_type") == "new",
          str((by.get(U["10.0.0.4"]) or {}).get("change_type")))
    check("u3 标为 dead", (by.get(U["10.0.0.3"]) or {}).get("change_type") == "dead",
          str((by.get(U["10.0.0.3"]) or {}).get("change_type")))
    r2 = by.get(U["10.0.0.2"]) or {}
    check("u2 标为 res 且记录旧分辨率",
          r2.get("change_type") == "res" and r2.get("prev_resolution") == "720P",
          f"{r2.get('change_type')}/{r2.get('prev_resolution')}")
    check("未入库频道也被建出来（source=scan）",
          all((by.get(u) or {}).get("source") == "scan" for u in
              (U["10.0.0.2"], U["10.0.0.3"], U["10.0.0.4"])),
          str([(by.get(u) or {}).get("source") for u in
               (U["10.0.0.2"], U["10.0.0.3"], U["10.0.0.4"])]))

    print("=== 3) 扫描实时进度回调 ===")
    check("有进度回调", len(progress) > 0, str(len(progress)))
    phases = [p["phase"] for p in progress]
    for ph in ("准备", "探测", "比对写库", "同步扫描清单", "完成"):
        check(f"阶段含「{ph}」", ph in phases, str(sorted(set(phases))))
    dones = [p["done"] for p in progress if p["phase"] == "探测"]
    check("探测阶段 done 递增到 total", dones == list(range(1, len(IPS) + 1)) or
          (len(dones) == len(IPS) and dones[-1] == len(IPS)), str(dones))
    check("结束阶段 done=total", progress[-1]["done"] == len(IPS)
          and progress[-1]["phase"] == "完成", str(progress[-1]))

    print("=== 4) 加入清单：带编辑字段 ===")
    new_id = (by.get(U["10.0.0.4"]) or {}).get("id")
    if not new_id:
        with sqlite3.connect(str(DB_PATH)) as conn:
            new_id = conn.execute(
                "SELECT id FROM channel WHERE url=?", (U["10.0.0.4"],)).fetchone()[0]
    r = c.post(f"/api/channels/{new_id}/enable",
               json={"remark_name": "测试频道", "group_title": "测试分组"})
    check("纳入 200", r.status_code == 200, r.text[:160])
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        d = dict(conn.execute(
            "SELECT remark_name, display_name, tvg_id, tvg_name, group_title, "
            "source, enabled, change_type FROM channel WHERE id=?", (new_id,)).fetchone())
    check("名称已写入", d["remark_name"] == "测试频道", str(d["remark_name"]))
    check("tvg-id 同步为名称", d["tvg_id"] == "测试频道", str(d["tvg_id"]))
    check("tvg-name 同步为名称", d["tvg_name"] == "测试频道", str(d["tvg_name"]))
    check("分组已写入", d["group_title"] == "测试分组", str(d["group_title"]))
    check("显示名自动拼装", (d["display_name"] or "").startswith("测试频道-720P"),
          str(d["display_name"]))
    check("转入在用清单", d["source"] == "m3u" and d["enabled"] == 1,
          f"{d['source']}/{d['enabled']}")

    print("=== 5) 探测重试：前 2 次失败、第 3 次成功 ===")
    calls = {"n": 0}

    def flaky(url, timeout=8, probesize=None, analyzeduration=None):
        calls["n"] += 1
        if calls["n"] < 3:
            return P.ProbeResult(ok=False, error="flaky")
        return FakeRes(True, "1080P")

    orig_once = P.probe_once
    P.probe_once = flaky
    try:
        res = P.probe("http://127.0.0.1/rtp/x:4056", timeout=8,
                      retries=2, retry_delay=0)
    finally:
        P.probe_once = orig_once
    check("重试后最终成功", res.ok is True, str(res.error))
    check("尝试次数 = 3", getattr(res, "attempts", 0) == 3, str(getattr(res, "attempts", 0)))
    check("标记 retried", getattr(res, "retried", False) is True)
    check("确实调用了 3 次", calls["n"] == 3, str(calls["n"]))

    print("=== 6) 全失败时返回失败且不崩溃 ===")
    orig_once2 = P.probe_once
    P.probe_once = lambda *a, **k: P.ProbeResult(ok=False, error="always down")
    try:
        res2 = P.probe("http://127.0.0.1/rtp/y:4056", timeout=8,
                       retries=1, retry_delay=0)
    finally:
        P.probe_once = orig_once2
    check("仍返回 ok=False", res2.ok is False, str(res2.error))
    check("尝试次数 = 2", getattr(res2, "attempts", 0) == 2,
          str(getattr(res2, "attempts", 0)))

    print("=== 7) 六项技术参数变化（非分辨率）比对 ===")
    # 验证：视频编码 / 动态范围 / 帧率 / 声道 任一变化（分辨率不变）也能检出，
    # 并写入 prev_meta 供前端展示 + 支持回滚。
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute("DELETE FROM scan_list_baseline_item")
        conn.execute("UPDATE scan_list_baseline SET active=0")
        VB2 = conn.execute(
            "SELECT COALESCE(MAX(version),0)+1 FROM scan_list_baseline").fetchone()[0]
        conn.execute(
            """INSERT INTO scan_list_baseline
               (version, created_at, reason, source, total, included, excluded, active)
               VALUES (?,?,?,?,?,?,?,1)""",
            (VB2, "2026-01-01 00:00:00", "技术参数基准", "scan", 2, 0, 2))
        conn.executemany(
            """INSERT OR REPLACE INTO scan_list_baseline_item
               (version, url, remark_name, resolution, video_codec, frame_rate,
                hdr, audio_codec, audio_channels, status, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            [(VB2, U["10.0.0.1"], "u1", "2160P", "HEVC", "50", "HLG", "AC3", "5.1",
              "online", "2026-01-01 00:00:00"),
             (VB2, U["10.0.0.2"], "u2", "1080P", "H264", "25", "SDR", "MP2", "2.0",
              "online", "2026-01-01 00:00:00")])

    class TechRes:
        def __init__(self, ok, res, video, fr, hdr, audio, ch):
            self.ok = ok; self.resolution = res; self.video_codec = video
            self.frame_rate = fr; self.hdr = hdr; self.audio_codec = audio
            self.audio_channels = ch; self.audio_tracks = []; self.error = None
            self.attempts = 1; self.retried = False

    # u1：视频 HEVC→H264、动态范围 HLG→SDR（分辨率不变）
    # u2：无变化
    TECH_PROBE = {
        U["10.0.0.1"]: TechRes(True, "2160P", "H264", "50", "SDR", "AC3", "5.1"),
        U["10.0.0.2"]: TechRes(True, "1080P", "H264", "25", "SDR", "MP2", "2.0"),
    }
    S._iter_urls = lambda targets: [U["10.0.0.1"], U["10.0.0.2"]]
    S.probe = lambda url, timeout=8, **kw: TECH_PROBE.get(
        url, TechRes(False, None, None, None, None, None, None))
    trep = S.run_scan()
    check("参数变化 = 1（分辨率不变，仅视频/动态范围变）", trep["res_count"] == 1,
          str(trep["res_count"]))
    tdiff = (trep["res"][0].get("diffs") or []) if trep["res"] else []
    tfields = [d["field"] for d in tdiff]
    check("检出 video_codec 变化", "video_codec" in tfields, str(tfields))
    check("检出 hdr 变化", "hdr" in tfields, str(tfields))
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        tr = dict(conn.execute(
            "SELECT url, change_type, prev_resolution, prev_meta, resolution, "
            "video_codec, hdr FROM channel WHERE url=?",
            (U["10.0.0.1"],)).fetchone())
    check("res 记录落到 channel（prev_meta 非空）",
          tr["change_type"] == "res" and bool(tr["prev_meta"]),
          f"{tr['change_type']}/{tr['prev_meta']}")
    check("prev_meta 含 video/hdr 旧值",
          '"video_codec"' in (tr["prev_meta"] or "") and '"hdr"' in (tr["prev_meta"] or ""),
          tr["prev_meta"])

print("\n结果：" + ("全部通过" if not FAILS else f"失败 {len(FAILS)} 项 -> {FAILS}"))
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAILS else 0)
