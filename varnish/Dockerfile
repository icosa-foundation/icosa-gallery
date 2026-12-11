# Build the VMOD against the same Varnish release that loads it.
FROM docker.io/library/varnish:6.0.18@sha256:412bf6f34c06301334c194a41a3560c520f8e71604b3cf69bb8db25e8ab232b7 AS varnish_base

FROM varnish_base AS build
RUN apt-get update && apt-get install -y --no-install-recommends \
    automake ca-certificates git libtool make python3-docutils "varnish-dev=$(dpkg-query -W -f='${Version}' varnish)"

WORKDIR /tmp/libvmod-dynamic
# Pinned revision of the module's Varnish 6.0 branch.
RUN git init -q && \
    git fetch --depth=1 https://github.com/nigoroll/libvmod-dynamic.git 17c1fea935a2e2bc51c323069c66a77b6529d6ef && \
    git checkout --detach FETCH_HEAD && \
    ./autogen.sh && ./configure && make

FROM varnish_base
COPY --from=build /tmp/libvmod-dynamic/src/.libs/libvmod_dynamic.so /usr/lib/varnish/vmods/
