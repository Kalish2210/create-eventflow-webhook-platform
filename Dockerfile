FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -m runner && chown runner /app
COPY app.py index.html ./
USER runner
CMD ["uvicorn","app:app","--host","0.0.0.0","--port","8000"]
