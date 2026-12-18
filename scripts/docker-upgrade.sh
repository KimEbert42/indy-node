#!/bin/bash
# Performs a Docker image swap for a compose-managed indy-node service:
# rewrite the compose file's `image:` to the target, pull, recreate, poll for
# health, and roll the compose file + container back on failure.
#
# Run this from the OPERATOR's side - on the host, or from a container that
# mounts the compose project directory and /var/run/docker.sock - never from
# inside the indy-node container itself (see
# ai/plans/current/20261124-docker-upgrade-option-b-watcher.md for why: the
# node process must never be the thing recreating its own container).
#
# Usage: docker-upgrade.sh <target-image> [upgrade-entry] [compose-dir] [health-timeout]
set -e

TARGET_IMAGE="$1"
UPGRADE_ENTRY="${2:-indy-node}"
COMPOSE_DIR="${3:-/opt/indy-node}"
HEALTH_TIMEOUT="${4:-30}"
ROLLBACK_TAG="indy-node-rollback"

if [ -z "$TARGET_IMAGE" ]; then
    echo "ERROR: target image required. Usage: $0 <target-image> [upgrade-entry] [compose-dir] [health-timeout]" >&2
    exit 1
fi

_compose_path() {
    for name in docker-compose.yaml docker-compose.yml; do
        if [ -f "$COMPOSE_DIR/$name" ]; then
            echo "$COMPOSE_DIR/$name"
            return 0
        fi
    done
    echo "ERROR: no docker-compose.yaml/yml found in $COMPOSE_DIR" >&2
    return 1
}

# Rewrite the `image:` line of $2 (service name) in the compose file at $1 to
# $3. `docker compose up` resolves the image strictly from the compose file,
# so both the initial swap and reverting on rollback require this file to
# actually be rewritten - re-tagging an image locally has no effect on what
# compose will run on its own.
_set_compose_service_image() {
    local compose_path="$1" service="$2" image="$3"
    awk -v svc="$service" -v img="$image" '
        BEGIN { in_block = 0; done = 0 }
        {
            if ($0 ~ "^[ \t]*" svc ":[ \t]*$") { in_block = 1; print; next }
            if (in_block && !done && $0 ~ "^[ \t]+image:[ \t]*") {
                match($0, /^[ \t]+image:[ \t]*/)
                prefix = substr($0, 1, RLENGTH)
                print prefix img
                done = 1
                next
            }
            if (in_block && $0 ~ "^[^ \t]") { in_block = 0 }
            print
        }
        END { exit (done ? 0 : 1) }
    ' "$compose_path" > "$compose_path.tmp" && mv "$compose_path.tmp" "$compose_path"
}

COMPOSE_PATH=$(_compose_path) || exit 1

echo "Checking Docker availability..."
docker info > /dev/null 2>&1 || { echo "ERROR: Docker is not available. Ensure Docker Engine is installed and running."; exit 1; }

echo "Saving current image for rollback..."
CURRENT_IMAGE=$(docker inspect --format '{{.Config.Image}}' "$UPGRADE_ENTRY" 2>/dev/null || true)
CURRENT_DIGEST=$(docker inspect --format '{{.Image}}' "$UPGRADE_ENTRY" 2>/dev/null || true)
if [ -n "$CURRENT_DIGEST" ]; then
    docker tag "$CURRENT_DIGEST" "$ROLLBACK_TAG" 2>/dev/null || true
    echo "Saved current image $CURRENT_IMAGE as rollback target"
fi

echo "Rewriting ${COMPOSE_PATH} to target image ${TARGET_IMAGE}..."
_set_compose_service_image "$COMPOSE_PATH" "$UPGRADE_ENTRY" "$TARGET_IMAGE" || {
    echo "ERROR: could not find 'image:' for service '$UPGRADE_ENTRY' in $COMPOSE_PATH" >&2
    exit 1
}

echo "Pulling ${TARGET_IMAGE}..."
if ! docker compose --project-directory "$COMPOSE_DIR" pull "$UPGRADE_ENTRY"; then
    echo "ERROR: pull failed for ${TARGET_IMAGE}. Reverting compose file, leaving running container untouched."
    if [ -n "$CURRENT_IMAGE" ]; then
        _set_compose_service_image "$COMPOSE_PATH" "$UPGRADE_ENTRY" "$CURRENT_IMAGE"
    fi
    exit 1
fi

echo "Restarting container..."
if ! docker compose --project-directory "$COMPOSE_DIR" up -d --force-recreate "$UPGRADE_ENTRY"; then
    echo "ERROR: 'up --force-recreate' failed. Reverting compose file."
    if [ -n "$CURRENT_IMAGE" ]; then
        _set_compose_service_image "$COMPOSE_PATH" "$UPGRADE_ENTRY" "$CURRENT_IMAGE"
        docker compose --project-directory "$COMPOSE_DIR" up -d --force-recreate "$UPGRADE_ENTRY" || true
    fi
    exit 1
fi

echo "Waiting for container to become healthy..."
end=$((SECONDS + HEALTH_TIMEOUT))
while [ $SECONDS -lt $end ]; do
    STATUS=$(docker inspect --format '{{.State.Status}}' "$UPGRADE_ENTRY" 2>/dev/null || echo "missing")
    if [ "$STATUS" = "running" ]; then
        echo "Container $UPGRADE_ENTRY is running on $TARGET_IMAGE"
        exit 0
    elif [ "$STATUS" = "created" ] || [ "$STATUS" = "restarting" ] || [ "$STATUS" = "missing" ]; then
        sleep 2
    else
        echo "ERROR: Container $UPGRADE_ENTRY is in unexpected state: $STATUS"
        break
    fi
done

echo "WARNING: Health check failed within ${HEALTH_TIMEOUT}s"

if [ -n "$CURRENT_IMAGE" ]; then
    echo "Attempting rollback to $CURRENT_IMAGE..."
    docker tag "$ROLLBACK_TAG" "$CURRENT_IMAGE" 2>/dev/null || true
    _set_compose_service_image "$COMPOSE_PATH" "$UPGRADE_ENTRY" "$CURRENT_IMAGE"
    docker compose --project-directory "$COMPOSE_DIR" up -d --force-recreate "$UPGRADE_ENTRY"
    echo "Rollback initiated. Check container status with: docker compose --project-directory $COMPOSE_DIR ps"
else
    echo "ERROR: No rollback image available. Manual intervention required."
fi

exit 1
