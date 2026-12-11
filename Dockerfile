# greed-compute API: Rust server + Python workers jailed with nsjail.
# Built for linux/arm64 (Oracle Ampere) and amd64 alike.

FROM rust:1-bookworm AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY src src
COPY docs/cuntext docs/cuntext
RUN cargo build --release

# Debian has no nsjail package; build the pinned release.
FROM debian:bookworm AS nsjail
RUN apt-get update && apt-get install -y --no-install-recommends \
    git ca-certificates autoconf bison flex gcc g++ libprotobuf-dev libnl-route-3-dev \
    libtool make pkg-config protobuf-compiler
RUN git clone --depth 1 -b 3.4 https://github.com/google/nsjail /nsjail && make -C /nsjail -j"$(nproc)"

FROM python:3.12-slim-bookworm
RUN apt-get update \
 && apt-get install -y --no-install-recommends libprotobuf32 libnl-route-3-200 ca-certificates fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*
COPY --from=nsjail /nsjail/nsjail /usr/local/bin/nsjail
# Packages every session can import. Workers can't pip from inside the jail (no
# network); install_packages fetches wheels on the host side instead.
RUN pip install --no-cache-dir numpy pandas matplotlib scikit-learn scipy dill \
    requests httpx beautifulsoup4 lxml \
 && python -c "import matplotlib.pyplot"  # build the font cache once
WORKDIR /app
COPY --from=build /src/target/release/greed-compute /app/greed-compute
COPY sandbox /app/sandbox
ENV GREED_PYTHON=/usr/local/bin/python3 \
    GREED_DB_PATH=/data/greed-compute.db \
    GREED_CHECKPOINT_DIR=/data/checkpoints \
    RUST_LOG=greed_compute=info,tower_http=info
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/v1/health')"
CMD ["/app/greed-compute"]
