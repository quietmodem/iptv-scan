# Alpine 版：基础系统与 ffmpeg 拆分打包都比 Debian 小得多，镜像体积大幅下降。
# 注：johnvansickle 7.0.2 静态 ffprobe 在 HEVC 中途流探测时会段错误（exit 139），勿换回。
FROM python:3.11-alpine

# ffmpeg 提供 ffprobe 探测；tzdata 时区；curl 健康检查；ca-certificates HTTPS 校验
RUN apk add --no-cache ffmpeg tzdata curl ca-certificates

# 关键：本项目的所有数据目录都是**中文名**（源数据/输出数据/备份数据/基准数据）。
# musl 默认 UTF-8，再加 PYTHONUTF8 强制，避免中文路径编码问题。
ENV TZ=Asia/Shanghai \
    LANG=C.UTF-8 \
    PYTHONUTF8=1 \
    PYTHONIOENCODING=utf-8 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# 先装依赖（利用缓存）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝应用与前端
COPY app ./app
COPY static ./static
# 维护脚本（如清洗被误注入回放的基准 m3u）
COPY tools ./tools

# 数据/源数据/输出数据 通过 volume 挂载
ENV IPTV_BASE_DIR=/app \
    IPTV_SOURCE_DIR=/app/源数据 \
    IPTV_OUTPUT_DIR=/app/输出数据 \
    IPTV_DATA_DIR=/data \
    IPTV_STATIC_DIR=/app/static

EXPOSE 8912

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fs http://127.0.0.1:8912/api/stats || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8912"]
