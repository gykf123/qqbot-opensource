FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 真浏览器（browser_open / browser_act）：JS 渲染、跟随重定向、点击滚动。
# playwright install --with-deps 会顺带 apt 装 chromium 缺的运行时库。
# xvfb 是为了让 WebGL 能初始化：没有 X 时 ANGLE 会 xcb_connect 失败，
# canvas.getContext('webgl') 返回 null —— 这是最明显的机器人特征之一。
# 代价：镜像 +约 400MB、构建慢 2~4 分钟；用不上时无感（启动失败会自动冷却 10 分钟）。
RUN python -m playwright install --with-deps chromium \
    && apt-get update \
    && apt-get install -y --no-install-recommends xvfb \
    && rm -rf /var/lib/apt/lists/*

COPY . .

# Hugging Face Spaces 要求应用监听 7860
ENV HOST=0.0.0.0
ENV PORT=7860
EXPOSE 7860

CMD ["python", "bot.py"]
