"""冒烟：数据一致性（差异审计归集到候选清单 + 失效删除同步清理扫描清单）。

覆盖：
  1) 审计 audit_mismatch：source='m3u' 但不在 scan_list_channel 的频道（入库漏登记）
     会被标记 change_type='missing'，出现在候选清单（不静默补齐）。
  2) 补登记 /api/channels/{id}/reconcile：把缺失频道补进扫描清单、清差异标记，
     之后 total == included + excluded、included == source='m3u' 数（统计自洽）。
  3) 删除失效频道（DELETE /api/channels/{id}）→ channel 与 scan_list_channel 同步删除。
"""
import os
import sys
import shutil
import tempfile
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="iptv_consist_")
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


def _ins_channel(url, source, change_type=None, last_online="2026-01-01 00:00:00"):
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute(
            """INSERT INTO channel
               (norm_name, display_name, remark_name, tvg_id, tvg_name, group_title,
                resolution, video_codec, audio_codec, audio_channels, frame_rate,
                enabled, is_new, abnormal, change_type, handled, source, url,
                first_seen, last_online, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("测试频道", "测试频道-1080P-H264-AC3", "测试频道", "", "测试频道", "待分组",
             "1080P", "H264", "AC3", "5.1", "25",
             1, 0, 0, change_type, 0 if change_type else None, source, url,
             "2026-01-01 00:00:00", last_online, "2026-01-01 00:00:00",
             "2026-01-01 00:00:00"))
        return conn.execute("SELECT id FROM channel WHERE url=?", (url,)).fetchone()[0]


with TestClient(app) as c:
    print("=== 1) 审计：入库但漏扫描清单 → 标记 missing ===")
    GHOST_URL = "http://127.0.0.1/rtp/10.8.8.8:4056"
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute("DELETE FROM scan_list_channel WHERE url=?", (GHOST_URL,))
        conn.execute("DELETE FROM channel WHERE url=?", (GHOST_URL,))
    gid = _ins_channel(GHOST_URL, "m3u", None)

    from app.scanlist import audit_mismatch, stats  # noqa: E402
    res = audit_mismatch()
    check("audit_mismatch 标记 >= 1 条", res.get("marked", 0) >= 1, str(res))
    with sqlite3.connect(str(DB_PATH)) as conn:
        row = conn.execute(
            "SELECT change_type, handled FROM channel WHERE id=?", (gid,)).fetchone()
    check("标记为 change_type='missing'", row and row[0] == "missing", str(row))
    # 候选清单（change=1）应包含它
    cands = c.get("/api/channels?change=1&size=5000").json().get("items", [])
    check("出现在候选清单", any(it.get("url") == GHOST_URL for it in cands),
          "找到" if any(it.get("url") == GHOST_URL for it in cands) else "未找到")

    print("=== 2) 补登记 /reconcile → 补进扫描清单 + 清标记 + 统计自洽 ===")
    r = c.post(f"/api/channels/{gid}/reconcile")
    check("reconcile 200", r.status_code == 200, r.text[:160])
    with sqlite3.connect(str(DB_PATH)) as conn:
        sl = conn.execute(
            "SELECT url, in_m3u FROM scan_list_channel WHERE url=?", (GHOST_URL,)).fetchone()
        ch = conn.execute(
            "SELECT change_type FROM channel WHERE id=?", (gid,)).fetchone()
    check("已补进扫描清单（in_m3u=1）", sl is not None and sl[1] == 1, str(sl))
    check("差异标记已清除", ch and ch[0] is None, str(ch))

    st = stats()
    check("total == included + excluded",
          st["total"] == st["included"] + st["excluded"],
          f"total={st['total']} included={st['included']} excluded={st['excluded']}")
    with sqlite3.connect(str(DB_PATH)) as conn:
        live_count = conn.execute(
            "SELECT COUNT(*) FROM channel WHERE source='m3u'").fetchone()[0]
    check("included == source='m3u' 数（入库频道数）",
          st["included"] == live_count,
          f"included={st['included']} live={live_count}")

    print("=== 3) 删除失效频道 → 同步清理扫描清单 ===")
    DEAD_URL = "http://127.0.0.1/rtp/10.8.8.7:4056"
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute("DELETE FROM scan_list_channel WHERE url=?", (DEAD_URL,))
        conn.execute("DELETE FROM channel WHERE url=?", (DEAD_URL,))
    dead_id = _ins_channel(DEAD_URL, "m3u", "dead")
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute(
            """INSERT INTO scan_list_channel
               (url, remark_name, status, in_m3u, baseline_version, created_at, updated_at)
               VALUES (?,?,?,1,0,?,?)""",
            (DEAD_URL, "失效频道", "offline",
             "2026-01-01 00:00:00", "2026-01-01 00:00:00"))
        sl_before = conn.execute(
            "SELECT COUNT(*) FROM scan_list_channel WHERE url=?", (DEAD_URL,)).fetchone()[0]
    check("删除前扫描清单含该失效频道", sl_before == 1, str(sl_before))

    r = c.delete(f"/api/channels/{dead_id}")
    check("delete 200", r.status_code == 200, r.text[:160])
    with sqlite3.connect(str(DB_PATH)) as conn:
        ch = conn.execute(
            "SELECT COUNT(*) FROM channel WHERE id=?", (dead_id,)).fetchone()[0]
        sl = conn.execute(
            "SELECT COUNT(*) FROM scan_list_channel WHERE url=?", (DEAD_URL,)).fetchone()[0]
    check("channel（入库）已删", ch == 0, str(ch))
    check("scan_list_channel（未入库）已同步删", sl == 0, str(sl))

print("\n结果：" + ("全部通过" if not FAILS else f"失败 {len(FAILS)} 项 -> {FAILS}"))
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAILS else 0)
