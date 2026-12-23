FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 DATA_DIR=/app/data
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py banner.png ./
RUN useradd --system bot && mkdir data && chown bot data
USER bot
CMD ["python", "bot.py"]
