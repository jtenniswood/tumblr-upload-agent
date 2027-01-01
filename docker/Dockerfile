# Multi-stage build for Tumblr Upload Agent System
FROM python:3.15-alpine AS builder

# Add container labels for GitHub Container Registry
LABEL org.opencontainers.image.source="https://github.com/jtenniswood/tumblr-upload-agent"
LABEL org.opencontainers.image.description="Multi-agent system for automatically uploading images to Tumblr with AI-powered descriptions"
LABEL org.opencontainers.image.licenses="MIT"

# Set environment variables (rarely changes)
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Install system dependencies for building (this layer rarely changes)
RUN apk add --no-cache --virtual .build-deps \
    build-base \
    gcc \
    musl-dev \
    libffi-dev \
    jpeg-dev \
    libavif-dev \
    && apk add --no-cache \
    jpeg \
    libavif

# Create virtual environment (this layer rarely changes)
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Copy requirements first (separate from code for better caching)
COPY requirements.txt .

# Install Python dependencies (this layer only rebuilds when requirements.txt changes)
# Keep *.dist-info: some packages (e.g. httpx2, used by google-genai) read
# their version from package metadata at import time and break without it.
RUN pip install --upgrade pip setuptools wheel && \
    pip install -r requirements.txt && \
    find /opt/venv -type d -name __pycache__ -prune -exec rm -rf {} + && \
    find /opt/venv -type f -name "*.pyc" -delete

# Clean up build dependencies
RUN apk del .build-deps

# Production stage
FROM python:3.15-alpine AS production

# Set environment variables (rarely changes)
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH="/app"

# Install runtime dependencies (this layer rarely changes)
RUN apk add --no-cache \
    bash \
    su-exec \
    jpeg \
    libavif \
    procps

# Create non-root user with UID 1000 (common host user UID)
RUN addgroup -g 1000 tumblr && adduser -D -u 1000 -G tumblr tumblr

# Copy virtual environment from builder (only rebuilds if deps change)
COPY --from=builder /opt/venv /opt/venv

# Smoke-test the Gemini SDK in the production image: constructing the client
# imports its HTTP backend, which a plain build would not catch.
RUN python -c "from google import genai; genai.Client(api_key='build-smoke-test')"

# Create application directory and data dirs (rarely changes)
WORKDIR /app
RUN mkdir -p /app/data/upload /app/data/failed

# Copy only the application code (this changes most frequently)
# This way, code changes don't invalidate the expensive dependency layers above
COPY --chown=tumblr:tumblr app/ ./app/

# Create entrypoint script to handle permissions
COPY <<EOF /entrypoint.sh
#!/bin/bash
set -e

echo "🔧 Setting up user and permissions..."

# Get PUID and PGID from environment (default to 1000)
PUID=\${PUID:-1000}
PGID=\${PGID:-1000}

echo "Target PUID: \$PUID"
echo "Target PGID: \$PGID"

# If running as root (PUID=0), skip user switching
if [ "\$PUID" = "0" ]; then
    echo "🚀 Running as root user..."
    
    # Ensure data directories exist and have proper permissions
    mkdir -p /app/data/upload /app/data/failed
    chmod -R 755 /app/data/upload
    
    # Run directly as root
    exec "\$@"
else
    echo "🔧 Setting up non-root user (PUID=\$PUID, PGID=\$PGID)..."
    
    # Update the tumblr user/group to match PUID/PGID
    delgroup tumblr 2>/dev/null || true
    deluser tumblr 2>/dev/null || true
    addgroup -g "\$PGID" tumblr
    adduser -D -u "\$PUID" -G tumblr tumblr
    
    # Show current user and permissions for debugging
    echo "Current user: \$(whoami)"
    echo "Current UID: \$(id -u)"
    echo "Data directory permissions before:"
    ls -la /app/data/ || echo "Data directory doesn't exist yet"
    
    # Ensure data directories exist
    mkdir -p /app/data/upload /app/data/failed
    
    # Fix ownership and permissions
    chown -R "\$PUID:\$PGID" /app/data/upload 2>/dev/null || echo "Warning: Could not change upload ownership"
    chmod -R 755 /app/data/upload 2>/dev/null || echo "Warning: Could not change upload permissions"
    # Leave staged files untouched. Retention records include their metadata change time.
    find /app/data/failed -type d '(' ! -user "\$PUID" -o ! -group "\$PGID" ')' -exec chown "\$PUID:\$PGID" {} + \
        2>/dev/null || echo "Warning: Could not change failed-directory ownership"
    find /app/data/failed -type d ! -perm -700 -exec chmod u+rwx {} + \
        2>/dev/null || echo "Warning: Could not change failed-directory permissions"
    
    echo "Data directory permissions after:"
    ls -la /app/data/
    
    echo "🚀 Starting Tumblr Upload Agent as user tumblr (UID=\$PUID)..."
    exec su-exec tumblr "\$@"
fi
EOF

RUN chmod +x /entrypoint.sh && bash -n /entrypoint.sh

# Check that the application process is running. Gemini health is logged by the app.
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD ps -p 1 -o args= | grep -q '^python -m app[.]main$'

ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "-m", "app.main"]
