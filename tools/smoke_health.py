"""冒烟：健康扫描（单频道 / 多选 / 本页全选）。

覆盖：
  1) 提交任务 → 轮询 → 完成，结构正确
  2) 假探测成功时：resolution/video/audio/channels/frame_rate 被回填，
     last_online 更新、abnormal 归零，changed 字段列出变化项
  3) 扫描清单（候选频道，按 url）也能被回填 status='online'
  4) 探测失败时：abnormal=1，且**不抹掉**原有技术参数
  5) 空入参返回 400；未知 task_id 返回可读错误
  6) 不产生 change_type、不触发固化（健康扫描不得污染「频道变化」）
"""
import os
import sys
import json
import tempfile
import shutil
import time
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="iptv_health_")
SRC = os.path.join(TMP, "源数据")
shutil.copytree(os.path.join(ROOT, "源数据"), SRC)
os.environ.update({
    "IPTV_BASE_DIR": os.path.join(TMP, "base"),
    "IPTV_SOURCE_DIR": SRC,
    "IPTV_DATA_DIR": os.path.join(TMP, "data"),
    "IPTV_OUTPUT_DIR": os.path.join(TMP, "out"),
    "IPTV_BACKUP_DIR": os.path.join(TMP, "bk"),
    "IPTV_BASELINE_DIR": os.path.join(TMP, "bl"),
})

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app  # noqa: E402
from app.config import DB_PATH  # noqa: E402
import app.scan.health as H  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f" | {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


def wait_done(c, tid, limit=60):
    for _ in range(limit):
        r = c.get(f"/api/probe/status?task_id={tid}")
        j = r.json()
        if j.get("done") or j.get("error"):
            return j
        time.sleep(0.3)
    return c.get(f"/api/probe/status?task_id={tid}").json()


class FakeRes:
    def __init__(self, ok=True, tracks=None):
        self.ok = ok
        self.resolution = "1080P"
        self.width, self.height = 1920, 1080
        self.video_codec = "H264"
        self.frame_rate = "25"
        self.hdr = None          # 动态范围（FakeRes 模拟 ProbeResult，缺此字段会触发回填异常）
        self.error = None if ok else "fake offline"
        self.audio_tracks = tracks if tracks is not None else []
        self.audio_track_count = len(self.audio_tracks)
        # 给了多音轨时，主字段按 prober 的规则取**最优轨**（与真实实现保持一致）
        _best = max(self.audio_tracks,
                    key=lambda t: t.get("score", 0), default=None) if self.audio_tracks else None
        self.audio_codec = (_best or {}).get("codec") or "MP2"
        self.audio_channels = (_best or {}).get("channels") or "2.0"


print("=== 0) prober 多音轨解析：AC3 5.1 + MP2 2.0 应取 AC3 5.1 ===")
# 走**真实解析路径**：只伪造 ffprobe 的 stdout JSON，不改 prober 逻辑。
# 故意把 MP2 放在第一条（旧实现只取第一条 → 会误报成 MP2）。
_FAKE_FFPROBE_JSON = {
    "streams": [
        {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
         "avg_frame_rate": "25/1"},
        {"codec_type": "audio", "codec_name": "mp2", "channels": 2,
         "tags": {"language": "und"}},
        {"codec_type": "audio", "codec_name": "ac3", "channels": 6,
         "tags": {"language": "zho"}},
    ]
}


class _FakeProc:
    returncode = 0
    stdout = json.dumps(_FAKE_FFPROBE_JSON).encode("utf-8")
    stderr = b""


import app.scan.prober as P  # noqa: E402

_orig_run = P.subprocess.run
P.subprocess.run = lambda *a, **k: _FakeProc()
try:
    pr = P.probe("http://fake/1")
finally:
    P.subprocess.run = _orig_run

check("探测成功", pr.ok is True, str(pr.error))
check("音轨数 = 2", pr.audio_track_count == 2, f"count={pr.audio_track_count}")
check("取最优轨 = AC3（而非第一条 MP2）", pr.audio_codec == "AC3", str(pr.audio_codec))
check("声道 = 5.1", pr.audio_channels == "5.1", str(pr.audio_channels))
_codes = sorted((t.get("codec") or "") for t in pr.audio_tracks)
check("明细保留两条音轨", _codes == ["AC3", "MP2"], str(_codes))
check("优选打分正确（AC3 6ch > MP2 2ch）",
      P._audio_score("AC3", 6) > P._audio_score("MP2", 2),
      f"AC3={P._audio_score('AC3', 6)} MP2={P._audio_score('MP2', 2)}")


with TestClient(app) as c:
    # 取两个在用频道 + 一个扫描清单候选地址
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            "SELECT id, url, resolution FROM channel WHERE source='m3u' LIMIT 2")]
        cand = conn.execute(
            "SELECT url FROM scan_list_channel WHERE in_m3u=0 LIMIT 1").fetchone()
    ids = [r["id"] for r in rows]
    url_ok = cand["url"] if cand else rows[0]["url"]
    print(f"样本：ids={ids}  候选url={url_ok}")

    print("=== 1) 假探测成功：回填技术参数 ===")
    H.probe = lambda u, timeout=8: FakeRes(True)
    r = c.post("/api/probe/start", json={"ids": ids, "urls": [url_ok]})
    check("启动 200", r.status_code == 200, r.text[:160])
    tid = r.json().get("task_id")
    check("返回 task_id", bool(tid), str(tid))
    j = wait_done(c, tid)
    check("任务完成", j.get("done") is True, str(j.get("error")))
    check("3 个全部在线", j.get("online") == 3, f"online={j.get('online')}")
    check("items 有 3 条", len(j.get("items") or []) == 3, str(len(j.get('items') or [])))

    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        for i in ids:
            d = dict(conn.execute(
                "SELECT resolution, video_codec, audio_codec, audio_channels, "
                "frame_rate, abnormal, last_online FROM channel WHERE id=?", (i,)).fetchone())
            check(f"channel#{i} 分辨率回填", d["resolution"] == "1080P", str(d["resolution"]))
            check(f"channel#{i} 视频/音频/声道/帧率回填",
                  d["video_codec"] == "H264" and d["audio_codec"] == "MP2"
                  and d["audio_channels"] == "2.0" and d["frame_rate"] == "25",
                  f"{d['video_codec']}/{d['audio_codec']}/{d['audio_channels']}/{d['frame_rate']}")
            check(f"channel#{i} abnormal=0 且有 last_online",
                  d["abnormal"] == 0 and bool(d["last_online"]),
                  f"abnormal={d['abnormal']} last_online={d['last_online']}")
        sc = dict(conn.execute(
            "SELECT status, resolution, video_codec FROM scan_list_channel WHERE url=?",
            (url_ok,)).fetchone())
        check("扫描清单 status='online'", sc["status"] == "online", str(sc["status"]))
        check("扫描清单参数回填",
              sc["resolution"] == "1080P" and sc["video_codec"] == "H264",
              f"{sc['resolution']}/{sc['video_codec']}")

    print("=== 1b) 多音轨（AC3 5.1 + MP2 2.0）落库：主字段取最优 + 明细存 JSON ===")
    _TRACKS = [
        {"codec": "MP2", "channels": "2.0", "channel_count": 2,
         "language": "und", "score": 22},
        {"codec": "AC3", "channels": "5.1", "channel_count": 6,
         "language": "zho", "score": 66},
    ]
    H.probe = lambda u, timeout=8: FakeRes(True, tracks=_TRACKS)
    r = c.post("/api/probe/start", json={"ids": [ids[0]]})
    j = wait_done(c, r.json()["task_id"])
    check("多音轨任务完成", j.get("done") is True, str(j.get("error")))
    check("接口回传 audio_tracks",
          len((j.get("items") or [{}])[0].get("audio_tracks") or []) == 2,
          json.dumps((j.get("items") or [{}])[0].get("audio_tracks"), ensure_ascii=False))
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        d = dict(conn.execute(
            "SELECT audio_codec, audio_channels, audio_tracks FROM channel WHERE id=?",
            (ids[0],)).fetchone())
    check("主音频字段 = AC3", d["audio_codec"] == "AC3", str(d["audio_codec"]))
    check("主声道字段 = 5.1", d["audio_channels"] == "5.1", str(d["audio_channels"]))
    try:
        _saved = json.loads(d["audio_tracks"] or "[]")
    except Exception:
        _saved = []
    check("audio_tracks 落库 2 条", len(_saved) == 2, str(d["audio_tracks"])[:120])
    check("落库明细含 AC3 5.1",
          any((t.get("codec") == "AC3" and t.get("channels") == "5.1") for t in _saved),
          str(_saved))
    print("=== 1c) 多音轨保护：本次只探到 1 轨，不得把 AC3 5.1 降级成 MP2 ===")
    # 库里此刻已是 2 轨（AC3 5.1 为主）；本次探测只返回 1 条 MP2 2.0
    H.probe = lambda u, timeout=8: FakeRes(True, tracks=[
        {"codec": "MP2", "channels": "2.0", "channel_count": 2,
         "language": "und", "score": 22}])
    r = c.post("/api/probe/start", json={"ids": [ids[0]]})
    j = wait_done(c, r.json()["task_id"])
    check("保护任务完成", j.get("done") is True, str(j.get("error")))
    it0 = (j.get("items") or [{}])[0]
    check("回显标记 audio_protected=True", it0.get("audio_protected") is True,
          str(it0.get("audio_protected")))
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        d = dict(conn.execute(
            "SELECT audio_codec, audio_channels, audio_tracks FROM channel WHERE id=?",
            (ids[0],)).fetchone())
    check("主音频仍是 AC3（未被降级）", d["audio_codec"] == "AC3", str(d["audio_codec"]))
    check("声道仍是 5.1（未被降级）", d["audio_channels"] == "5.1", str(d["audio_channels"]))
    check("音轨明细仍是 2 条", len(json.loads(d["audio_tracks"] or "[]")) == 2,
          str(d["audio_tracks"])[:120])

    print("=== 2) 探测失败：标异常但保留原参数 ===")
    H.probe = lambda u, timeout=8: FakeRes(False)
    r = c.post("/api/probe/start", json={"ids": [ids[0]]})
    j = wait_done(c, r.json()["task_id"])
    check("失败任务完成", j.get("done") is True)
    check("offline=1", j.get("offline") == 1, str(j.get("offline")))
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        d = dict(conn.execute(
            "SELECT abnormal, resolution, video_codec FROM channel WHERE id=?",
            (ids[0],)).fetchone())
        check("abnormal=1", d["abnormal"] == 1, str(d["abnormal"]))
        check("原技术参数未被抹掉",
              d["resolution"] == "1080P" and d["video_codec"] == "H264",
              f"{d['resolution']}/{d['video_codec']}")

    print("=== 3) 不得污染「频道变化」/ 不得固化 ===")
    with sqlite3.connect(str(DB_PATH)) as conn:
        n_chg = conn.execute(
            "SELECT COUNT(*) c FROM channel WHERE change_type IS NOT NULL").fetchone()[0]
        n_ab = conn.execute(
            "SELECT COUNT(*) c FROM channel WHERE abnormal=1").fetchone()[0]
    check("未产生 change_type", n_chg == 0, f"change_type 条数={n_chg}")
    print(f"         （异常标记 {n_ab} 条属预期：探测失败会被标异常）")

    print("=== 4) 入参校验 ===")
    r = c.post("/api/probe/start", json={"ids": [], "urls": []})
    check("空入参 400", r.status_code == 400, str(r.status_code))
    r = c.get("/api/probe/status?task_id=nope")
    j = r.json()
    check("未知 task_id 返回可读错误", j.get("ok") is False and "不存在" in (j.get("error") or ""),
          str(j.get("error")))
    r = c.get("/api/probe/status")
    check("缺 task_id 400", r.status_code == 400, str(r.status_code))

    print("=== 5) /api/channels 输出已解析的 audio_tracks ===")
    r = c.get(f"/api/channels/{ids[0]}")
    check("详情 200", r.status_code == 200, r.text[:120])
    j = r.json()
    check("audio_tracks 是数组（不是 JSON 字符串）", isinstance(j.get("audio_tracks"), list),
          type(j.get("audio_tracks")).__name__)
    check("详情含 2 条音轨", len(j.get("audio_tracks") or []) == 2,
          json.dumps(j.get("audio_tracks"), ensure_ascii=False))
    check("audio_track_count=2", j.get("audio_track_count") == 2,
          str(j.get("audio_track_count")))
    r = c.get("/api/channels?m3u_only=1&size=200")
    lst = [x for x in r.json().get("items", []) if x["id"] == ids[0]]
    check("列表接口同样解析音轨",
          bool(lst) and isinstance(lst[0].get("audio_tracks"), list)
          and len(lst[0]["audio_tracks"]) == 2,
          json.dumps(lst[0].get("audio_tracks"), ensure_ascii=False) if lst else "未找到")

print("\n结果：" + ("全部通过" if not FAILS else f"失败 {len(FAILS)} 项 -> {FAILS}"))
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAILS else 0)
