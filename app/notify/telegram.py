"""Telegram 推送：新增+失效汇总。"""
from __future__ import annotations

import datetime as _dt

import requests

from ..config import load_config
from ..db import db


def build_message(report: dict) -> str:
    new = report.get("new", []) or []
    offline = report.get("offline", []) or []
    if not isinstance(offline, list):
        offline = []
    if not isinstance(new, list):
        new = []

    def short(items, key="name", n=15):
        names = []
        for it in items[:n]:
            label = it.get(key) or it.get("url", "")
            ip = it.get("url", "").rsplit("/", 1)[-1]
            names.append(f"{label}({ip})")
        extra = f" 等{len(items)}个" if len(items) > n else ""
        return "、".join(names) + extra

    lines = [
        f"【IPTV扫描报告】{report.get('finished_at', '')}",
        f"扫描 {report.get('scanned', 0)} / 在线 {report.get('online', 0)} / "
        f"失效 {report.get('offline_count', len(offline))} / 新增 {report.get('new_count', 0)}",
    ]
    risk = report.get("risk") or {}
    if risk.get("level") == "warn":
        lines.insert(1, f"⚠️ 风险告警：{risk.get('message', '变动异常')}，请人工核实后再处理")
    if offline:
        lines.append("▶ 失效：" + short(offline, "name"))
    if new:
        lines.append("▶ 新增：" + short(new, "name"))
    lines.append("提示：登录后台确认剔除或恢复。")
    return "\n".join(lines)


def push(report: dict) -> dict:
    """推送 Telegram 消息。未配置则跳过。"""
    cfg = load_config()
    token = (cfg.get("tg_bot_token") or "").strip()
    chat_id = (cfg.get("tg_chat_id") or "").strip()
    if not token or not chat_id:
        return {"ok": False, "skipped": True, "reason": "未配置 Telegram Token/Chat ID"}

    new_n = report.get("new_count", 0)
    off_n = report.get("offline", [])
    risk = report.get("risk") or {}
    if not new_n and not off_n and risk.get("level") != "warn":
        return {"ok": True, "skipped": True, "reason": "无新增/失效，不推送"}

    text = build_message(report)
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
            timeout=15,
        )
        ok = resp.status_code == 200
        body = resp.text[:500]
    except Exception as e:  # noqa: BLE001
        ok, body = False, str(e).replace(token, "***")

    with db() as conn:
        conn.execute(
            "INSERT INTO tg_push(pushed_at, run_id, message, ok, resp) VALUES (?,?,?,?,?)",
            (_dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
             report.get("run_id"), text, 1 if ok else 0, body),
        )
    return {"ok": ok, "message": text, "resp": body}


def _send_raw(text: str, kind: str = "test") -> dict:
    """直接发送一段文本（用于测试按钮）。"""
    cfg = load_config()
    token = (cfg.get("tg_bot_token") or "").strip()
    chat_id = (cfg.get("tg_chat_id") or "").strip()
    if not token or not chat_id:
        return {"ok": False, "skipped": True, "message": text,
                "reason": "未配置 Telegram Token/Chat ID"}
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text,
                  "disable_web_page_preview": True},
            timeout=15,
        )
        ok = resp.status_code == 200
        body = resp.text[:500]
    except Exception as e:  # noqa: BLE001
        ok, body = False, str(e).replace(token, "***")
    with db() as conn:
        conn.execute(
            "INSERT INTO tg_push(pushed_at, run_id, message, ok, resp) VALUES (?,?,?,?,?)",
            (_dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
             None, text, 1 if ok else 0, body),
        )
    return {"ok": ok, "message": text, "resp": body, "kind": kind}


def test_notify() -> dict:
    """测试通知：模拟「频道新增 / 失效 / 异常」三类示例，备注（测试）。

    按用户要求，一次点击发送三条示例消息，便于在 NAS 上调试推送是否通畅。
    """
    ts = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    samples = [
        ("新增", "[测试] 【IPTV扫描报告】%s\n"
                 "▶ 新增：CCTV-测试1(239.0.0.101:4056)、"
                 "测试卫视(239.0.0.102:4056) 等3个\n"
                 "提示：登录后台确认纳入或忽略。（此消息为测试，请忽略）" % ts),
        ("失效", "[测试] 【IPTV扫描报告】%s\n"
                 "▶ 失效：CCTV-测试2(239.0.1.201:4056)、"
                 "测试地方台(239.0.1.202:4056)\n"
                 "提示：登录后台确认剔除或恢复。（此消息为测试，请忽略）" % ts),
        ("异常", "[测试] 【IPTV扫描报告】%s\n"
                 "⚠️ 风险告警：变动数量 42 ≥ 阈值 20，请人工核实后再处理\n"
                 "提示：疑似源侧抖动，请勿直接固化。（此消息为测试，请忽略）" % ts),
    ]
    results = []
    for kind, text in samples:
        r = _send_raw(text, kind=kind)
        results.append({"kind": kind, "ok": r.get("ok"),
                        "skipped": r.get("skipped", False),
                        "reason": r.get("reason")})
        if r.get("skipped"):
            break
    ok_all = all(r["ok"] for r in results) and results
    if not results:
        results = [{"kind": "none", "ok": False, "reason": "无示例"}]
    return {"ok": bool(ok_all), "count": len(results), "results": results,
            "cfg_ok": not (results and results[0].get("skipped"))}
