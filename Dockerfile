# syntax=docker/dockerfile:1.7
#
# CADBridge container image. Runs as a non-root user (uid 10001).
#
#   docker build -t cadbridge .                               # DXF only (DWG_CONVERTER=none)
#   docker build -t cadbridge:libredwg --target libredwg .    # + LibreDWG dwg2dxf, built from source
#
# For the ODA File Converter, see docker/oda.Dockerfile (you download ODA yourself
# and accept its license; it cannot be bundled here).

ARG PYTHON_VERSION=3.12

# --- Python dependencies ---------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --upgrade pip \
 && /opt/venv/bin/pip install .

# --- Runtime -----------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim AS runtime
# Fonts are needed to render drawing text in previews.
RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*
RUN groupadd --system --gid 10001 cadbridge \
 && useradd --system --uid 10001 --gid cadbridge --home-dir /home/cadbridge --create-home \
      --shell /usr/sbin/nologin cadbridge \
 && install -d -o cadbridge -g cadbridge -m 0700 /var/cache/cadbridge /var/lib/cadbridge
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOST=0.0.0.0 \
    PORT=8000 \
    CACHE_DIR=/var/cache/cadbridge \
    MPLCONFIGDIR=/tmp/matplotlib \
    XDG_CACHE_HOME=/tmp/.cache
USER 10001:10001
WORKDIR /home/cadbridge
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT', '8000'), timeout=4)"]
CMD ["python", "-m", "cadbridge.server"]

# --- Optional: LibreDWG (GPLv3) built from the GNU source release --------------------
FROM python:${PYTHON_VERSION}-slim AS libredwg-build
ARG LIBREDWG_VERSION=0.13.3
# Optional: pin the tarball's SHA-256 (see https://ftp.gnu.org/gnu/libredwg/).
ARG LIBREDWG_SHA256=""
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential ca-certificates curl xz-utils \
 && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL "https://ftp.gnu.org/gnu/libredwg/libredwg-${LIBREDWG_VERSION}.tar.xz" -o /tmp/libredwg.tar.xz \
 && if [ -n "${LIBREDWG_SHA256}" ]; then echo "${LIBREDWG_SHA256}  /tmp/libredwg.tar.xz" | sha256sum -c -; fi \
 && tar -xJf /tmp/libredwg.tar.xz -C /tmp \
 && cd "/tmp/libredwg-${LIBREDWG_VERSION}" \
 && ./configure --prefix=/opt/libredwg --disable-bindings --disable-static LDFLAGS="-Wl,-rpath,/opt/libredwg/lib" \
 && make -j"$(nproc)" \
 && make install

FROM runtime AS libredwg
COPY --from=libredwg-build /opt/libredwg /opt/libredwg
ENV PATH=/opt/libredwg/bin:$PATH \
    DWG_CONVERTER=libredwg

# --- Default target: the plain runtime image -------------------------------------------
FROM runtime AS default
