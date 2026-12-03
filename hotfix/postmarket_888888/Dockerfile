# Minimal Option A hotfix image pinned to the exact production runner digest.
# Replaces ONLY /app/m30/src/notifications/market_briefing_data.py and
# /app/m30/src/notifications/market_briefing_renderer.py without root-owned
# full-tree compileall or extra runtime changes.
FROM asia-northeast3-docker.pkg.dev/stock-monitoring-prod/stockbot-repo/market-briefing-runner@sha256:67fd7e35b475b6272f77e584dc30dd8e919efc1776a665f41f8b141175c01a6a

ARG HOTFIX_GIT_SHA=unknown
LABEL org.opencontainers.image.revision="${HOTFIX_GIT_SHA}" \
      org.opencontainers.image.title="market-briefing-runner-hotfix-888888" \
      org.opencontainers.image.base.digest="sha256:67fd7e35b475b6272f77e584dc30dd8e919efc1776a665f41f8b141175c01a6a"

USER stockbot

COPY --chown=stockbot:stockbot \
    overlay/src/notifications/market_briefing_data.py \
    overlay/src/notifications/market_briefing_renderer.py \
    /app/m30/src/notifications/

RUN chmod 0644 \
        /app/m30/src/notifications/market_briefing_data.py \
        /app/m30/src/notifications/market_briefing_renderer.py && \
    rm -f \
        /app/m30/src/notifications/__pycache__/market_briefing_data.cpython-*.pyc \
        /app/m30/src/notifications/__pycache__/market_briefing_renderer.cpython-*.pyc && \
    python -m py_compile \
        /app/m30/src/notifications/market_briefing_data.py \
        /app/m30/src/notifications/market_briefing_renderer.py
