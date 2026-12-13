# Playwright's official image already carries Chromium and every system library
# it needs, which is the fiddliest part of running a browser in a container.
FROM mcr.microsoft.com/playwright/python:v1.62.0-noble

LABEL org.opencontainers.image.title="job-agent" \
      org.opencontainers.image.description="Autonomous job search and application agent"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=UTC

WORKDIR /app

# Dependencies first so a code change does not invalidate the pip layer.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && python -m playwright install chromium

COPY . .

# Writable state. These are the paths worth mounting as volumes - see
# docker-compose.yml.
RUN mkdir -p logs cover_letters browser_profiles candidate/resumes

# Run as the non-root user the base image provides.
RUN chown -R pwuser:pwuser /app
USER pwuser

EXPOSE 8787

# Uses the same check an operator would run by hand.
HEALTHCHECK --interval=60s --timeout=15s --start-period=45s --retries=3 \
    CMD python scripts/health_check.py || exit 1

# Starting the container does not authorise anything: discovery still waits for
# "START JOB SEARCH" over Telegram.
CMD ["python", "scripts/start.py"]
