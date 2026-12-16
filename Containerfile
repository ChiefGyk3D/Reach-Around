# SPDX-License-Identifier: Apache-2.0
# Reach Around image. Builds with Docker and Podman, runs rootless, needs no socket.
#
#   build:  podman build -f Containerfile -t reach-around .
#   run:    podman run --rm --read-only --cap-drop ALL \
#             --security-opt no-new-privileges:true --tmpfs /tmp \
#             -v ./examples/instance:/config:ro -v ./out:/out \
#             reach-around build --config /config/site.yaml --out /out
#
# Base: python:3.13-slim, pinned by the multi-architecture index digest.
# To bump it, pull the new tag, copy the index digest here, and rebuild.
ARG PYTHON_IMAGE=docker.io/library/python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

# ---- builder: hashed installs into a virtualenv ----
FROM ${PYTHON_IMAGE} AS builder
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"
WORKDIR /src
COPY requirements.txt requirements-build.txt ./
# Every dependency, runtime and build backend, is installed by hash.
RUN pip install --require-hashes -r requirements-build.txt \
 && pip install --require-hashes -r requirements.txt
COPY pyproject.toml README.md ./
COPY src ./src
# Dependencies are already installed and verified; install only this package.
RUN pip install --no-deps --no-build-isolation .

# ---- runtime: venv only, fixed non-root user ----
FROM ${PYTHON_IMAGE}
LABEL org.opencontainers.image.title="reach-around" \
      org.opencontainers.image.description="Build a static link page from a validated config." \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.source="https://github.com/ChiefGyk3D/Reach-Around"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:${PATH}"
# The base image (checked 2026-11-09) still ships zlib1g 1:1.3.dfsg+really1.3.1-1+b1, which
# the image scanner flags (CVE-2026-76844, CVE-2026-85091, CVE-2026-27171). Debian
# fixed them in trixie-security; take that build until the base image has it, then
# remove this step.
# The base image (checked 2026-11-21, index digest above) still ships libc6 and
# libc-bin 2.41-12+deb13u4; the scanner flags them and Debian fixed them in
# 2.41-12+deb13u5. Take that build until the base image has it, then remove
# libc6 and libc-bin from this step.
# The base image (checked 2026-11-28, index digest above) still ships libzstd1
# 1.5.7+dfsg-1, which the image scanner flags; Debian fixed it in
# 1.5.7+dfsg-1+deb13u1. Take that build until the base image has it, then remove
# libzstd1 from this step.
# The base image (checked 2026-11-28, index digest above) still ships passwd and
# login.defs 1:4.17.4-2, which the image scanner flags; Debian fixed both in
# 1:4.17.4-2+deb13u1 and replaced that build on 2026-12-15 with 1:4.17.5-0+deb13u1
# (CVE-2026-150246), removing the older one from the archive (#1251; owner
# approved the exception to the 7-day hold on 2026-12-15). Take those builds until
# the base image has them, then remove passwd and login.defs from this step.
# The base image (checked 2026-12-06, index digest above) still ships libssl3t64,
# openssl and openssl-provider-legacy 3.5.9-1~deb13u1, which the image scanner
# flags; Debian fixed them in 3.5.10-1~deb13u1. Take those builds until the base
# image has them, then remove libssl3t64, openssl and openssl-provider-legacy
# from this step.
# The base image (checked 2026-12-09, index digest above) still ships libc6 and
# libc-bin 2.41-12+deb13u5, which the image scanner flags as HIGH; Debian fixed them in
# 2.41-12+deb13u6. Take that build until the base image has it, then remove libc6 and
# libc-bin from this step.
# Retry transient apt failures.
RUN for attempt in 1 2 3; do \
      if apt-get update && apt-get install -y --no-install-recommends --only-upgrade \
        zlib1g=1:1.3.dfsg+really1.3.1-1+deb13u1 \
        libc6=2.41-12+deb13u6 \
        libc-bin=2.41-12+deb13u6 \
        libzstd1=1.5.7+dfsg-1+deb13u1 \
        passwd=1:4.17.5-0+deb13u1 \
        login.defs=1:4.17.5-0+deb13u1 \
        libssl3t64=3.5.10-1~deb13u1 \
        openssl=3.5.10-1~deb13u1 \
        openssl-provider-legacy=3.5.10-1~deb13u1; then \
        break; \
      fi; \
      if [ "$attempt" -eq 3 ]; then exit 1; fi; \
      sleep "$attempt"; \
    done \
 && rm -rf /var/lib/apt/lists/*
RUN groupadd --gid 10001 reach \
 && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin reach \
 && mkdir /config /out \
 && chown 10001:10001 /out
COPY --from=builder /opt/venv /opt/venv
# The runtime never installs anything: drop pip, setuptools and wheel from the
# base image and from the venv. They bundle libraries (urllib3, msgpack) that
# the image scanner flags and that nothing here uses.
RUN /usr/local/bin/python -m pip uninstall --yes pip setuptools wheel \
 && rm -rf /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.* \
           /usr/local/lib/python3*/site-packages/pip* \
           /usr/local/lib/python3*/site-packages/setuptools* \
           /usr/local/lib/python3*/site-packages/pkg_resources \
           /usr/local/lib/python3*/site-packages/wheel* \
 && rm -rf /opt/venv/bin/pip /opt/venv/bin/pip3 /opt/venv/bin/pip3.* \
           /opt/venv/lib/python3*/site-packages/pip* \
           /opt/venv/lib/python3*/site-packages/setuptools* \
           /opt/venv/lib/python3*/site-packages/pkg_resources \
           /opt/venv/lib/python3*/site-packages/_distutils_hack \
           /opt/venv/lib/python3*/site-packages/distutils-precedence.pth
USER 10001:10001
WORKDIR /out
# Writable paths at run time are /out (the site) and /tmp (a tmpfs); the root
# filesystem can be read-only. /config is mounted read-only by the caller.
VOLUME ["/out"]
ENTRYPOINT ["reach-around"]
CMD ["--help"]
