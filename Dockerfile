FROM python:3.12-slim

WORKDIR /app

# 安装依赖（只装实际用到的）
RUN pip install --no-cache-dir fastapi httpx python-multipart uvicorn

# 复制源码
COPY main.py .

EXPOSE 8080

ENV PORT=8080
ENV HOST=0.0.0.0

CMD ["python", "-u", "main.py"]
