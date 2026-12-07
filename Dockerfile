FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install dependencies first for better layer caching.
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# Application and demo workload/lab code (demo service reuses this image).
COPY app /app/app
COPY demo /app/demo
COPY scripts /app/scripts

# Run the API as an unprivileged user. The host cgroup/proc bind mounts are
# world-readable for the files this tool consumes.
RUN useradd --system --uid 10001 --home-dir /app appuser \
    && chown -R appuser:appuser /app

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=3s --start-period=3s \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
