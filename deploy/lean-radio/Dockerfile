FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN printf '#!/bin/sh\nexit 101\n' >/usr/sbin/policy-rc.d && chmod +x /usr/sbin/policy-rc.d \
 && apt-get update \
 && apt-get install -y --no-install-recommends icecast2 liquidsoap python3 ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN mkdir -p /state && chown 65534:65534 /state
WORKDIR /app
COPY --chmod=0644 icecast.py adapter.py fallback.liq select_track.py ./
USER 65534:65534
