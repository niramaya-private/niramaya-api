FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 UV_LINK_MODE=copy
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
# ffmpeg turns browser microphone chunks (webm or ogg opus) into 16 kHz PCM for speech to text.
# WeasyPrint needs Pango, and the Noto fonts cover Devanagari, Malayalam, Tamil, Telugu, Kannada and Bengali.
RUN apt-get update && apt-get install -y --no-install-recommends libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 fonts-noto-core poppler-utils ffmpeg \
 && fc-cache -f && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev
COPY app app
COPY scripts scripts
ENV PATH=/srv/.venv/bin:$PATH XDG_CACHE_HOME=/tmp/.cache
RUN mkdir -p /tmp/.cache && chmod 1777 /tmp/.cache
RUN useradd -r -u 10001 niramaya && chown -R niramaya /srv
USER niramaya
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=4s --start-period=40s --retries=5 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health/live', timeout=3).status==200 else 1)"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=*"]
