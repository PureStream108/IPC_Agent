FROM rust:1.91.1-bookworm AS ipc-sdk-wheel
ENV RUSTUP_TOOLCHAIN=1.91.1
WORKDIR /sdk
RUN apt-get update && apt-get install -y --no-install-recommends python3-venv \
    && python3 -m venv /opt/build \
    && /opt/build/bin/pip install --no-cache-dir maturin==1.9.6
COPY sdk/ ./
# sdk/.cargo/config.toml is a machine-local MSVC override; it must not reach this
# Linux build stage or cc-rs receives /MD /O2 and ring fails to compile.
RUN rm -rf /sdk/.cargo
# The build sandbox cannot reach crates.io or the mirrors (every index fetch
# times out), so the dependency tree is vendored into the build context and
# cargo resolves it entirely offline.
COPY docker-vendor /sdk/vendor
COPY docker-cargo-config.toml /usr/local/cargo/config.toml
COPY docker-cargo-config.toml /root/.cargo/config.toml
ENV CARGO_NET_OFFLINE=true
RUN /opt/build/bin/maturin build --locked --release -m bindings/python/Cargo.toml \
    -i /opt/build/bin/python -o /wheels

FROM python:3.12-slim

COPY --from=ipc-sdk-wheel /wheels /tmp/ipc-wheels
RUN pip install --no-index --find-links=/tmp/ipc-wheels ipc-sdk==0.1.0

WORKDIR /app

ARG START_MODE=Pentest
ENV START_MODE=$START_MODE
LABEL ipc.start_mode=$START_MODE

# Debian's docker.io package provides the daemon; the app needs the docker.io
# client command, supplied by the split docker-cli package below.

RUN sed -i 's|http://deb.debian.org/debian|https://mirrors.tuna.tsinghua.edu.cn/debian|g; s|http://deb.debian.org/debian-security|https://mirrors.tuna.tsinghua.edu.cn/debian-security|g' /etc/apt/sources.list.d/debian.sources \
    && printf '%s\n' \
        'Acquire::Retries "5";' \
        'Acquire::http::Timeout "30";' \
        'Acquire::https::Timeout "30";' \
        'Acquire::http::Pipeline-Depth "0";' \
        'Acquire::http::No-Cache "true";' \
        'Acquire::BrokenProxy "true";' \
        > /etc/apt/apt.conf.d/80-ipc-retries \
    && apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates docker-cli \
    && command -v docker \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml /app/pyproject.toml

# Install dependencies before copying the source tree: a source edit then
# only re-runs the tiny editable install below instead of every download.
# The pip cache mount survives rebuilds without adding bytes to the image.
RUN --mount=type=cache,target=/root/.cache/pip python -c "import tomllib; p = tomllib.load(open('/app/pyproject.toml', 'rb'))['project']; print('\n'.join([d for d in p['dependencies'] if not d.startswith('ipc-sdk')] + p['optional-dependencies']['docker']))" > /tmp/requirements.txt \
    && pip install -i https://mirrors.tuna.tsinghua.edu.cn/pypi/web/simple -r /tmp/requirements.txt

COPY alembic.ini /app/alembic.ini
COPY backend /app/backend
COPY frontend /app/frontend
COPY scripts /app/scripts

RUN --mount=type=cache,target=/root/.cache/pip pip install --no-deps -e . \
    && python -m compileall -q backend

# Skills are not preinstalled: the store starts empty and an operator uploads or
# installs a package through the Skills API. Startup therefore never needs the
# network and a run never inherits techniques it did not ask for.

# wsrx (WebSocket Reflector X CLI from XDSEC, static musl build) tunnels the
# ret2shell platform's ws://-proxied challenge ports to local TCP ports so
# Members can reach dynamic instances over the docker network. The ret2shell
# backend itself is only installed in this image because the tunnel
# subprocesses are owned by the backend process (Members just connect to
# ipc-app:<port>).
ARG WSRX_VERSION=0.6.1
ARG INSTALL_WSRX=1
RUN if [ "$INSTALL_WSRX" = "1" ]; then \
      url="https://github.com/XDSEC/WebSocketReflectorX/releases/download/$WSRX_VERSION/wsrx-cli-$WSRX_VERSION-linux-musl-x86_64.tar.gz"; \
      ok=0; \
      for candidate in "$url" "$GITHUB_RELEASE_PROXY$url"; do \
        for attempt in 1 2 3; do \
          if python -c "import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], '/tmp/wsrx.tar.gz')" "$candidate"; then ok=1; break 2; fi; \
          sleep $((attempt * 3)); \
        done; \
      done; \
      test "$ok" = 1 \
      && tar -xzf /tmp/wsrx.tar.gz -C /tmp \
      && install -m 0755 /tmp/wsrx /usr/local/bin/wsrx \
      && rm -f /tmp/wsrx /tmp/wsrx.tar.gz \
      && wsrx --version; \
    else \
      printf '#!/bin/sh\necho wsrx disabled in this image\nexit 127\n' > /usr/local/bin/wsrx \
      && chmod +x /usr/local/bin/wsrx; \
    fi

# /app/data is bind-mounted by docker-compose.yml. PostgreSQL owns runtime
# facts; filesystem workspaces and generated files share one Artifact tree.
RUN mkdir -p /app/data/artifacts/projects \
    /app/data/artifacts/writeups \
    /app/data/artifacts/logs \
    /app/data/artifacts/exports/logs \
    /app/data/artifacts/exports/writeups \
    /app/data/artifacts/exports/memory

ENV IPC_ROOT=/app
ENV IPC_ARTIFACT_ROOT=/app/data/artifacts
EXPOSE 8000

CMD ["python", "-m", "backend.server.entrypoint"]
