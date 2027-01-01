FROM ubuntu:24.04

RUN apt-get update \
 && apt-get install -y --no-install-recommends aapt adb ca-certificates openssl python3 qrencode tzdata \
 && rm -rf /var/lib/apt/lists/* \
 && userdel --remove ubuntu \
 && useradd --uid 1000 --home-dir /data --create-home app

COPY app_manager /app/app_manager

# /data enthält auch den ADB-Schlüssel (/data/.android), also unbedingt als Volume führen.
ENV HOME=/data PYTHONUNBUFFERED=1 PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1
USER app
WORKDIR /app
VOLUME /data
EXPOSE 8096

HEALTHCHECK --interval=60s --timeout=5s --start-period=15s \
  CMD ["python3", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8096/healthz', timeout=4)"]

ENTRYPOINT ["python3", "-m", "app_manager"]
