# Dockerfile for SupportProxy - Multi-stage build (Ubuntu version)
# Build stage
FROM ubuntu:24.04 AS builder

# Avoid interactive prompts during package installation
ENV DEBIAN_FRONTEND=noninteractive

# Install build dependencies
RUN apt-get update && apt-get install --no-install-recommends -y \
    g++ \
    make \
    git \
    python3 \
    python3-pip \
    python3-venv \
    libtdb-dev \
    libssl-dev \
    libcrypto++-dev \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

# Set working directory
WORKDIR /app

# Copy source code (from parent directory)
COPY . .

# The build context excludes Git metadata; initialize submodules on the host.
RUN test -f modules/mavlink/pymavlink/tools/mavgen.py

# Create virtual environment with system site packages and install pymavlink
# --system-site-packages allows access to system python3-tdb package
RUN python3 -m venv --system-site-packages venv && \
    . venv/bin/activate && \
    pip install --no-cache-dir ./modules/mavlink/pymavlink

# Build the supportproxy binary with venv activated
RUN . venv/bin/activate && make clean && make

# Runtime stage
FROM ubuntu:24.04 AS runtime

# Avoid interactive prompts during package installation
ENV DEBIAN_FRONTEND=noninteractive

# Install only runtime dependencies
RUN apt-get update && apt-get install --no-install-recommends -y \
    python3 \
    python3-tdb \
    libtdb1 \
    libssl3 \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Set working directory
WORKDIR /app

# Copy the built binary and necessary files from builder stage
COPY --from=builder /app/supportproxy /app/supportproxy
COPY --from=builder /app/keydb.py /app/keydb.py
COPY --from=builder /app/keydb_lib.py /app/keydb_lib.py
COPY --from=builder /app/passdb_lib.py /app/passdb_lib.py
COPY --from=builder /app/conntdb_lib.py /app/conntdb_lib.py

# Create data directory for persistent storage
RUN mkdir -p /app/data

# Copy entrypoint script
COPY docker/entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

# Use the entrypoint script
ENTRYPOINT ["/app/entrypoint.sh"]

# Default command is to run supportproxy
CMD []
