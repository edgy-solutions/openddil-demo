# Nisshi 0.9.0, built from source. Local image only: nothing here pushes or tags for a registry.
# Build context: a fresh clone of tag v0.9.0 (see build.sh), with this Dockerfile passed by -f.
FROM rust:1.98-slim-bookworm@sha256:ff521445a372125ed4f76e1453a1f8098f2d05332d1601d30db1c1f62757e730 AS build
# The default build includes memory, s3, gs, sqlite and postgres engines (docs/install.md).
RUN apt-get update && apt-get install -y --no-install-recommends build-essential pkg-config cmake protobuf-compiler libssl-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY . .
RUN cargo build --release --locked
# SBOM from Cargo.lock, CycloneDX. The cargo-cyclonedx version is pinned. It writes one SBOM per workspace crate;
# the one kept is the nisshi crate's (nisshi/Cargo.toml), which builds the nisshi binary. cp fails if it is missing.
RUN cargo install --locked cargo-cyclonedx --version 0.5.7 \
    && cargo cyclonedx --format json --spec-version 1.5 --override-filename nisshi-0.9.0.cdx \
    && cp nisshi/nisshi-0.9.0.cdx.json /nisshi-0.9.0.cdx.json
RUN cp target/release/nisshi /nisshi

FROM debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libssl3 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /nisshi /usr/local/bin/nisshi
COPY --from=build /nisshi-0.9.0.cdx.json /usr/share/nisshi/nisshi-0.9.0.cdx.json
ENTRYPOINT ["/usr/local/bin/nisshi"]
