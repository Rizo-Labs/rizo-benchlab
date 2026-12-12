# syntax=docker/dockerfile:1
# Rizo BenchLab central server image (linux/amd64).
#
# Stage 1 builds the Linux (x86-64 + AArch64 helpers) and Windows x64 agent bundles from this source tree, so every
# server image publishes agents that match its own version. Stage 2 is the runtime: hash-locked Python dependencies,
# an unprivileged account, no compilers, no shell access needed at run time.
#
# Build args:
#   SOURCE_COMMIT    commit id recorded in bundle names/manifests (CI passes the git SHA; default "release")
#   SOURCE_DATE_EPOCH  fixes bundle archive timestamps (reproducible bundles)
#   MACOS_BUNDLE_DIR   optional directory (in the build context) holding a prebuilt macOS arm64 bundle + manifest.json

ARG PYTHON_IMAGE=python:3.13.18-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ARG DEBIAN_IMAGE=debian:13.8-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0

FROM ${DEBIAN_IMAGE} AS bundles
ARG SOURCE_COMMIT=release
ARG SOURCE_DATE_EPOCH=315532800
RUN apt-get update -qq \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
      gcc libc6-dev gcc-mingw-w64-x86-64-posix gcc-aarch64-linux-gnu libc6-dev-arm64-cross \
      python3 curl ca-certificates binutils \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY benchcore benchcore
COPY rizobench_agent rizobench_agent
COPY agent agent
COPY scripts/build-agent-bundle.sh scripts/toolchain-licences.sh scripts/
COPY LICENSE NOTICE THIRD-PARTY-NOTICES.md ./
RUN RIZOBENCH_SOURCE_COMMIT="${SOURCE_COMMIT}" SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH}" RIZOBENCH_REQUIRE_AARCH64=1 \
    RIZOBENCH_REQUIRE_LICENCES=1 \
    scripts/build-agent-bundle.sh /bundles all

# Release builds must match the packaged archives before the runtime image can be pushed.
ARG MACOS_BUNDLE_DIR=deploy/docker/no-macos-bundle
ARG RELEASE_ARCHIVE=deploy/docker/no-macos-bundle/README
ARG RELEASE_LABEL
COPY ${MACOS_BUNDLE_DIR} /bundles/macos
COPY ${RELEASE_ARCHIVE} /tmp/release.tar.gz
COPY scripts/verify_release_bundles.py scripts/
RUN if [ -n "$RELEASE_LABEL" ]; then \
      python3 -I scripts/verify_release_bundles.py /tmp/release.tar.gz /bundles "$SOURCE_COMMIT" "$RELEASE_LABEL"; \
    fi

FROM ${PYTHON_IMAGE} AS runtime
LABEL org.opencontainers.image.title="Rizo BenchLab" \
      org.opencontainers.image.description="Self-hosted distributed hardware benchmarking and procurement analysis (server)" \
      org.opencontainers.image.version="2.7.0"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    BENCHLAB_DATA=/data BENCHLAB_HOST=0.0.0.0 BENCHLAB_PORT=8472 \
    BENCHLAB_IMAGE_BUNDLES=/opt/benchlab/bundles
COPY requirements.lock /tmp/requirements.lock
# Debian security updates published after the pinned base image was built; pip is removed after use (its vendored
# copies of urllib3, msgpack and setuptools are not used by the application and only add scanner findings).
RUN apt-get update && apt-get -y --no-install-recommends upgrade && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/requirements.lock \
 && rm /tmp/requirements.lock \
 && python -m pip uninstall -q -y pip \
 && groupadd --system --gid 10001 benchlab \
 && useradd --system --uid 10001 --gid benchlab --home-dir /data --no-create-home --shell /usr/sbin/nologin benchlab \
 && install -d -o benchlab -g benchlab -m 0750 /data
WORKDIR /opt/benchlab
COPY benchlab benchlab
COPY benchcore benchcore
COPY rizobench_agent rizobench_agent
COPY agent agent
COPY static static
COPY LICENSE* NOTICE* THIRD-PARTY-NOTICES.md ./
COPY deploy/docker/entrypoint.sh deploy/docker/seed_bundles.py /opt/benchlab/docker/
COPY deploy/docker/benchlab /usr/local/bin/benchlab
COPY --from=bundles /bundles /opt/benchlab/bundles
RUN chmod 0755 /usr/local/bin/benchlab /opt/benchlab/docker/entrypoint.sh \
 && find /opt/benchlab/bundles/macos -name README -delete \
 && python -I -m compileall -q benchlab benchcore
USER 10001:10001
VOLUME ["/data"]
EXPOSE 8472
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-I", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8472/healthz', timeout=4).status == 200 else 1)"]
ENTRYPOINT ["/opt/benchlab/docker/entrypoint.sh"]
CMD ["serve"]
