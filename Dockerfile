FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY osint_radar ./osint_radar
RUN useradd --create-home --uid 10001 radar && mkdir -p /app/data && chown -R radar:radar /app/data
USER radar
ENV PYTHONUNBUFFERED=1 REGISTRY_DB=/app/data/registry.sqlite3
CMD ["python", "-m", "osint_radar", "bot"]
