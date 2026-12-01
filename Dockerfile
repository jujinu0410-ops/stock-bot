# =============================================================================
# Stage 1: Base Environment (Python 3.12 + System Dependencies + Pip Packages)
# =============================================================================
FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Seoul

WORKDIR /app

# Install system dependencies (tzdata for accurate KST, ca-certificates for HTTPS, tk/tcl for UI/scanner modules)
RUN apt-get update && apt-get install -y --no-install-recommends \
    tzdata \
    ca-certificates \
    tk \
    tcl \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

# Install python requirements
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# =============================================================================
# Stage 2: Test & Verification (Full codebase + Tests for CI/CD)
# =============================================================================
FROM base AS test

ENV STOCKBOT_TEST_MODE=1 \
    STOCKBOT_CLOUD_MODE=1

# Node is required by Apps Script cross-language regression tests, including M30 dispatch policy.
# Keep Node and test dependencies out of the runtime image.
RUN apt-get update \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# Flask is needed by the HTTP-service regression tests only.
# Keep this dependency out of the production runtime stage.
COPY requirements-test.txt .
RUN pip install --no-cache-dir -r requirements-test.txt

# Copy entire application and test suite
COPY . .

# Default command for test container invocation
CMD ["python", "scripts/run_tests_isolated.py"]

# =============================================================================
# Stage 3: Production Runtime (Lean runtime code ONLY, tests excluded)
# =============================================================================
FROM base AS runtime

ENV STOCKBOT_CLOUD_MODE=1 \
    STOCKBOT_STATE_DIR=/tmp/stockbot

# Create non-root runtime user
RUN useradd -m -u 1000 stockbot && \
    mkdir -p /tmp/stockbot && \
    chown -R stockbot:stockbot /tmp/stockbot /app

# Copy application runtime files ONLY (tests/ and scratch/ excluded)
COPY main.py cloud_runner.py scan_stock_for_gems.py run_gems_scanner.py m30_job_entry.py ./
COPY config/ ./config/
COPY src/ ./src/
COPY scripts/ ./scripts/
COPY services/ ./services/

# Unify /app/m30 entrypoint path with /app and ensure non-root permissions
RUN ln -s /app /app/m30 && chown -R stockbot:stockbot /app

USER stockbot

ENTRYPOINT ["python", "cloud_runner.py"]
