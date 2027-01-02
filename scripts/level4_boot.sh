#!/usr/bin/env bash
# For the isolated release job only. Start a fresh store on each attempt and
# never pass a failed readiness probe to the application install step.
set -euo pipefail

image=ghcr.io/getumbrel/umbrelos:2.0.2
container=umbrelos-test

wait_for_registry() {
    local deadline=$((SECONDS + 120))
    while ((SECONDS < deadline)); do
        if timeout -k 2 12 docker exec "$container" umbreld client appStore.registry.query >/dev/null 2>&1; then
            echo "umbreld registry ready"
            return 0
        fi
        sleep 2
    done
    echo "::warning::umbreld registry unavailable on boot $1"
    # Report only daemon and unit states. Logs and registry bodies can include private data.
    timeout -k 2 10 docker inspect -f 'container={{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}}' "$container" 2>/dev/null || echo "Container status unavailable"
    local unit state
    for unit in docker umbrel umbreld; do
        state=$(timeout -k 2 10 docker exec "$container" systemctl is-active "$unit" 2>/dev/null || true)
        case "$state" in
            active|inactive|failed|activating|deactivating|reloading|maintenance) ;;
            *) state=unavailable ;;
        esac
        printf '%s unit %s\n' "$unit" "$state"
    done
    return 1
}

docker pull "$image"
for boot in 1 2; do
    docker run -d --name "$container" \
        --privileged \
        --network host \
        --cgroupns=host \
        -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
        -v /data \
        "$image" /sbin/init
    if wait_for_registry "$boot"; then
        exit 0
    fi
    docker rm -f -v "$container"
done
echo "::error::Failed both fresh umbrelOS boots before application installation."
exit 1
