"""冒烟：删除语义（退库 vs 彻底删除 vs 未入库仅失效可删）。

覆盖：
  1) 入库频道删除（change_type=NULL）→ 退库：删 channel、保留 scan_list（in_m3u=0），
     频道出现在「未入库清单」，仍在「全量频道」。
  2) 候选清单失效删除（change_type='dead'）→ 彻底删除：channel 与 scan_list 同步移除。
  3) 未入库清单删除校验：有效（online）频道拒绝删除（400），失效（offline）可删（200）。
"""
import os
import sys
import shutil
import tempfile
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="iptv_delete_")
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


def ins_channel(url, source="m3u", change_type=None):
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute(
            """INSERT INTO channel
               (norm_name, display_name, remark_name, tvg_id, tvg_name, group_title,
                resolution, video_codec, audio_codec, audio_channels, frame_rate,
                enabled, is_new, abnormal, change_type, handled, source, url,
                first_seen, last_online, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("测试", "测试-1080P", "测试", "", "测试", "待分组",
             "1080P", "H264", "AC3", "5.1", "25",
             1, 0, 0, change_type, 0 if change_type else None, source, url,
             "2026-01-01 00:00:00", "2026-01-01 00:00:00",
             "2026-01-01 00:00:00", "2026-01-01 00:00:00"))
        return conn.execute("SELECT id FROM channel WHERE url=?", (url,)).fetchone()[0]


with TestClient(app) as c:
    print("=== 1) 入库频道删除 → 退库（迁移到未入库） ===")
    U1 = "http://127.0.0.1/rtp/10.7.7.7:4056"
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute("DELETE FROM channel WHERE url=?", (U1,))
        conn.execute("DELETE FROM scan_list_channel WHERE url=?", (U1,))
    cid1 = ins_channel(U1, "m3u", None)
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute(
            """INSERT INTO scan_list_channel
               (url, remark_name, status, in_m3u, baseline_version, created_at, updated_at)
               VALUES (?,?,?,1,0,?,?)""",
            (U1, "测试", "online", "2026-01-01 00:00:00", "2026-01-01 00:00:00"))
    r = c.delete(f"/api/channels/{cid1}")
    check("退库 delete 200", r.status_code == 200, r.text[:160])
    check("返回 unlisted=true（退库）", r.json().get("unlisted") is True, str(r.json()))
    with sqlite3.connect(str(DB_PATH)) as conn:
        ch = conn.execute("SELECT COUNT(*) FROM channel WHERE url=?", (U1,)).fetchone()[0]
        sl = conn.execute(
            "SELECT in_m3u FROM scan_list_channel WHERE url=?", (U1,)).fetchone()
    check("channel（在用）已删", ch == 0, str(ch))
    check("scan_list 保留且 in_m3u=0（未入库）", sl is not None and sl[0] == 0, str(sl))
    items = c.get("/api/benchmark-scan?size=5000").json().get("items", [])
    check("出现在未入库清单", any(it.get("url") == U1 for it in items),
          "在" if any(it.get("url") == U1 for it in items) else "不在")

    print("=== 2) 候选清单失效删除 → 彻底删除 ===")
    U2 = "http://127.0.0.1/rtp/10.7.7.6:4056"
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute("DELETE FROM channel WHERE url=?", (U2,))
        conn.execute("DELETE FROM scan_list_channel WHERE url=?", (U2,))
    cid2 = ins_channel(U2, "m3u", "dead")
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute(
            """INSERT INTO scan_list_channel
               (url, remark_name, status, in_m3u, baseline_version, created_at, updated_at)
               VALUES (?,?,?,1,0,?,?)""",
            (U2, "失效", "offline", "2026-01-01 00:00:00", "2026-01-01 00:00:00"))
    r = c.delete(f"/api/channels/{cid2}")
    check("彻底删除 200", r.status_code == 200, r.text[:160])
    check("返回 unlisted=false（彻底删除）", r.json().get("unlisted") is False, str(r.json()))
    with sqlite3.connect(str(DB_PATH)) as conn:
        ch = conn.execute("SELECT COUNT(*) FROM channel WHERE url=?", (U2,)).fetchone()[0]
        sl = conn.execute("SELECT COUNT(*) FROM scan_list_channel WHERE url=?", (U2,)).fetchone()[0]
    check("channel 已删", ch == 0, str(ch))
    check("scan_list 已同步删", sl == 0, str(sl))

    print("=== 3) 未入库清单删除校验（仅失效可删） ===")
    U3 = "http://127.0.0.1/rtp/10.7.7.5:4056"   # 有效（online）
    U4 = "http://127.0.0.1/rtp/10.7.7.4:4056"   # 失效（offline）
    with sqlite3.connect(str(DB_PATH)) as conn:
        for u, st in ((U3, "online"), (U4, "offline")):
            conn.execute("DELETE FROM scan_list_channel WHERE url=?", (u,))
            conn.execute(
                """INSERT INTO scan_list_channel
                   (url, remark_name, status, in_m3u, baseline_version, created_at, updated_at)
                   VALUES (?,?,?,0,0,?,?)""",
                (u, st, st, "2026-01-01 00:00:00", "2026-01-01 00:00:00"))
    r = c.post("/api/scan-list/delete", json={"urls": [U3]})
    check("有效频道删除被拒（400）", r.status_code == 400, f"{r.status_code}: {r.text[:120]}")
    r = c.post("/api/scan-list/delete", json={"urls": [U4]})
    check("失效频道删除成功（200）", r.status_code == 200, r.text[:160])
    with sqlite3.connect(str(DB_PATH)) as conn:
        gone = conn.execute("SELECT COUNT(*) FROM scan_list_channel WHERE url=?", (U4,)).fetchone()[0]
    check("失效频道记录已删", gone == 0, str(gone))

print("\n结果：" + ("全部通过" if not FAILS else f"失败 {len(FAILS)} 项 -> {FAILS}"))
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAILS else 0)
