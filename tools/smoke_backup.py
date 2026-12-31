"""备份下载 + CSV 技术参数列 冒烟测试（BUILD 2026.10.12.11）。

覆盖：
  1) 手动备份（both）产出 组播清单 / 扫描清单 三件套（.m3u/.csv/.txt）
  2) GET /api/backups/{name}/download 下载 m3u（字节与磁盘一致 + Content-Disposition）
  3) GET /api/backups/{name}/download 下载 csv：
     - 组播清单 CSV 表头含 video_codec/audio_codec/audio_channels/frame_rate/hdr
     - 扫描清单 CSV 表头含 hdr
     - 行数与对应清单条目数一致
  4) 防目录穿越 / 非法后缀 / 文件不存在 的拒绝路径
  5) /api/version build 为最新

退出码：0 = 全部通过；1 = 有失败项。
"""
import os
import sys
import json
import shutil
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="iptv_bk_")
shutil.copytree(os.path.join(ROOT, "源数据"), os.path.join(TMP, "源数据"))
os.makedirs(os.path.join(TMP, "data"), exist_ok=True)

os.environ.update({
    "PYTHONUTF8": "1", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
    "IPTV_BASE_DIR": os.path.join(TMP, "base"),
    "IPTV_SOURCE_DIR": os.path.join(TMP, "源数据"),
    "IPTV_DATA_DIR": os.path.join(TMP, "data"),
    "IPTV_OUTPUT_DIR": os.path.join(TMP, "out"),
    "IPTV_BACKUP_DIR": os.path.join(TMP, "bk"),
    "IPTV_BASELINE_DIR": os.path.join(TMP, "bl"),
})

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app  # noqa: E402
from app.safety import BACKUP_DIR  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f" | {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


def csv_header(path):
    try:
        # utf-8-sig：有 BOM 也读成干净文本，表头首列不会带 \ufeff
        with open(path, encoding="utf-8-sig") as f:
            return f.readline().strip()
    except Exception as e:  # noqa: BLE001
        return f"<err {e}>"


def csv_rows(path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return max(0, sum(1 for _ in f) - 1)
    except Exception:
        return -1


with TestClient(app) as c:
    print("=== 1) 版本 ===")
    j = c.get("/api/version").json()
    check("build 为最新", j.get("build") == "2026.10.12.13", str(j.get("build")))

    print("=== 2) 手动备份 both ===")
    r = c.post("/api/backups/create?kind=both")
    check("备份接口 200", r.status_code == 200, r.text[:160])
    j = r.json()
    check("备份成功", j.get("ok") is True, str(j.get("msg") or j.get("files")))
    # 内容若与已有备份一致会被去重 → 至少有一类产生；隔离目录应两类都有
    detail = j.get("detail") or {}
    scan_ok = bool(detail.get("scan")) and not detail["scan"].get("skipped")
    live_ok = bool(detail.get("live")) and not detail["live"].get("skipped")
    check("两类清单均已落盘", scan_ok and live_ok, str(detail)[:200])

    print("=== 3) 备份列表 ===")
    r = c.get("/api/backups")
    items = (r.json() or {}).get("items") or []
    check("列表非空", len(items) > 0, f"count={len(items)}")
    live = next((x for x in items if x["kind"] == "live" and not x["discarded"]), None)
    scan = next((x for x in items if x["kind"] == "scan" and not x["discarded"]), None)
    check("有组播清单备份", live is not None, str(items[:1]))
    check("有扫描清单备份", scan is not None, str(items[:1]))
    check("条目数 > 0", bool(live and live.get("count")), str(live and live.get("count")))

    print("=== 4) 下载 m3u ===")
    name = live["name"]
    r = c.get(f"/api/backups/{name}/download")
    check("下载 m3u 200", r.status_code == 200, str(r.status_code))
    disk = (BACKUP_DIR / name).read_bytes()
    check("字节与磁盘一致", r.content == disk, f"{len(r.content)} vs {len(disk)}")
    cd = r.headers.get("content-disposition", "")
    from urllib.parse import unquote
    cd_name = unquote(cd.split("filename*=utf-8''")[-1]) if "filename*=" in cd else cd
    check("带下载文件名", cd.startswith("attachment") and name in cd_name,
          cd[:160])
    check("内容含 EXTM3U", r.content.lstrip().startswith(b"#EXTM3U"),
          r.content[:40].decode("utf-8", "ignore"))
    # 顺序核对：下载文件的 URL 顺序 == 磁盘文件顺序（即 DB sort_order）
    check("条目数与列表一致",
          r.content.count(b"#EXTINF") == live.get("count"),
          f"{r.content.count(b'#EXTINF')} vs {live.get('count')}")

    print("=== 5) 下载 CSV（技术参数列）===")
    csv_name = name.replace(".m3u", ".csv")
    r = c.get(f"/api/backups/{csv_name}/download")
    check("组播 CSV 下载 200", r.status_code == 200, str(r.status_code))
    hdr = csv_header(BACKUP_DIR / csv_name)
    for col in ("video_codec", "audio_codec", "audio_channels", "frame_rate", "hdr"):
        check(f"组播 CSV 含 {col}", col in hdr.split(","), hdr[:160])
    check("组播 CSV 行数 == 条目数", csv_rows(BACKUP_DIR / csv_name) == live.get("count"),
          f"{csv_rows(BACKUP_DIR / csv_name)} vs {live.get('count')}")
    # 下载内容与磁盘一致
    check("组播 CSV 字节一致", r.content == (BACKUP_DIR / csv_name).read_bytes(), "")

    print("=== 5b) CSV BOM（Excel 中文不乱码）===")
    BOM = b"\xef\xbb\xbf"
    check("新备份 CSV 落盘带 BOM",
          (BACKUP_DIR / csv_name).read_bytes().startswith(BOM), "")
    check("下载 CSV 带 BOM", r.content.startswith(BOM), r.content[:8].hex())
    # 历史备份（无 BOM 落盘）→ 下载时补 BOM，且原始内容不丢
    legacy = BACKUP_DIR / "组播清单-209901010000.csv"
    legacy_raw = "频道,分辨率\r\n测试频道-中文,1080P\r\n".encode("utf-8")
    legacy.write_bytes(legacy_raw)
    r = c.get("/api/backups/组播清单-209901010000.csv/download")
    check("历史无BOM CSV 下载 200", r.status_code == 200, str(r.status_code))
    check("历史无BOM CSV 下载已补 BOM", r.content.startswith(BOM),
          r.content[:8].hex())
    check("历史 CSV 内容除BOM外不变", r.content == BOM + legacy_raw, "")
    legacy.unlink(missing_ok=True)

    if scan:
        sname = scan["name"]
        r = c.get(f"/api/backups/{sname}/download")
        check("扫描 m3u 下载 200", r.status_code == 200, str(r.status_code))
        scsv = sname.replace(".m3u", ".csv")
        r = c.get(f"/api/backups/{scsv}/download")
        check("扫描 CSV 下载 200", r.status_code == 200, str(r.status_code))
        shdr = csv_header(BACKUP_DIR / scsv)
        for col in ("video_codec", "audio_codec", "frame_rate", "hdr", "resolution"):
            check(f"扫描 CSV 含 {col}", col in shdr.split(","), shdr[:200])
        check("扫描 CSV 行数 == 条目数",
              csv_rows(BACKUP_DIR / scsv) == scan.get("count"),
              f"{csv_rows(BACKUP_DIR / scsv)} vs {scan.get('count')}")

    print("=== 6) 拒绝路径 ===")
    r = c.get("/api/backups/not-exist.m3u/download")
    check("不存在文件 → 404", r.status_code == 404, str(r.status_code))
    r = c.get("/api/backups/app.py/download")
    check("非法后缀 → 400", r.status_code == 400, str(r.status_code))
    r = c.get("/api/backups/..%2F..%2Fapp%2Fmain.py/download")
    check("目录穿越被拦截", r.status_code in (400, 404), str(r.status_code))
    r = c.get("/api/backups/%2Fetc%2Fpasswd/download")
    check("绝对路径被拦截", r.status_code in (400, 404), str(r.status_code))

    print("=== 7) 前端接线 ===")
    js = open(os.path.join(ROOT, "static", "app.js"), encoding="utf-8").read()
    check("app.js 有下载m3u链接", "/download" in js and "下载m3u" in js, "")
    check("app.js 有下载CSV链接", "下载CSV" in js, "")
    html = open(os.path.join(ROOT, "static", "index.html"), encoding="utf-8").read()
    check("index.html 缓存版本已更新", "v=202610126" in html, "")

print()
if FAILS:
    print(f"FAIL {len(FAILS)}: " + "；".join(FAILS))
    sys.exit(1)
print("ALL PASS")
sys.exit(0)
