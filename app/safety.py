"""备份与风险管控。

备份规则（2026-10 修订，避免备份堆积）：
  A) **不涉及频道增减的操作**（在用清单的 重命名 / 拖动排序 / 分组调整）：
     实时应用、**不即时备份**。仅记录「当天有调整」标记，由夜间任务
     当天有操作时**只备份一份组播清单**（扫描清单不变，无需备份）。
  B) **在用清单删除频道**：由前端弹窗询问是否备份；用户确认才备份组播清单。
  C) **涉及频道增减或分辨率变化**（「频道变化」页）：
     必须等全部变化处理完成 → **统一固化基准并备份两类清单**（扫描清单 + 组播清单）；
     未处理完不备份。忽略轮次（一键清空）同样备份两类清单，文件名加 `-忽略`。

命名规范统一、易于识别：
    扫描清单-YYYYmmddHHMM    （原始扫描数据，source='scan'）
    组播清单-YYYYmmddHHMM    （在用组播列表，source='m3u'）
备份目录：备份数据/
  ├─ 扫描清单-YYYYmmddHHMM.m3u  / .csv  （+ 同名 .txt 说明）
  ├─ 组播清单-YYYYmmddHHMM.m3u  / .csv  （+ 同名 .txt 说明）
  ├─ 待备份标记.json             （当天是否有「无声操作」待夜间备份）
  └─ 变更日志.log
风险阈值（可在「设置」里调整）：
  risk_change_ratio  本次变动占比阈值（默认 0.15，即 15%）
  risk_change_abs    本次变动绝对数量阈值（默认 20）
  超过任一阈值即判定为「异常变动」。
"""
from __future__ import annotations

import csv
import datetime as _dt
import hashlib
import io
import json
import shutil
from pathlib import Path

from .config import BASE_DIR, M3U_OUTPUT, load_config

# 备份目录（与 data/ 同级，随数据卷一起迁移）
BACKUP_DIR = BASE_DIR / "备份数据"
# 「当天有调整」标记文件（键=日期 YYYY-MM-DD，值=操作计数）
PENDING_FLAG = BACKUP_DIR / "待备份标记.json"

DEFAULT_RATIO = 0.15
DEFAULT_ABS = 20

# CSV 的 UTF-8 BOM：Excel 识别到 BOM 才会按 UTF-8 解码，否则中文乱码
_UTF8_BOM = "\ufeff"
_UTF8_BOM_BYTES = b"\xef\xbb\xbf"


def ensure_csv_bom(data: bytes) -> bytes:
    """给 CSV 字节流补 UTF-8 BOM（已有则原样返回）。

    供下载接口使用：历史备份的 CSV 是无 BOM 落盘的，下载时补上即可
    正确用 Excel 打开，且不改写磁盘上的原始快照。
    """
    if data.startswith(_UTF8_BOM_BYTES):
        return data
    return _UTF8_BOM_BYTES + data

# 备份类型 → 文件名前缀
KIND_SCAN = "scan"   # 扫描清单（原始扫描数据）
KIND_LIVE = "live"   # 组播清单（在用组播列表）
_KIND_PREFIX = {KIND_SCAN: "扫描清单", KIND_LIVE: "组播清单"}
# 兼容旧命名（迁移用）
_LEGACY_PREFIX = "m3u_"


def _now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ts() -> str:
    """时间戳：YYYYmmddHHMM（与用户示例 202610101205 对齐）。"""
    return _dt.datetime.now().strftime("%Y%m%d%H%M")


def _count_extinf(path) -> int:
    try:
        with open(path, encoding="utf-8") as f:
            return sum(1 for line in f if line.startswith("#EXTINF"))
    except Exception:
        return 0


# ---------------- 通用：内容去重 ----------------

def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _content_sig(text: str) -> str:
    """内容的统一指纹：归一化换行符后再算 md5。

    避免 Windows 落盘时 \\n → \\r\\n 造成的「伪差异」让去重失效。
    """
    return _md5(text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8"))


def _stem_sort_key(stem: str) -> tuple:
    """从备份文件名 stem 提取 (时间戳, 序号, 是否忽略) 作为排序键。

    文件名形如：组播清单-202610111323 / 组播清单-202610111323-忽略 /
                组播清单-202610111323_1
    直接按字符串倒序会被 '-'(0x2d) < '.'(0x2e) < '_'(0x5f) 影响，
    导致「-忽略」错位到最新。这里按时间戳字段显式排序。
    """
    import re
    m = re.search(r"(\d{8,14})", stem)
    ts = m.group(1) if m else "00000000000000"
    seq = 0
    ms = re.search(r"_(\d+)$", stem)
    if ms:
        seq = int(ms.group(1))
    ignored = 1 if "-忽略" in stem else 0
    return (ts, seq, ignored)


def _latest_of_kind(kind: str, discarded: bool | None = None) -> Path | None:
    """返回某类清单最近一次备份的主文件（.m3u）。

    discarded=None 时取最新一份（不论是否忽略）；
    discarded=True/False 时只在该 tag 内取最新（用于去重比较）。
    """
    if not BACKUP_DIR.exists():
        return None
    prefix = _KIND_PREFIX.get(kind)
    if not prefix:
        return None
    files = list(BACKUP_DIR.glob(f"{prefix}-*.m3u"))
    if discarded is not None:
        want = bool(discarded)
        files = [f for f in files if ("-忽略" in f.stem) == want]
    if not files:
        return None
    files.sort(key=lambda p: _stem_sort_key(p.stem), reverse=True)
    return files[0]


# ---------------- 清单渲染 ----------------

def render_live_m3u() -> str:
    """把当前在用组播清单（source='m3u'）渲染为 m3u 文本。"""
    from .db import query_all
    from .m3u.generator import _strip_catchup
    rows = query_all(
        """SELECT norm_name, display_name, remark_name, tvg_id, tvg_name,
                  group_title, support_catchup, catchup_mode, catchup_days,
                  catchup_source, url, raw_extinf
           FROM channel WHERE source='m3u' AND enabled=1
           ORDER BY sort_order ASC, id ASC""")
    lines = ["#EXTM3U"]
    for r in rows:
        raw = r["raw_extinf"]
        cap_attrs = ""
        if r["support_catchup"] and r["catchup_source"]:
            cap_attrs = (f' catchup="{r["catchup_mode"] or "default"}"'
                         f' catchup-days="{r["catchup_days"] or 7}"'
                         f' catchup-source="{r["catchup_source"]}"')
        if raw:
            base = _strip_catchup(raw)
            if cap_attrs:
                head, sep, disp = base.rpartition(",")
                base = (head + cap_attrs + sep + disp) if sep else (base + cap_attrs)
            lines.append(base)
        else:
            line = (f'#EXTINF:-1 tvg-id="{r["tvg_id"] or ""}" '
                    f'tvg-name="{r["tvg_name"] or ""}" '
                    f'group-title="{r["group_title"] or ""}"')
            line += cap_attrs
            line += "," + (r["display_name"] or r["norm_name"] or "")
            lines.append(line)
        lines.append(r["url"])
    return "\n".join(lines) + "\n"


def render_scan_m3u() -> str:
    """把当前扫描发现（source='scan'）渲染为 m3u 文本。

    扫描清单是「原始扫描数据」，不做 catchup 剥离/重建——原样保留发现即可。
    """
    from .db import query_all
    rows = query_all(
        """SELECT norm_name, display_name, remark_name, tvg_id, tvg_name,
                  group_title, resolution, video_codec, audio_codec,
                  audio_channels, frame_rate, hdr, enabled, is_new,
                  change_type, handled, url
           FROM channel WHERE source='scan'
           ORDER BY group_title ASC, norm_name ASC""")
    lines = ["#EXTM3U"]
    for r in rows:
        line = (f'#EXTINF:-1 tvg-id="{r["tvg_id"] or ""}" '
                f'tvg-name="{r["tvg_name"] or ""}" '
                f'group-title="{r["group_title"] or "未分组"}"')
        res = r["resolution"] or ""
        if res:
            line += f' resolution="{res}"'
        line += "," + (r["display_name"] or r["norm_name"] or "")
        lines.append(line)
        lines.append(r["url"])
    return "\n".join(lines) + "\n"


_SCAN_CSV_COLS = [
    "norm_name", "remark_name", "display_name", "group_title", "resolution",
    "video_codec", "audio_codec", "audio_channels", "frame_rate", "hdr",
    "enabled", "is_new", "change_type", "handled", "url",
]
_LIVE_CSV_COLS = [
    "norm_name", "remark_name", "display_name", "group_title", "resolution",
    "video_codec", "audio_codec", "audio_channels", "frame_rate", "hdr",
    "support_catchup", "catchup_mode", "catchup_days", "catchup_source", "url",
]


def render_scan_csv() -> str:
    from .db import query_all
    rows = query_all(
        """SELECT norm_name, remark_name, display_name, group_title, resolution,
                  video_codec, audio_codec, audio_channels, frame_rate, hdr,
                  enabled, is_new, change_type, handled, url
           FROM channel WHERE source='scan'
           ORDER BY group_title ASC, norm_name ASC""")
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(_SCAN_CSV_COLS)
    for r in rows:
        w.writerow([r[c] if r[c] is not None else "" for c in _SCAN_CSV_COLS])
    return buf.getvalue()


def render_live_csv() -> str:
    from .db import query_all
    rows = query_all(
        """SELECT norm_name, remark_name, display_name, group_title, resolution,
                  video_codec, audio_codec, audio_channels, frame_rate, hdr,
                  support_catchup, catchup_mode, catchup_days, catchup_source, url
           FROM channel WHERE source='m3u' AND enabled=1
           ORDER BY sort_order ASC, id ASC""")
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(_LIVE_CSV_COLS)
    for r in rows:
        w.writerow([r[c] if r[c] is not None else "" for c in _LIVE_CSV_COLS])
    return buf.getvalue()


# ---------------- 清单备份 ----------------

def backup_list(kind: str, reason: str = "", skip_if_same: bool = True,
                discarded: bool = False, ts: str | None = None) -> dict | None:
    """备份一类清单（扫描/组播），同时落 .m3u 与 .csv，并写 .txt 说明。

    参数：
      kind          KIND_SCAN / KIND_LIVE
      reason        备份原因（写入 .txt 与日志）
      skip_if_same  与上一份同类备份内容一致时跳过（默认 True）
      discarded     该轮是否被「忽略」（文件名追加 -忽略）
      ts            指定时间戳（默认当前时间 YYYYmmddHHMM）
    返回：{"name","m3u","csv","count","kind","discarded","skipped"} 或 None（跳过）
    """
    prefix = _KIND_PREFIX.get(kind)
    if not prefix:
        return None
    if kind == KIND_SCAN:
        content = render_scan_m3u()
        csv_text = render_scan_csv()
    else:
        content = render_live_m3u()
        csv_text = render_live_csv()

    if skip_if_same:
        # 只在「同 tag（忽略 / 非忽略）」的最新一份内做内容比较
        prev = _latest_of_kind(kind, discarded=bool(discarded))
        if prev is not None:
            try:
                prev_text = prev.read_text(encoding="utf-8")
                if _content_sig(prev_text) == _content_sig(content):
                    return {"skipped": True, "kind": kind,
                            "reason": "内容无变化，跳过备份"}
            except Exception:
                pass

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = ts or _ts()
    suffix = "-忽略" if discarded else ""
    base = f"{prefix}-{stamp}{suffix}"
    m3u_path = BACKUP_DIR / f"{base}.m3u"
    # 同分钟内多次备份避免覆盖
    n = 1
    while m3u_path.exists():
        m3u_path = BACKUP_DIR / f"{base}_{n}.m3u"
        n += 1
    base = m3u_path.stem
    csv_path = BACKUP_DIR / f"{base}.csv"
    txt_path = BACKUP_DIR / f"{base}.txt"

    m3u_path.write_text(content, encoding="utf-8", newline="")
    # CSV 带 UTF-8 BOM：Excel 双击打开中文不乱码（数据本身不变，仅加编码标记）
    csv_path.write_text(_UTF8_BOM + csv_text, encoding="utf-8", newline="")
    count = _count_extinf(m3u_path)
    txt_path.write_text(
        f"备份时间: {_now()}\n"
        f"清单类型: {'扫描清单（原始扫描数据）' if kind == KIND_SCAN else '组播清单（在用组播列表）'}\n"
        f"备份原因: {reason or '自动备份'}\n"
        f"本轮状态: {'已忽略（一键清空，不固化）' if discarded else '有效轮次'}\n"
        f"条目数: {count}\n"
        f"文件: {m3u_path.name} / {csv_path.name}\n",
        encoding="utf-8",
    )
    tag = "（忽略轮次）" if discarded else ""
    log_change("backup", f"{m3u_path.name}{tag}（{reason or '自动备份'}）")
    return {"skipped": False, "kind": kind, "name": m3u_path.name,
            "m3u": str(m3u_path), "csv": str(csv_path), "count": count,
            "discarded": discarded}


def backup_both(reason: str = "", skip_if_same: bool = True,
                discarded: bool = False, ts: str | None = None) -> dict:
    """一次性备份两类清单（固化后调用）。返回 {scan:..., live:...}。"""
    return {
        "scan": backup_list(KIND_SCAN, reason=reason,
                            skip_if_same=skip_if_same, discarded=discarded, ts=ts),
        "live": backup_list(KIND_LIVE, reason=reason,
                            skip_if_same=skip_if_same, discarded=discarded, ts=ts),
    }


# ---------------- 旧接口兼容 ----------------

def backup_m3u(reason: str = "", skip_if_same: bool = False) -> str | None:
    """[兼容] 备份当前 m3u 输出（组播清单语义）。

    保留旧签名以免其它调用点报错；内部转调 backup_list(KIND_LIVE)。
    注意：旧实现是拷贝 M3U_OUTPUT 文件，新实现按 DB 实时渲染，语义等价且更准确。
    """
    res = backup_list(KIND_LIVE, reason=reason or "自动备份",
                      skip_if_same=not skip_if_same)
    # 旧行为：skip_if_same=False 表示「总是备份」→ 传 skip_if_same=not skip_if_same
    if res and not res.get("skipped"):
        return res.get("m3u")
    return None


def migrate_legacy_backups() -> list[dict]:
    """把旧命名 m3u_YYYYmmdd_HHMMSS.m3u 迁移为 组播清单-YYYYmmddHHMM.m3u。

    保留文件内容与 .txt 说明；已迁移的同名文件不重复处理。
    返回迁移记录（含 skipped 原因）。
    """
    if not BACKUP_DIR.exists():
        return []
    moved = []
    for p in sorted(BACKUP_DIR.glob(f"{_LEGACY_PREFIX}*.m3u")):
        # m3u_20261011_122339.m3u  →  组播清单-20261011122339.m3u
        stem = p.stem  # m3u_20261011_122339
        body = stem[len(_LEGACY_PREFIX):]
        new_stem = f"{_KIND_PREFIX[KIND_LIVE]}-{body.replace('_', '')}"
        dst = BACKUP_DIR / f"{new_stem}.m3u"
        if dst.exists():
            moved.append({"src": p.name, "dst": dst.name, "skipped": "目标已存在"})
            continue
        try:
            p.rename(dst)
            meta_old = p.with_suffix(".txt")
            if meta_old.exists():
                meta_old.rename(BACKUP_DIR / f"{new_stem}.txt")
            moved.append({"src": p.name, "dst": dst.name, "skipped": None})
            log_change("migrate", f"旧备份重命名 {p.name} → {dst.name}")
        except Exception as e:  # noqa: BLE001
            moved.append({"src": p.name, "dst": dst.name, "skipped": str(e)})
    return moved


def list_backups(limit: int = 200) -> list[dict]:
    """列出备份文件（按名称倒序，即最新在前）。

    同时识别新旧两类命名：
      扫描清单-YYYYmmddHHMM[.m3u|.csv]
      组播清单-YYYYmmddHHMM[.m3u|.csv]
      m3u_YYYYmmdd_HHMMSS.m3u（旧命名，兼容显示）
    """
    if not BACKUP_DIR.exists():
        return []
    files: list[Path] = []
    for pat in (f"{_KIND_PREFIX[KIND_SCAN]}-*", f"{_KIND_PREFIX[KIND_LIVE]}-*",
                f"{_LEGACY_PREFIX}*"):
        files.extend(BACKUP_DIR.glob(pat))
    # 只取 .m3u / .csv 主文件，且同名 .csv 归并到 .m3u 条目
    seen: dict[str, Path] = {}
    for p in files:
        if p.suffix.lower() not in (".m3u", ".csv"):
            continue
        seen.setdefault(p.stem, p if p.suffix.lower() == ".m3u" else p)
    items = []
    for stem, p in sorted(seen.items(), key=lambda kv: _stem_sort_key(kv[0]),
                          reverse=True)[:limit]:
        st = p.stat()
        meta = BACKUP_DIR / f"{stem}.txt"
        reason = ""
        count = 0
        kind = "live"
        discarded = "-忽略" in stem
        if stem.startswith(_KIND_PREFIX[KIND_SCAN]):
            kind = "scan"
        # 条目数 / 原因优先从 .txt 取
        txt = {}
        if meta.exists():
            try:
                for line in meta.read_text(encoding="utf-8").splitlines():
                    k, _, v = line.partition(":")
                    txt[k.strip()] = v.strip()
            except Exception:
                pass
        reason = txt.get("备份原因", "")
        try:
            count = int(txt.get("条目数") or 0)
        except Exception:
            count = 0
        if not count:
            m3u_ref = BACKUP_DIR / f"{stem}.m3u"
            count = _count_extinf(m3u_ref) if m3u_ref.exists() else 0
        has_csv = (BACKUP_DIR / f"{stem}.csv").exists()
        items.append({
            "name": p.name if p.suffix.lower() == ".m3u" else f"{stem}.m3u",
            "kind": kind,
            "kind_label": ("扫描清单" if kind == "scan" else "组播清单"),
            "discarded": discarded,
            "size": st.st_size,
            "has_csv": has_csv,
            "mtime": _dt.datetime.fromtimestamp(st.st_mtime).strftime(
                "%Y-%m-%d %H:%M:%S"),
            "count": count,
            "reason": reason,
        })
    return items


def restore_backup(name: str) -> dict:
    """从备份恢复「组播清单」为当前输出 m3u。恢复前先把当前文件再备份一次。"""
    # 防目录穿越：只取文件名
    fname = Path(name).name
    src = BACKUP_DIR / fname
    if not src.exists():
        # 允许传 .csv→尝试对应 .m3u
        alt = src.with_suffix(".m3u")
        if alt.exists():
            src = alt
        else:
            return {"ok": False, "msg": f"备份不存在：{name}"}
    if src.suffix.lower() != ".m3u":
        return {"ok": False, "msg": "只能从 .m3u 备份恢复组播清单"}
    backup_list(KIND_LIVE, reason=f"恢复前快照（准备恢复到 {src.name}）",
                skip_if_same=False)
    shutil.copy2(src, M3U_OUTPUT)
    cnt = _count_extinf(M3U_OUTPUT)
    log_change("restore", f"从 {src.name} 恢复，共 {cnt} 条")
    return {"ok": True, "msg": f"已从 {src.name} 恢复", "count": cnt}


def delete_backup(name: str) -> dict:
    """删除一个备份：同名 .m3u / .csv / .txt 三件一起删。

    防目录穿越（只取文件名）。删除前会把被删内容挪到 备份数据/.trash/ 兜底，
    便于误删后手工找回。返回 {ok, msg, removed:[...]}。
    """
    fname = Path(name).name
    stem = Path(fname).stem
    if not stem:
        return {"ok": False, "msg": "非法文件名"}
    targets = [BACKUP_DIR / f"{stem}{ext}" for ext in (".m3u", ".csv", ".txt")]
    existing = [p for p in targets if p.exists()]
    if not existing:
        return {"ok": False, "msg": f"备份不存在：{name}"}
    trash = BACKUP_DIR / ".trash"
    trash.mkdir(parents=True, exist_ok=True)
    removed = []
    for p in existing:
        try:
            shutil.move(str(p), str(trash / p.name))
            removed.append(p.name)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "msg": f"删除失败：{e}", "removed": removed}
    log_change("delete-backup", f"删除备份 {stem}（{len(removed)} 个文件，已移入 .trash）")
    return {"ok": True, "msg": f"已删除 {stem}（{len(removed)} 个文件）",
            "removed": removed}


def check_risk(new_count: int, offline_count: int,
               baseline_total: int) -> dict:
    """评估本次变动的风险等级。

    返回 dict: {level, changed, ratio, new, offline, baseline, thresholds, message, checked_at}
      level: ok / warn
    """
    cfg = load_config()
    try:
        ratio_th = float(cfg.get("risk_change_ratio") or DEFAULT_RATIO)
    except Exception:
        ratio_th = DEFAULT_RATIO
    try:
        abs_th = int(cfg.get("risk_change_abs") or DEFAULT_ABS)
    except Exception:
        abs_th = DEFAULT_ABS

    changed = int(new_count) + int(offline_count)
    base = max(1, int(baseline_total))
    ratio = changed / base

    reasons = []
    if changed >= abs_th:
        reasons.append(f"变动数量 {changed} ≥ 阈值 {abs_th}")
    if ratio >= ratio_th:
        reasons.append(f"变动占比 {ratio*100:.1f}% ≥ 阈值 {ratio_th*100:.0f}%")

    level = "warn" if reasons else "ok"
    msg = "；".join(reasons) if reasons else "变动在正常范围内"
    return {
        "level": level, "changed": changed, "ratio": round(ratio, 4),
        "new": int(new_count), "offline": int(offline_count),
        "baseline": int(baseline_total),
        "thresholds": {"ratio": ratio_th, "abs": abs_th},
        "message": msg,
        "checked_at": _now(),
    }


def log_change(action: str, detail: str, risk: dict | None = None) -> None:
    """追加一条变更日志到 备份数据/变更日志.log。"""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    line = f"[{_now()}] {action} | {detail}"
    if risk:
        line += f" | 风险={risk.get('level')} {risk.get('message')}"
    try:
        with open(BACKUP_DIR / "变更日志.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def read_log(limit: int = 100) -> list[str]:
    """读取最近若干条变更日志（倒序）。"""
    p = BACKUP_DIR / "变更日志.log"
    if not p.exists():
        return []
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except Exception:
        return []
    return list(reversed(lines[-limit:]))


# ---------------- 无声操作：当天标记 + 夜间批量备份 ----------------

def _today() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d")


def _read_flags() -> dict:
    if not PENDING_FLAG.exists():
        return {}
    try:
        data = json.loads(PENDING_FLAG.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_flags(data: dict) -> None:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    try:
        PENDING_FLAG.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                encoding="utf-8")
    except Exception:
        pass


def mark_daily_change(action: str = "") -> None:
    """记录「当天有在用清单调整」（重命名/拖排序/分组等不涉及增减的操作）。

    只累加计数，不立即备份；夜间任务据此判断是否补一份组播清单备份。
    """
    flags = _read_flags()
    day = _today()
    rec = flags.get(day)
    if not isinstance(rec, dict):
        rec = {"count": 0, "actions": []}
    rec["count"] = int(rec.get("count", 0)) + 1
    acts = rec.get("actions") or []
    if action and action not in acts:
        acts.append(action)
    rec["actions"] = acts[-8:]
    rec["updated_at"] = _now()
    flags[day] = rec
    # 只保留最近 30 天，避免文件无限增长
    for k in sorted(flags.keys())[:-30]:
        flags.pop(k, None)
    _write_flags(flags)


def pending_daily() -> dict:
    """返回今天是否有待夜间备份的无声操作。"""
    rec = _read_flags().get(_today())
    if not isinstance(rec, dict):
        return {"day": _today(), "count": 0, "actions": [], "pending": False}
    return {"day": _today(), "count": int(rec.get("count", 0)),
            "actions": rec.get("actions") or [],
            "pending": int(rec.get("count", 0)) > 0}


def clear_daily_flag(day: str | None = None) -> None:
    flags = _read_flags()
    flags.pop(day or _today(), None)
    _write_flags(flags)


def nightly_backup(force: bool = False, reason: str = "") -> dict:
    """批量备份在用清单调整：仅当「当天有在用清单调整」时，备份一份**组播清单**。

    触发时机为**扫描前**（见 `_scan_task`），不再单独设定夜间定时任务：
    在扫描可能带来变化之前，先留存「当天调整后、扫描前」的在用清单。

    - 不备份扫描清单（静默操作不涉及扫描发现的变化）。
    - 内容与上一份组播清单一致时跳过（去重）。
    - force=True 时忽略标记强制备份（手动触发用）。
    - reason 非空时用作备份原因前缀（如「扫描前备份」）。
    """
    st = pending_daily()
    if not st["pending"] and not force:
        return {"ok": True, "skipped": True,
                "msg": "当天无在用清单调整，无需备份"}
    head = reason or "批量备份"
    full_reason = (f"{head}（当天调整 {st['count']} 次："
                   f"{'、'.join(st['actions']) or '手动'}）")
    res = backup_list(KIND_LIVE, reason=full_reason, skip_if_same=True)
    if res and res.get("skipped"):
        # 当前清单与上一份备份内容一致 → 该状态已被留存，清除标记避免反复尝试。
        # 用户后续若再调整会产生新内容，届时 mark_daily_change 会重新置位。
        clear_daily_flag()
        return {"ok": True, "skipped": True,
                "msg": "组播清单与上一份一致，无需备份", "backup": res}
    clear_daily_flag()
    return {"ok": True, "skipped": False, "msg": res.get("name") if res else "",
            "backup": res}
