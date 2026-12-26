#!/usr/bin/env bash
# Run on the Compose host after the batch finishes.
set -euo pipefail
cd "$(dirname "$0")"

services=$(docker compose ps --status running --services)

# Clear the inner cache first so Varnish cannot refill from stale responses.
if grep -qx redis <<< "$services"; then
    echo "Clearing Django response caches in Redis"
    docker compose exec -T redis sh -ec '
        set -o pipefail
        for pattern in ":1:view_cache_*" ":1:views.decorators.cache.cache_page.*"; do
            redis-cli -e --scan --pattern "$pattern" |
                tr "\n" "\0" | xargs -0 -r -n 500 redis-cli -e UNLINK >/dev/null
        done
    '
else
    echo "Skipping Redis (service not running)"
fi

if grep -qx varnish <<< "$services"; then
    echo "Invalidating Varnish responses"
    docker compose exec -T varnish varnishadm ban 'obj.http.X-Url ~ .'
else
    echo "Skipping Varnish (service not running)"
fi
