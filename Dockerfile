# ==============================================================================
# Multi-stage production Dockerfile for WAR-ALARM OSINT Crisis System (T11)
# Designed for 1 OCPU / 6 GB RAM single VM deployment (Ubuntu / Oracle A1)
# Enforces non-root execution, minimal attack surface, and zero secret leakage.
# ==============================================================================

FROM python:3.12-slim AS builder

WORKDIR /build

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Install python dependencies in isolated wheels/prefix
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --upgrade pip build wheel setuptools \
    && pip wheel --no-cache-dir --wheel-dir /build/wheels -e .


# ==============================================================================
# Final Runtime Stage
# ==============================================================================
FROM python:3.12-slim AS runner

WORKDIR /app

# Install runtime utilities:
# - curl: required for container healthcheck probes (/health/live, /health/ready)
# - postgresql-client-16: align pg_dump/pg_restore major version with postgres:16-alpine
RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl gnupg; \
    . /etc/os-release; \
    curl -fsSL --proto '=https' --tlsv1.2 \
        https://www.postgresql.org/media/keys/ACCC4CF8.asc -o /tmp/pgdg.asc; \
    gpg --batch --dearmor -o /usr/share/keyrings/postgresql.gpg /tmp/pgdg.asc; \
    rm -f /tmp/pgdg.asc; \
    echo "deb [signed-by=/usr/share/keyrings/postgresql.gpg] https://apt.postgresql.org/pub/repos/apt ${VERSION_CODENAME}-pgdg main" \
        > /etc/apt/sources.list.d/pgdg.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends postgresql-client-16; \
    apt-get purge -y --auto-remove gnupg; \
    rm -rf /var/lib/apt/lists/*

# Create dedicated non-root user and group (UID/GID 10001)
RUN groupadd -g 10001 appuser \
    && useradd -u 10001 -g appuser -m -s /bin/bash appuser

# Copy wheels from builder and install
COPY --from=builder /build/wheels /tmp/wheels
COPY pyproject.toml alembic.ini ./
RUN pip install --no-cache-dir /tmp/wheels/* && rm -rf /tmp/wheels

# Copy application code and migrations
COPY src ./src
COPY migrations ./migrations
RUN pip install --no-cache-dir --no-deps -e .

# Create persistent backup and runtime directories with non-root ownership
RUN mkdir -p /app/backups /app/data \
    && chown -R appuser:appuser /app

# Switch to non-root user
USER 10001:10001

# Expose API port (internal to Compose network or loopback bound)
EXPOSE 8000

# Default entrypoint (overridden by compose services)
CMD ["python", "-m", "war_alarm.worker", "--once"]
