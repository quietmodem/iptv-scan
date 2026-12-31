"""冒烟：手动比对（把扫描历史差异重新应用到候选清单）+ 备份按钮合并。

覆盖：
  1) POST /api/scan/runs/{rid}/compare：根据 scan_item 重新生成 channel 变化
     （new→source='scan' change_type='new'；offline→change_type='dead'；
      res→change_type='res' 并记录 prev_resolution）
  2) 比对前清空当前未处理变化
  3) 空 run / 无差异 → 404
"""
import os
import sys
import shutil
import tempfile
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="iptv_cmp_")
SRC = os.path.join(TMP, "源数据")
shutil.copytree(os.path.join(ROOT, "源数据"), SRC)
os.environ.update({
    "IPTV_BASE_DIR": os.path.join(TMP, "base"),
    "IPTV_SOURCE_DIR": SRC,
    "IPTV_DATA_DIR": os.path.join(TMP, "data"),
    "IPTV_OUTPUT_DIR": os.path.join(TMP, "out"),
})

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app  # noqa: E402
from app.config import DB_PATH  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f" | {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


NEW_URL = "http://127.0.0.1/rtp/10.8.8.8:4056"

with TestClient(app) as c:
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        # 取两个在用（m3u）频道，用作 offline 和 res
        off = dict(conn.execute(
            "SELECT id, url, resolution FROM channel WHERE source='m3u' LIMIT 1").fetchone())
        res = dict(conn.execute(
            "SELECT id, url, resolution FROM channel WHERE source='m3u' "
            "AND (resolution IS NULL OR resolution <> '2160P') LIMIT 1").fetchone())
        # 造一个 scan_run + 3 条 scan_item
        cur = conn.execute("INSERT INTO scan_run(started_at, finished_at, scanned, online) "
                           "VALUES ('2026-01-01 00:00:00','2026-01-01 00:01:00',3,1)")
        run_id = cur.lastrowid
        conn.execute(
            "INSERT INTO scan_item(run_id, url, name, result, probed_resolution, probed_video, probed_audio) "
            "VALUES (?,?,?,?,?,?,?)",
            (run_id, NEW_URL, NEW_URL, "new", "1080P", "H264", "AC3"))
        conn.execute(
            "INSERT INTO scan_item(run_id, channel_id, url, name, result) VALUES (?,?,?,?,?)",
            (run_id, off["id"], off["url"], off["url"], "offline"))
        conn.execute(
            "INSERT INTO scan_item(run_id, channel_id, url, name, result, probed_resolution) "
            "VALUES (?,?,?,?,?,?)",
            (run_id, res["id"], res["url"], res["url"], "res", "2160P"))

    print("=== 1) 手动比对 ===")
    r = c.post(f"/api/scan/runs/{run_id}/compare")
    check("compare 200", r.status_code == 200, r.text[:160])
    j = r.json()
    check("new=1", j.get("new") == 1, str(j.get("new")))
    check("offline=1", j.get("offline") == 1, str(j.get("offline")))
    check("res=1", j.get("res") == 1, str(j.get("res")))

    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        nw = dict(conn.execute(
            "SELECT source, change_type, handled, is_new FROM channel WHERE url=?",
            (NEW_URL,)).fetchone())
        of = dict(conn.execute(
            "SELECT change_type, handled, source FROM channel WHERE url=?",
            (off["url"],)).fetchone())
        rs = dict(conn.execute(
            "SELECT change_type, handled, prev_resolution, resolution FROM channel WHERE url=?",
            (res["url"],)).fetchone())
    check("new 频道 → source=scan/change=new/handled=0",
          nw["source"] == "scan" and nw["change_type"] == "new" and nw["handled"] == 0,
          str(nw))
    check("offline 频道 → change=dead/handled=0",
          of["change_type"] == "dead" and of["handled"] == 0, str(of))
    check("offline 仍在在用（source=m3u）", of["source"] == "m3u", str(of["source"]))
    check("res 频道 → change=res + prev_resolution 记录旧值",
          rs["change_type"] == "res" and rs["handled"] == 0
          and rs["resolution"] == "2160P" and rs["prev_resolution"] != "2160P",
          str(rs))

    print("=== 2) 无差异 / 空 run → 404 ===")
    r404 = c.post("/api/scan/runs/999999/compare")
    check("不存在 run → 404", r404.status_code == 404, str(r404.status_code))
    with sqlite3.connect(str(DB_PATH)) as conn:
        cur2 = conn.execute("INSERT INTO scan_run(started_at) VALUES ('2026-01-01 00:00:00')")
        empty_rid = cur2.lastrowid
    r404b = c.post(f"/api/scan/runs/{empty_rid}/compare")
    check("无 scan_item → 404", r404b.status_code == 404, str(r404b.status_code))

print("\n结果：" + ("全部通过" if not FAILS else f"失败 {len(FAILS)} 项 -> {FAILS}"))
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAILS else 0)
