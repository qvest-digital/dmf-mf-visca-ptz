FROM python:3.12-slim

# Changes daily so the package layer below picks up distribution security
# fixes.
ARG PKG_REFRESH
RUN apt-get update \
    && apt-get install -y --no-install-recommends --only-upgrade libzstd1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py auth.py ./
COPY templates/ templates/

USER 65532:65532
ENV PYTHONUNBUFFERED=1
# 5000: web UI, Socket.IO and the HTTP API. 52381/udp: Sony VISCA-over-IP replies.
EXPOSE 5000 52381/udp
CMD ["python", "app.py"]
