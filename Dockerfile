FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py README.md .
RUN mkdir -p /app/data
ENV DB_PATH=/app/data/bot.sqlite3
CMD ["python", "bot.py"]
