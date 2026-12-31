"""FastAPI 应用入口。

启动流程：建目录 → 建表 → 首次导入（库为空时）→ 生成 m3u → 启动定时器。
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .api.routes import router
from .config import STATIC_DIR, ensure_dirs
from .db import init_db, query_one
from .m3u.generator import generate_m3u
from .config import M3U_OUTPUT

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("iptv")


@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_dirs()
    init_db()
    # 回放模块：登记默认本地「catchup.m3u」来源并同步统一回放库（幂等）。
    # 须在首次导入**之前**执行，这样首次导入即可按统一回放库自动注入回放。
    try:
        from .catchup import ensure_default_source, sync_all
        def_src = ensure_default_source()
        log.info("回放来源初始化：%s", def_src.get("msg"))
        synced = sync_all()
        log.info("回放来源同步：%s/%s 成功", synced.get("synced"), synced.get("total"))
    except Exception as e:  # noqa: BLE001
        log.warning("回放来源初始化失败: %s", e)

    # 库为空则自动首次导入
    try:
        cnt = query_one("SELECT COUNT(*) c FROM channel")["c"]
        if cnt == 0:
            from .ingest.merge import import_all
            log.info("库为空，执行首次导入...")
            import_all()
            generate_m3u(str(M3U_OUTPUT))
            log.info("首次导入完成")
        else:
            # 每次启动刷新一次 m3u
            generate_m3u(str(M3U_OUTPUT))
    except Exception as e:  # noqa: BLE001
        log.warning("导入/生成 m3u 失败: %s", e)

    # 扫描清单落库：DB 为空时从源 xlsx 首次导入，并生成首版基准快照
    try:
        from .scanlist import (debug as sl_debug, ensure_baseline_snapshot,
                               ensure_first_baseline, import_from_xlsx,
                               stats as sl_stats)
        imp = import_from_xlsx(force=False)
        log.info("扫描清单初始化：%s", imp)
        if sl_stats().get("total", 0) > 0:
            base = ensure_first_baseline()
            if base.get("created"):
                log.info("扫描清单基准已生成：v%s", base.get("version"))
            # 老库升级/迁移后补明细快照（扫描变化的比对基准）
            snap = ensure_baseline_snapshot()
            log.info("扫描清单基准快照：%s", snap)
        # 启动自检：把数据源状态打到日志，便于 docker logs 直接定位"空白"问题
        d = sl_debug()
        log.info("扫描清单自检 | 源文件=%s 存在=%s 可读=%s 行数=%s | "
                 "DB明细=%s 在用=%s | 总=%s 已入库=%s 未入库=%s 来源=%s",
                 d.get("path"), d.get("xlsx_exists"), d.get("xlsx_readable"),
                 d.get("xlsx_rows"), d.get("db_total"), d.get("live_count"),
                 d.get("total"), d.get("included"), d.get("excluded"),
                 d.get("source"))
        if d.get("read_error"):
            log.warning("扫描清单读取告警：%s", d.get("read_error"))
        if d.get("last_error"):
            log.warning("扫描清单读取链降级：%s", d.get("last_error"))
    except Exception as e:  # noqa: BLE001
        log.warning("扫描清单初始化失败: %s", e)

    # 启动定时器
    try:
        from .scheduler import start_scheduler
        start_scheduler()
    except Exception as e:  # noqa: BLE001
        log.warning("调度器启动失败: %s", e)

    log.info("IPTV 扫源工具已启动")
    yield

    try:
        from .scheduler import shutdown
        shutdown()
    except Exception:
        pass


app = FastAPI(title="IPTV 扫源工具", version="1.0.0", lifespan=lifespan)

# 不启用 CORS：后台与 API 同源访问即可。放开跨域会让任意网站的 JS
# 能读取局域网内本服务的接口响应（含配置），属不必要暴露。


@app.exception_handler(Exception)
async def _unhandled_exception(request, exc):  # noqa: ANN001
    """全局兜底：未捕获异常一律返回 **JSON**（含类型/摘要，堆栈只写日志）。

    目的：后端出错时前端能拿到可读原因并显示出来，而不是收到 HTML 500
    后 fetch 抛错 → 渲染中断 → 整块空白（此前「扫描清单」系列模块就是这个症状）。
    """
    import traceback
    tb = traceback.format_exc()
    log.error("未处理异常 %s %s：%s\n%s", request.method, request.url.path, exc, tb)
    return JSONResponse(
        status_code=500,
        content={
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "path": str(request.url.path),
        },
    )


app.include_router(router)


@app.get("/")
def index():
    p = STATIC_DIR / "index.html"
    if p.exists():
        # 页面外壳禁用缓存：确保每次拿到最新的静态资源版本号（?v=），
        # 避免浏览器缓存旧 app.js/style.css 导致界面功能"不显示/不生效"。
        return FileResponse(str(p), headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache", "Expires": "0",
        })
    return JSONResponse({"msg": "IPTV 扫源工具 API", "docs": "/docs"})


# 静态资源
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
