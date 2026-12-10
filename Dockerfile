FROM python:3.12-slim

# Changes daily so the package layer below picks up distribution security
# fixes. The python:3.12-slim base lags the Debian archive, so every package
# of it is upgraded, not only those a known CVE names.
ARG PKG_REFRESH
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py auth.py follow.py store.py ./
COPY templates/ templates/

# The settings file lives here; mount a volume to keep it across containers.
RUN mkdir /data && chown 65532:65532 /data
ENV SETTINGS_FILE=/data/settings.json
USER 65532:65532
ENV PYTHONUNBUFFERED=1
# 5000: web UI, Socket.IO and the HTTP API. 52381/udp: Sony VISCA-over-IP replies.
EXPOSE 5000 52381/udp
CMD ["python", "app.py"]
