"""APScheduler 定时任务。

维护两类定时任务：
  1) `scan`          —— 定时全量扫描（cron_expr / cron_enabled）；
  2) `catchup_sync`  —— 回放订阅定时同步（catchup_cron_expr / catchup_cron_enabled）。

备份不再单独设定定时任务：在用清单的调整（重命名/拖动/分组等）只在**扫描前**
统一备份一次（见 `routes._scan_task`）。
"""
from __future__ import annotations

import logging

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from .api.routes import _scan_task
from .config import load_config

log = logging.getLogger("iptv.scheduler")
_scheduler: BackgroundScheduler | None = None


def _parse_cron(expr: str) -> CronTrigger:
    """解析 5 段 cron: 分 时 日 月 周。"""
    parts = (expr or "0 3 * * *").split()
    if len(parts) != 5:
        parts = ["0", "3", "*", "*", "*"]
    minute, hour, day, month, dow = parts
    return CronTrigger(minute=minute, hour=hour, day=day,
                       month=month, day_of_week=dow)


def _catchup_sync_task():
    """定时同步回放订阅（统一回放库），同步后重新生成 m3u 使注入生效。"""
    try:
        from .catchup import sync_all
        res = sync_all()
        log.info("回放订阅定时同步：%s/%s 成功", res.get("synced"), res.get("total"))
        from .m3u.generator import generate_m3u
        from .config import M3U_OUTPUT
        generate_m3u(str(M3U_OUTPUT))
    except Exception as e:  # noqa: BLE001
        log.warning("回放订阅定时同步失败: %s", e)


def start_scheduler() -> BackgroundScheduler:
    global _scheduler
    cfg = load_config()
    if _scheduler is None:
        _scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
    # 清除旧任务（含历史遗留的 nightly_backup）
    for jid in ("scan", "nightly_backup", "catchup_sync"):
        try:
            _scheduler.remove_job(jid)
        except Exception:
            pass
    if cfg.get("cron_enabled", "1") == "1":
        trigger = _parse_cron(cfg.get("cron_expr", "0 3 * * *"))
        _scheduler.add_job(_scan_task, trigger, id="scan",
                           replace_existing=True, max_instances=1)
        log.info("定时扫描已启用: %s（备份随扫描前自动执行）", cfg.get("cron_expr"))
    if cfg.get("catchup_cron_enabled", "1") == "1":
        trigger = _parse_cron(cfg.get("catchup_cron_expr", "0 4 * * *"))
        _scheduler.add_job(_catchup_sync_task, trigger, id="catchup_sync",
                           replace_existing=True, max_instances=1)
        log.info("回放订阅定时同步已启用: %s", cfg.get("catchup_cron_expr"))
    if not _scheduler.running:
        _scheduler.start()
    return _scheduler


def reschedule() -> None:
    start_scheduler()


def shutdown() -> None:
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
