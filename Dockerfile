ARG BASE_IMAGE=indy-node-base:latest
FROM ${BASE_IMAGE}

# The exact reference this image is published under (e.g.
# ghcr.io/hyperledger/indy-node:1.15.0), passed by CI as the same tag it is
# about to push. Lets a running node compare itself against a Docker
# POOL_UPGRADE's target image without ever needing docker.sock - see
# ai/plans/current/20261124-docker-upgrade-option-b-watcher.md.
ARG IMAGE_REF=""
ENV INDY_NODE_IMAGE_REF=${IMAGE_REF}

RUN groupadd -r indy --gid 1000 && useradd -r -g indy --uid 1000 -m indy

WORKDIR /app
COPY . .

RUN mkdir -p /var/lib/indy /etc/indy /var/log/indy && \
    pip3 install --no-deps . && \
    pip3 install --no-deps .[tests] && \
    chown -R indy:indy /app /var/lib/indy /etc/indy /var/log/indy

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

USER indy

ENTRYPOINT ["/entrypoint.sh"]
