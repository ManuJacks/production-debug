# =============================================================================
# Stage 1 — Go tools
# Builds the bundled Go tools from their tagged sources with the current Go
# toolchain and patched dependencies (docker/build-go-tools.sh explains why).
# Runs on the build platform and cross-compiles, so arm64 needs no emulation.
# Each version must match the commit pinned in the script.
# =============================================================================
FROM --platform=$BUILDPLATFORM golang:1.27.5-trixie@sha256:0927a69e8e51ee2a7c8a9eebd81faf0dc9b363f3192a7e84f8c9b41635565f3c AS gotools

ARG TARGETARCH
# kubectl follows the cluster's minor version.
ARG KUBECTL_VER="v1.37.4"
ARG HELM_VER="v3.22.2"
ARG K9S_VER="v0.60.0"
ARG STERN_VER="v1.35.0"
ARG KUBECTX_VER="v0.11.0"
ARG NEAT_VER="v2.0.4"
ARG TREE_VER="v0.6.0"
ARG GRPCURL_VER="v1.9.4"
ARG CURLIE_VER="v1.8.2"

COPY docker/build-go-tools.sh /usr/local/bin/build-go-tools.sh
RUN build-go-tools.sh

# =============================================================================
# Stage 2 — builder
# Compiles all Perl XS modules, builds Python venvs, and downloads the static
# binaries whose upstream releases are current (crictl, etcdctl, etcdutl).
# Nothing from this stage's build toolchain reaches the final image.
# =============================================================================
FROM debian:trixie-slim AS builder

ENV DEBIAN_FRONTEND=noninteractive

# Build toolchain + runtime Perl interpreter + Python venv support
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    perl \
    cpanminus \
    gcc \
    make \
    libssl-dev \
    zlib1g-dev \
    libpcap-dev \
    libreadline-dev \
    python3 \
    python3-pip \
    python3-venv \
    && rm -rf /var/lib/apt/lists/*

# ---------------------------------------------------------------------------
# Release binary versions (pinned — override at build time with --build-arg).
# crictl 1.38 is used because 1.37.0 is the only 1.37 release and carries
# fixed Go vulnerabilities; it speaks the same CRI v1 API.
# ---------------------------------------------------------------------------
ARG CRICTL_VER="v1.38.0"
ARG ETCD_VER="v3.7.5"

# Download the release binaries into /opt/bins, sha256-verified, extracted
# directly to avoid leaving tarballs in the layer.
RUN set -eux; \
    ARCH=$(dpkg --print-architecture); \
    mkdir -p /opt/bins; \
    \
    # 1. crictl
    CRICTL_FILE="crictl-${CRICTL_VER}-linux-${ARCH}.tar.gz"; \
    curl -fsSL "https://github.com/kubernetes-sigs/cri-tools/releases/download/${CRICTL_VER}/${CRICTL_FILE}" \
      -o "/tmp/${CRICTL_FILE}"; \
    curl -fsSL "https://github.com/kubernetes-sigs/cri-tools/releases/download/${CRICTL_VER}/${CRICTL_FILE}.sha256" \
      -o /tmp/crictl.sha256; \
    echo "$(awk '{print $1}' /tmp/crictl.sha256)  /tmp/${CRICTL_FILE}" | sha256sum --check; \
    tar -xz -C /opt/bins -f "/tmp/${CRICTL_FILE}" crictl; \
    rm -f "/tmp/${CRICTL_FILE}" /tmp/crictl.sha256; \
    \
    # 2. etcdctl + etcdutl (server binary intentionally excluded)
    ETCD_FILE="etcd-${ETCD_VER}-linux-${ARCH}.tar.gz"; \
    curl -fsSL "https://github.com/etcd-io/etcd/releases/download/${ETCD_VER}/${ETCD_FILE}" \
      -o "/tmp/${ETCD_FILE}"; \
    curl -fsSL "https://github.com/etcd-io/etcd/releases/download/${ETCD_VER}/SHA256SUMS" \
      | grep " ${ETCD_FILE}\$" | sed "s| ${ETCD_FILE}\$| /tmp/${ETCD_FILE}|" | sha256sum --check; \
    tar -xz --strip-components=1 -C /opt/bins -f "/tmp/${ETCD_FILE}" \
      "etcd-${ETCD_VER}-linux-${ARCH}/etcdctl" \
      "etcd-${ETCD_VER}-linux-${ARCH}/etcdutl"; \
    rm -f "/tmp/${ETCD_FILE}"; \
    \
    chmod +x /opt/bins/*

# ---------------------------------------------------------------------------
# Compile Perl CPAN XS modules into an isolated vendor prefix.
# cpanm -l /opt/perl-vendor installs into:
#   /opt/perl-vendor/lib/perl5/           (pure-Perl modules)
#   /opt/perl-vendor/lib/perl5/<archname> (compiled XS .so files)
# gcc + libssl-dev + zlib1g-dev + libpcap-dev + libreadline-dev are required here
# but will NOT be present in the final image.
# ---------------------------------------------------------------------------
RUN cpanm --notest --quiet -l /opt/perl-vendor \
    JSON::XS \
    LWP::UserAgent \
    LWP::Protocol::https \
    Net::DNS \
    Net::Ping \
    IO::Socket::SSL \
    Net::SNMP \
    Net::Pcap \
    Net::Whois::Raw \
    Term::ReadLine::Gnu \
    && rm -rf ~/.cpanm/work/* \
    # Record the arch-specific lib dir so the final stage can set PERL5LIB correctly
    && perl -MConfig -e \
       'print "/opt/perl-vendor/lib/perl5:/opt/perl-vendor/lib/perl5/$Config{archname}\n"' \
       > /opt/perl-vendor/.perl5lib

# ---------------------------------------------------------------------------
# Build Python venvs from requirements files.
# The complete, self-contained venvs are copied to the final image — no pip
# or compiler needed there, so pip is removed from them after the install
# (trivy flags the setuptools version pip records for its vendored code).
# ---------------------------------------------------------------------------
COPY mcp/requirements.txt /tmp/mcp-requirements.txt
COPY mcp/requirements-nettools.txt /tmp/requirements-nettools.txt

RUN python3 -m venv /opt/mcp-venv && \
    /opt/mcp-venv/bin/pip install --no-cache-dir --upgrade pip && \
    /opt/mcp-venv/bin/pip install --no-cache-dir -r /tmp/mcp-requirements.txt && \
    /opt/mcp-venv/bin/pip uninstall -y pip

RUN python3 -m venv /opt/nettools-venv && \
    /opt/nettools-venv/bin/pip install --no-cache-dir --upgrade pip && \
    /opt/nettools-venv/bin/pip install --no-cache-dir -r /tmp/requirements-nettools.txt && \
    /opt/nettools-venv/bin/pip uninstall -y pip


# =============================================================================
# Stage 3 — final image
# Runtime-only packages.  No compiler, no -dev headers, no build tools.
# gcc, make, libssl-dev, libpcap-dev, libreadline-dev are absent here.
# =============================================================================
FROM debian:trixie-slim

LABEL org.opencontainers.image.title="production-debug" \
      org.opencontainers.image.description="Ephemeral, safe-by-default Kubernetes and Linux triage container for production incident diagnostics." \
      org.opencontainers.image.source="https://github.com/ManuJacks/production-debug" \
      org.opencontainers.image.documentation="https://github.com/ManuJacks/production-debug/blob/main/README.md" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.vendor="ManuJacks" \
      org.opencontainers.image.authors="ManuJacks" \
      maintainer="ManuJacks <https://github.com/ManuJacks/production-debug>" \
      io.modelcontextprotocol.server.name="io.github.manujacks/production-debug"

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    TERM=xterm-256color \
    INCIDENT_LOG_DIR=/tmp/incident-bundle

# Runtime apt packages — no build toolchain. The upgrade takes security fixes
# released since the base image was built.
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    # Core utilities
    ca-certificates \
    curl \
    wget \
    gnupg \
    lsb-release \
    apt-transport-https \
    tmux \
    jq \
    less \
    ripgrep \
    # DNS & network diagnostics
    bind9-dnsutils \
    iproute2 \
    net-tools \
    tcpdump \
    iperf3 \
    nmap \
    mtr-tiny \
    socat \
    traceroute \
    conntrack \
    openssl \
    # System observation
    htop \
    strace \
    lsof \
    tree \
    vim \
    git \
    bsdextrautils \
    # Python interpreter (runs pre-built venvs copied from builder)
    python3 \
    # Connectivity & port testing
    netcat-openbsd \
    iputils-arping \
    fping \
    ipcalc \
    # Namespace entry (K8s pod netns debugging)
    util-linux \
    # Protocol dissection & stream reassembly
    tshark \
    ngrep \
    tcpflow \
    # TLS/SSL auditing
    sslscan \
    # NIC / driver statistics
    ethtool \
    # Node-level firewall & service-proxy inspection (requires NET_ADMIN at runtime)
    iptables \
    ipvsadm \
    # Perl interpreter (no compiler — XS modules pre-compiled in builder)
    perl \
    perl-doc \
    # Shared runtime libs required by compiled CPAN XS modules:
    #   Net::Pcap → libpcap0.8t64
    #   IO::Socket::SSL / LWP::Protocol::https → libssl3t64 (already pulled by openssl)
    #   Term::ReadLine::Gnu → libreadline8t64
    libpcap0.8t64 \
    libreadline8t64 \
    && rm -rf /var/lib/apt/lists/*

# Install Azure CLI (apt-based Microsoft repo — no compilation needed).
# Microsoft publishes no trixie repository yet. Its bookworm package bundles
# its own Python and needs only base libraries trixie provides, so use that.
RUN mkdir -p /etc/apt/keyrings && \
    curl -sLS https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor -o /etc/apt/keyrings/microsoft.gpg && \
    chmod go+r /etc/apt/keyrings/microsoft.gpg && \
    AZ_DIST=bookworm && \
    ARCH=$(dpkg --print-architecture) && \
    echo "deb [arch=${ARCH} signed-by=/etc/apt/keyrings/microsoft.gpg] https://packages.microsoft.com/repos/azure-cli/ ${AZ_DIST} main" > /etc/apt/sources.list.d/azure-cli.list && \
    apt-get update && apt-get install -y --no-install-recommends azure-cli && \
    rm -rf /var/lib/apt/lists/*

# ---------------------------------------------------------------------------
# Import artifacts from builder — compiler never touches this stage
# ---------------------------------------------------------------------------

# Pre-verified static binaries → system PATH
COPY --from=builder /opt/bins/ /usr/local/bin/
COPY --from=gotools /opt/bins/ /usr/local/bin/

# Pre-compiled Perl vendor library (pure-Perl + XS .so files)
COPY --from=builder /opt/perl-vendor /opt/perl-vendor

# Set PERL5LIB using the arch-specific path recorded by the builder.
# /etc/profile.d/ covers login shells; ENV covers non-interactive exec.
ENV PERL5LIB=/opt/perl-vendor/lib/perl5
RUN PERL5LIB_FULL=$(cat /opt/perl-vendor/.perl5lib | tr -d '\n') && \
    printf 'export PERL5LIB=%s\n' "${PERL5LIB_FULL}" > /etc/profile.d/perl-vendor.sh && \
    printf 'PERL5LIB=%s\n' "${PERL5LIB_FULL}" >> /etc/environment

# Pre-built Python venvs (all native extensions already compiled in builder)
COPY --from=builder /opt/mcp-venv /opt/mcp-venv
COPY --from=builder /opt/nettools-venv /opt/nettools-venv
ENV PATH="/opt/nettools-venv/bin:$PATH"

# ---------------------------------------------------------------------------
# Non-root debug user
# ---------------------------------------------------------------------------
RUN useradd -u 10001 -m -s /bin/bash debuguser && \
    mkdir -p /tmp/incident-bundle && \
    chown -R debuguser:debuguser /tmp/incident-bundle

# ---------------------------------------------------------------------------
# MCP server application
# ---------------------------------------------------------------------------
WORKDIR /app
COPY mcp/ /app/mcp/
COPY production_debug/ /app/production_debug/
ENV PRODUCTION_DEBUG_HOME=/app

# Bundled incident diagnostic scripts
COPY scripts/ /usr/local/bin/
RUN chmod +x /usr/local/bin/*.sh && \
    ln -s /usr/local/bin/launch-tmux-triage.sh /usr/local/bin/k8s-debug-tmux && \
    ln -s /usr/local/bin/node-shell.sh /usr/local/bin/node-shell && \
    ln -s /usr/local/bin/collect-audit-log.sh /usr/local/bin/collect-audit-log

# Container entrypoint
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

USER 10001
WORKDIR /home/debuguser

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["/bin/bash"]
