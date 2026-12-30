FROM python:3.13-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/data
WORKDIR /opt/companion
RUN install -d -m 0700 -o 10001 -g 10001 /data
COPY LICENSE NOTICE.md README.md DISTRIBUTION.md RECORDINGS.md ANALYTICS.md UI28.md MONITOR.md Dockerfile compose.yaml .dockerignore ./
COPY TRUST.md TRUST_UI.md ./
COPY third_party/ third_party/
COPY tools/generate_upstream_info.py tools/
COPY squachwatch/ squachwatch/
COPY packaging/ packaging/
RUN chmod -R a+rX,go-w /opt/companion
USER 10001:10001
RUN python -B packaging/check.py
EXPOSE 8797/tcp
STOPSIGNAL SIGINT
ENTRYPOINT ["python", "packaging/serve.py"]
