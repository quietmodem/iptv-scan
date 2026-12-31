"""冒烟：动态范围探测（hdr）解析 + 删除频道不破坏排序。

覆盖：
  1) _map_hdr 正确识别 HLG / HDR / SDR / 无法识别(None)。
  2) probe_once 能从伪造的 ffprobe 输出里解析出 hdr。
  3) channel / scan_list_channel 表含 hdr 列（迁移）。
  4) 删除频道（DELETE）不改变其他频道的 sort_order 相对顺序。
"""
import os
import sys
import json
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="iptv_hdr_")
os.environ.update({
    "IPTV_BASE_DIR": os.path.join(TMP, "base"),
    "IPTV_SOURCE_DIR": os.path.join(ROOT, "源数据"),
    "IPTV_DATA_DIR": os.path.join(TMP, "data"),
    "IPTV_OUTPUT_DIR": os.path.join(TMP, "out"),
})

from app.scan.prober import _map_hdr, probe_once, FFPROBE  # noqa: E402
from app.db import db, init_db  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f" | {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


# ---- 1) _map_hdr 识别 ----
check("HLG 识别", _map_hdr({"color_transfer": "arib-std-b67"}) == "HLG")
check("HDR10 识别", _map_hdr({"color_transfer": "smpte2084"}) == "HDR")
check("SDR 识别(bt709)", _map_hdr({"color_transfer": "bt709"}) == "SDR")
check("SDR 识别(color_primaries)", _map_hdr({"color_primaries": "bt709"}) == "SDR")
check("reserved+bt2020 → HLG(对齐APTV)",
      _map_hdr({"color_transfer": "reserved", "color_primaries": "bt2020"}) == "HLG")
check("无transfer+bt2020 → HLG",
      _map_hdr({"color_primaries": "bt2020"}) == "HLG")
check("4K 无color + 8bit → SDR(对齐APTV)",
      _map_hdr({"height": 2160, "pix_fmt": "yuv420p", "profile": "Main"}) == "SDR")
check("4K 无color + 10bit → HLG(对齐APTV)",
      _map_hdr({"height": 2160, "pix_fmt": "yuv420p10le", "profile": "Main 10"}) == "HLG")
check("4K 无color + 8bit profile → SDR",
      _map_hdr({"height": 2160, "profile": "High"}) == "SDR")
check("4K 无color 无法判bit → None",
      _map_hdr({"height": 2160}) is None)
check("非4K 无color → SDR 兜底",
      _map_hdr({"height": 1080}) == "SDR")
check("非4K 无color → SDR 兜底(576)",
      _map_hdr({"height": 576}) == "SDR")
check("空流返回 None", _map_hdr({}) is None)
check("side_data HDR 兜底",
      _map_hdr({"side_data_list": [{"mastering_display_color_volume": "x"}]}) == "HDR")

# ---- 2) probe_once 端到端解析 hdr（用真实 ffprobe 跑一个合成的 HLG 描述）----
# 无真实视频源，这里只验证：伪造的 JSON 输出能被 probe_once 正确解析 hdr 字段。
# 通过 monkeypatch subprocess.run 模拟 ffprobe 返回。
import app.scan.prober as P  # noqa: E402

_orig_run = P.subprocess.run


class _FakeProc:
    returncode = 0
    stdout = json.dumps({
        "streams": [
            {"codec_type": "video", "codec_name": "hevc", "width": 3840, "height": 2160,
             "avg_frame_rate": "50/1", "color_transfer": "arib-std-b67",
             "color_primaries": "bt2020"},
            {"codec_type": "audio", "codec_name": "ac3", "channels": 6},
        ]
    }).encode("utf-8")
    stderr = b""


P.subprocess.run = lambda *a, **k: _FakeProc()
try:
    r = probe_once("http://fake/1", timeout=1, probesize=100, analyzeduration=100)
    check("probe_once 解析出 HLG", r.ok and r.hdr == "HLG", str(r.hdr))
    check("probe_once 分辨率 2160P", r.resolution == "2160P")
finally:
    P.subprocess.run = _orig_run

# ---- 3) 表含 hdr 列 ----
init_db()
with db() as conn:
    ch = {r["name"] for r in conn.execute("PRAGMA table_info(channel)")}
    slc = {r["name"] for r in conn.execute("PRAGMA table_info(scan_list_channel)")}
check("channel 表含 hdr 列", "hdr" in ch)
check("scan_list_channel 表含 hdr 列", "hdr" in slc)

# ---- 4) 删除频道不破坏排序 ----
with db() as conn:
    for g, n, s in [("A", "a1", 0), ("A", "a2", 1), ("B", "b1", 2), ("C", "c1", 3)]:
        conn.execute(
            "INSERT INTO channel (group_title,norm_name,source,url,sort_order,enabled)"
            " VALUES (?,?,?,?,?,1)", (g, n, "m3u", n, s))


def order():
    with db() as conn:
        rs = conn.execute(
            "SELECT norm_name n, sort_order s FROM channel WHERE source='m3u' "
            "ORDER BY sort_order ASC, id ASC").fetchall()
    return [r["n"] for r in rs]


check("删除前顺序", order() == ["a1", "a2", "b1", "c1"])
with db() as conn:
    cid = conn.execute("SELECT id FROM channel WHERE norm_name='b1'").fetchone()["id"]
    conn.execute("DELETE FROM channel WHERE id=?", (cid,))
check("删除中间频道 b1 后顺序不变", order() == ["a1", "a2", "c1"])

print()
print("结果：" + ("全部通过" if not FAILS else f"{len(FAILS)} 项失败: {FAILS}"))
sys.exit(1 if FAILS else 0)
