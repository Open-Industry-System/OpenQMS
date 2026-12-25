FROM node:22.23.2-bookworm-slim AS pi
WORKDIR /opt/openqms-pi
COPY pi-agent/package.json pi-agent/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund
COPY pi-agent/agent.mjs ./
RUN printf '%s\n' '{"tools":[]}' '{"calls":[]}' | node --permission --allow-fs-read=/opt/openqms-pi agent.mjs

FROM python:3.11-slim

ARG RELEASE_SHA
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
LABEL org.opencontainers.image.revision=$RELEASE_SHA

WORKDIR /app

ARG DEBIAN_MIRROR=deb.debian.org
RUN sed -i "s|deb.debian.org|${DEBIAN_MIRROR}|g" /etc/apt/sources.list.d/debian.sources && \
    apt-get update && apt-get install -y --no-install-recommends \
    gcc libpq-dev libseccomp2 && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN python -m pip install --no-cache-dir --index-url "$PIP_INDEX_URL" -r requirements.txt

COPY --from=pi /usr/local/bin/node /usr/local/bin/node
COPY --from=pi /opt/openqms-pi /opt/openqms-pi
COPY . .
ARG OPENQMS_BUILD_PROFILE=standard
RUN if [ "$OPENQMS_BUILD_PROFILE" = production ]; then touch /etc/openqms-production && rm -f app/api/e2e.py; fi

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--limit-concurrency=128"]
