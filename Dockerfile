# ---- 静态 ffprobe（BtbN 构建，只取探测工具，不带完整 ffmpeg，镜像瘦身）----
# 注：johnvansickle 7.0.2 静态版在 HEVC 中途流探测时会段错误（exit 139），勿换回。
FROM --platform=$BUILDPLATFORM python:3.11-slim AS ffprobe
ARG TARGETARCH
RUN apt-get update && apt-get install -y --no-install-recommends \
        curl xz-utils ca-certificates \
    && case "$TARGETARCH" in amd64) FFARCH=linux64 ;; arm64) FFARCH=linuxarm64 ;; *) echo "unsupported arch: $TARGETARCH" && exit 1 ;; esac \
    && curl -fsSL --retry 5 --retry-delay 5 --retry-all-errors "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-n8.1-latest-${FFARCH}-gpl-8.1.tar.xz" -o /tmp/ff.tar.xz \
    && mkdir -p /tmp/ff && tar -xJf /tmp/ff.tar.xz -C /tmp/ff --strip-components=1 \
    && mv /tmp/ff/bin/ffprobe /tmp/ffprobe && chmod +x /tmp/ffprobe && ls -lh /tmp/ffprobe

FROM python:3.11-slim

# 时区数据与健康检查用的 curl；探测只依赖静态 ffprobe（见上一阶段）
RUN apt-get update && apt-get install -y --no-install-recommends \
        tzdata curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ffprobe /tmp/ffprobe /usr/local/bin/ffprobe

# 关键：本项目的所有数据目录都是**中文名**（源数据/输出数据/备份数据/基准数据）。
# 若容器 locale 为 POSIX/C，Python 的文件系统编码可能退化成 ascii，
# 访问中文路径会抛 UnicodeEncodeError 导致整个应用起不来。
# 这里强制 UTF-8（locale + PEP540 UTF-8 模式），彻底规避该风险。
ENV TZ=Asia/Shanghai \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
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
