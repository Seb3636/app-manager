FROM ubuntu:24.04

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      aapt adb ca-certificates python3 python3-yaml tzdata \
 && rm -rf /var/lib/apt/lists/* \
 && userdel --remove ubuntu \
 && useradd --uid 1000 --home-dir /data --create-home app

COPY updater.py /app/updater.py

# /data enthält auch den ADB-Schlüssel (/data/.android), also unbedingt als Volume führen.
ENV HOME=/data PYTHONUNBUFFERED=1
USER app
VOLUME /data

ENTRYPOINT ["python3", "/app/updater.py"]
