"""迁移前体检：确认打包内容完整、数据库一致、无遗留风险。

用法：
    python tools/precheck_migration.py            # 体检（只读，不改任何文件）
    python tools/precheck_migration.py --checkpoint   # 先做 WAL 归档再体检（强烈建议）

检查项：
  1. 必需文件是否齐全（源码 / 源文件 / 数据库 / 配置）
  2. SQLite 完整性（integrity_check + 各表行数）
  3. WAL 残留（iptv.db-wal / -shm 未归档会导致迁移后丢数据）
  4. 源数据可读性（xlsx / 两个 m3u）与在用清单条数
  5. 敏感信息提示（TG Token 明文存在于 data/config.json）
  6. 打包体积估算 + 建议排除项
退出码：0 = 可迁移；1 = 存在阻断项
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)

BLOCKERS: list[str] = []
WARNS: list[str] = []


def ok(msg: str) -> None:
    print(f"  [OK]   {msg}")


def warn(msg: str) -> None:
    print(f"  [警告] {msg}")
    WARNS.append(msg)


def bad(msg: str) -> None:
    print(f"  [阻断] {msg}")
    BLOCKERS.append(msg)


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024.0
    return f"{n:.1f}TB"


def dsize(p: Path) -> int:
    if not p.exists():
        return 0
    if p.is_file():
        return p.stat().st_size
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


print("=" * 68)
print("IPTV 扫源工具 · 迁移前体检")
print("=" * 68)

# ---------- 1. 必需文件 ----------
print("\n[1] 必需文件")
required = [
    ("app/main.py", "程序入口"),
    ("app/config.py", "配置"),
    ("static/index.html", "后台页面"),
    ("static/app.js", "前端逻辑"),
    ("Dockerfile", "镜像定义"),
    ("docker-compose.yml", "容器编排"),
    ("requirements.txt", "依赖清单"),
    ("源数据/组播播放列表.m3u", "★ 基准清单（唯一权威）"),
    ("源数据/原始扫描数据.xlsx", "扫描目标清单"),
    ("源数据/catchup.m3u", "回放参数来源"),
    ("data/iptv.db", "★ SQLite 主库"),
    ("data/config.json", "运行配置（含 TG Token）"),
]
for rel, desc in required:
    p = ROOT / rel
    if p.exists():
        ok(f"{rel}  ({desc})  {human(p.stat().st_size)}")
    else:
        bad(f"{rel} 缺失  ({desc})")

# ---------- 2. 数据库完整性 ----------
print("\n[2] 数据库完整性")
dbp = ROOT / "data/iptv.db"
if dbp.exists():
    try:
        conn = sqlite3.connect(f"file:{dbp.as_posix()}?mode=ro", uri=True)
        res = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if res == "ok":
            ok("integrity_check = ok")
        else:
            bad(f"integrity_check 失败：{res}")
        for t in ("channel", "scan_run", "scan_item", "baseline_version",
                  "scan_list_channel", "scan_list_baseline",
                  "scan_list_baseline_item", "scan_list_change"):
            try:
                c = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                print(f"         {t:<24} {c:>6} 行")
            except sqlite3.Error as e:
                warn(f"表 {t} 不可读：{e}")
        # 基准快照明细：缺失会在 NAS 首次启动时自动补齐，但要有提示
        try:
            bv = conn.execute(
                "SELECT version FROM scan_list_baseline WHERE active=1").fetchone()
            if bv:
                n = conn.execute(
                    "SELECT COUNT(*) FROM scan_list_baseline_item WHERE version=?",
                    (bv[0],)).fetchone()[0]
                if n:
                    ok(f"基准快照明细 v{bv[0]}：{n} 条（扫描变化的比对基准）")
                else:
                    warn(f"基准快照明细 v{bv[0]} 为空 —— 容器首次启动会自动补齐"
                         f"（本地可用 python -c \"import app.scanlist as s;"
                         f" print(s.ensure_baseline_snapshot())\" 先补）")
        except sqlite3.Error as e:
            warn(f"基准快照明细不可读：{e}")
        try:
            live = conn.execute(
                "SELECT COUNT(*) FROM channel WHERE source='m3u'").fetchone()[0]
            ok(f"在用清单（source='m3u'）{live} 条")
            if live == 0:
                bad("在用清单为 0，迁移后会是空列表 —— 请先在本机确认后台有数据")
        except sqlite3.Error as e:
            bad(f"channel 表不可读：{e}")
        conn.close()
    except Exception as e:  # noqa: BLE001
        bad(f"数据库打开失败：{e}")
else:
    bad("data/iptv.db 不存在（迁移后需走「从零重建」流程）")

# ---------- 3. WAL 残留 ----------
print("\n[3] SQLite WAL 归档状态")
wal = ROOT / "data/iptv.db-wal"
shm = ROOT / "data/iptv.db-shm"
if "--checkpoint" in sys.argv and dbp.exists():
    try:
        c = sqlite3.connect(str(dbp))
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        c.close()
        ok("已执行 WAL 归档（TRUNCATE）")
    except Exception as e:  # noqa: BLE001
        warn(f"WAL 归档失败：{e}")
wal_sz = wal.stat().st_size if wal.exists() else 0
shm_sz = shm.stat().st_size if shm.exists() else 0
if wal_sz > 0:
    # -wal 有内容 = 还有事务没落进主库，只拷 iptv.db 会丢这部分
    bad(f"iptv.db-wal 有 {human(wal_sz)} 未落盘数据 —— 只拷 iptv.db 会丢数据！"
        " 请先停止服务，重跑本脚本 --checkpoint，或把 iptv.db / iptv.db-wal / "
        "iptv.db-shm 三个文件一起拷。")
elif wal.exists() or shm.exists():
    # -wal 为 0 字节说明已落盘；-shm 只是共享内存索引，服务运行时必然存在
    ok(f"iptv.db-wal 为空（已落盘），-shm {human(shm_sz)} 为运行期共享内存索引，可忽略")
    warn("当前看起来**服务仍在运行**。打包前务必先停止服务"
         "（docker compose stop / 关掉本地 uvicorn），再重新体检一次。")
else:
    ok("无 WAL 残留，iptv.db 已是完整快照，可单独拷贝")

# ---------- 4. 源数据可读性 ----------
print("\n[4] 源数据可读性")
try:
    sys.path.insert(0, str(ROOT))
    from app.ingest.xlsx_importer import read_xlsx  # noqa: E402
    rows = read_xlsx(str(ROOT / "源数据/原始扫描数据.xlsx"))
    ok(f"原始扫描数据.xlsx 可解析，{len(rows)} 行")
    if len(rows) == 0:
        warn("xlsx 解析出 0 行 —— 迁移后扫描清单会是空的")
except Exception as e:  # noqa: BLE001
    bad(f"原始扫描数据.xlsx 解析失败：{type(e).__name__}: {e}")
for f in ("源数据/组播播放列表.m3u", "源数据/catchup.m3u"):
    p = ROOT / f
    if p.exists():
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
            n = txt.count("#EXTINF")
            ok(f"{f}  #EXTINF={n}")
            if n == 0:
                warn(f"{f} 没有 EXTINF 条目")
        except Exception as e:  # noqa: BLE001
            warn(f"{f} 读取失败：{e}")

# ---------- 5. 敏感信息 ----------
print("\n[5] 敏感信息")
cfgp = ROOT / "data/config.json"
if cfgp.exists():
    try:
        import json
        cfg = json.loads(cfgp.read_text(encoding="utf-8"))
        if cfg.get("tg_bot_token"):
            warn("data/config.json 含明文 TG Bot Token —— 不要把项目目录上传到公开仓库；"
                 "如已泄露请在 BotFather 重新生成 Token。")
        else:
            ok("未配置 TG Token")
        for k in ("scan_ports", "scan_targets", "catchup_days",
                  "catchup_cron_expr", "catchup_cron_enabled"):
            print(f"         {k:<20} {cfg.get(k)}")
        warn("请核对以上内网地址在 NAS 上同样可达（rtp2httpd 单播 / 回放订阅源）")
    except Exception as e:  # noqa: BLE001
        warn(f"config.json 解析失败：{e}")

# ---------- 6. 体积 ----------
print("\n[6] 打包体积")
total = 0
for d in ("data", "源数据", "输出数据", "备份数据", "基准数据"):
    s = dsize(ROOT / d)
    total += s
    print(f"         {d:<10} {human(s)}")
for d in ("app", "static", "tools"):
    s = dsize(ROOT / d)
    total += s
    print(f"         {d:<10} {human(s)}")
print(f"         {'合计':<10} {human(total)}")
for junk in (".清理回收站", ".workbuddy", "__pycache__"):
    p = ROOT / junk
    if p.exists():
        s = dsize(p)
        warn(f"{junk}/ 存在（{human(s)}），属本机残留，建议不要打包")

print("\n" + "=" * 68)
if BLOCKERS:
    print(f"结论：存在 {len(BLOCKERS)} 项阻断，请先处理再迁移：")
    for b in BLOCKERS:
        print(f"  - {b}")
elif WARNS:
    print(f"结论：可以迁移（{len(WARNS)} 项提示，见上）")
else:
    print("结论：全部检查通过，可以迁移")
print("=" * 68)
sys.exit(1 if BLOCKERS else 0)
