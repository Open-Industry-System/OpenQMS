FROM node:22.23.2-bookworm-slim@sha256:48e4b67d85f87bd551df43704e24d252f56cc5f8e9718841aace50f19948f0f9 AS pi
WORKDIR /opt/openqms-pi
COPY pi-agent/package.json pi-agent/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund
COPY pi-agent/agent.mjs ./
RUN printf '%s\n' '{"tools":[]}' '{"calls":[]}' | node --permission --allow-fs-read=/opt/openqms-pi agent.mjs

FROM python:3.11-slim@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d AS python-base

# Only this stage contacts a package index. No source builds or implicit dependencies.
FROM python-base AS wheels
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
COPY requirements.lock /requirements.lock
RUN python -m pip download --disable-pip-version-check --no-cache-dir --index-url "$PIP_INDEX_URL" \
    --only-binary=:all: --require-hashes --no-deps -r /requirements.lock --dest /wheels

FROM wheels AS installed
RUN --network=none python -m pip install --disable-pip-version-check --no-cache-dir \
    --no-index --find-links=/wheels --only-binary=:all: --require-hashes --no-deps \
    --ignore-installed --prefix=/runtime -r /requirements.lock && \
    PYTHONPATH=/runtime/lib/python3.11/site-packages python -m pip check

# Export libraries only, never an interpreter, activation scripts or wheel cache.
FROM scratch AS release-dependencies
COPY --from=installed /runtime/lib/python3.11/site-packages/ /

FROM python-base
ARG RELEASE_SHA
LABEL org.opencontainers.image.revision=$RELEASE_SHA

WORKDIR /app

ARG DEBIAN_MIRROR=deb.debian.org
RUN sed -i "s|deb.debian.org|${DEBIAN_MIRROR}|g" /etc/apt/sources.list.d/debian.sources && \
    apt-get update && apt-get install -y --no-install-recommends \
    gcc libpq-dev libseccomp2 && \
    rm -rf /var/lib/apt/lists/*

COPY --from=installed /runtime/ /usr/local/

COPY --from=pi /usr/local/bin/node /usr/local/bin/node
COPY --from=pi /opt/openqms-pi /opt/openqms-pi
COPY . .
ARG OPENQMS_BUILD_PROFILE=standard
RUN if [ "$OPENQMS_BUILD_PROFILE" = production ]; then touch /etc/openqms-production && rm -f app/api/e2e.py; fi

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--limit-concurrency=128"]
