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
RUN mkdir -p /srv/models && chmod 755 /srv/models
# Speaker voice model for telling the doctor from the patient by sound (WeSpeaker ResNet34, 26 MB, CPU, Apache 2.0). Pinned by checksum.
ADD --checksum=sha256:7bb2f06e9df17cdf1ef14ee8a15ab08ed28e8d0ef5054ee135741560df2ec068 --chmod=644 https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM/resolve/main/voxceleb_resnet34_LM.onnx /srv/models/wespeaker_resnet34_lm.onnx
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
