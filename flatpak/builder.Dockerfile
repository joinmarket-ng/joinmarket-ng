# =============================================================================
# Toolchain for reproducible Flatpak release builds (scripts/build-flatpak.sh).
# The flatpak and flatpak-builder versions change the exported OSTree commit,
# so they are pinned through the base image digest and Debian archive snapshot.
# Update with: ./scripts/update-base-images.sh
# =============================================================================
ARG PYTHON_VERSION=3.14
ARG PYTHON_SLIM_DIGEST=sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e

# Debian archive snapshot (snapshot.debian.org) that apt resolves against.
# See scripts/docker-apt-install.sh.
ARG DEBIAN_SNAPSHOT=20261215T025209Z

FROM python:${PYTHON_VERSION}-slim@${PYTHON_SLIM_DIGEST}

ARG DEBIAN_SNAPSHOT
RUN --mount=type=bind,source=scripts/docker-apt-install.sh,target=/tmp/docker-apt-install.sh \
    sh /tmp/docker-apt-install.sh \
    binutils \
    ca-certificates \
    elfutils \
    flatpak \
    flatpak-builder \
    git \
    librsvg2-common \
    patch \
    unzip \
    xz-utils \
    zstd

# Builds run unprivileged; the runtime cache volume inherits this ownership.
RUN useradd --create-home builder && \
    install -d -o builder -g builder /var/cache/jmng-flatpak /out
USER builder
WORKDIR /home/builder
