# smartsalary (not affiliated with Smart): the claims connector (and the smart.py CLI) in a container.
# Two targets:
#   slim  python and the two scripts, nothing else: the connector and every command except
#         signin and recon (they need a browser). Smart is called over plain HTTP with the
#         session a sign-in saved in /state.
#   full  (the default, last stage) slim plus Playwright's Chromium and its system libraries,
#         for signing in. requirements.txt pins playwright; its matching Chromium is installed.
FROM python:3.15-slim-bookworm AS base

# Debian's security fixes the python image has not picked up yet (it is rebuilt now and then, so a scan finds
# CVEs in it that Debian has already fixed). Dependabot only follows the tag, so this is what closes them.
RUN apt-get update && apt-get -y upgrade && rm -rf /var/lib/apt/lists/*

# The commit this image was built from (CI passes it); the connector logs it at start.
ARG GIT_SHA=unknown

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    SMART_CONFIG=/nonexistent \
    SMART_CREDENTIALS_FILE=/secrets/portal.env \
    SMART_CONNECTOR_TOKEN_FILE=/secrets/connector-token \
    SMART_CONNECTOR_KEYS_DIR=/secrets/claims-keys \
    SMART_STATE_DIR=/state \
    SMART_RECON_DIR=/data \
    SMART_HA_ENTITY= \
    SMART_CONNECTOR_BIND=0.0.0.0 \
    SMART_CONNECTOR_PORT=8765 \
    SMART_SESSION_CHECK_HOURS=24 \
    SMART_LOG_LEVEL=info \
    SMART_REVISION=$GIT_SHA
WORKDIR /app
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz')"]
ENTRYPOINT ["python", "/app/connector.py"]
CMD ["serve"]

FROM base AS slim
# the connector's two libraries (PyJWT, cryptography); nothing is installed at run time: pip and its
# tools only add findings to scans
COPY requirements-connector.txt .
RUN pip install --no-cache-dir -r requirements-connector.txt \
 && pip uninstall -y pip setuptools wheel
COPY smart.py connector.py ./
# Runs as the uid compose gives it (user: "<uid>:<gid>"); nobody if none.
USER 65534:65534

FROM base AS full
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
COPY requirements.txt requirements-connector.txt ./
# libatomic1: Playwright's bundled Node needs it; --with-deps adds Chromium's own libraries
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
 && pip install --no-cache-dir -r requirements.txt \
 && playwright install --with-deps --only-shell chromium \
 && pip uninstall -y pip setuptools wheel \
 && rm -rf /var/lib/apt/lists/* /root/.cache
COPY smart.py connector.py ./
USER 65534:65534
