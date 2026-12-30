# ---------------------------------------------------------------------------
# B 站音频提取器 - 容器镜像
# 体积主要来自 ffmpeg 和 yt-dlp；用 slim 基础镜像 + 不装推荐包来控制大小
# 构建：docker build -t bili-audio .
# 运行：docker run -d -p 8000:8000 -v $PWD/downloads:/app/downloads bili-audio
# ---------------------------------------------------------------------------
FROM python:3.12-slim

# PYTHONUNBUFFERED：日志实时刷到 docker logs，不然任务卡住时看不到进度
# HOST=0.0.0.0：容器内必须监听所有网卡，127.0.0.1 在容器外访问不到
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    NO_BROWSER=1 \
    HOST=0.0.0.0 \
    PORT=8000 \
    TZ=Asia/Shanghai

# ffmpeg 是转码必需；curl 只给 HEALTHCHECK 用；tzdata 保证日志时间是北京时间
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 先只拷依赖清单，让 pip 这层能被 Docker 缓存（改代码不用重装依赖）
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# 运行时可写的目录（建议挂卷，避免容器重建后 cookie/成品丢失）
RUN mkdir -p /app/downloads /app/cookies /app/logs
VOLUME ["/app/downloads", "/app/cookies", "/app/logs"]

EXPOSE 8000

# 健康检查直接复用后端的自检接口
HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/api/health || exit 1

CMD ["python", "app.py"]
