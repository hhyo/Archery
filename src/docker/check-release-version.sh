#!/usr/bin/env bash
# Run from the repository root. Registry checks are read-only; never publish.
set -euo pipefail

mode="$1"
tag="$2"
if [[ "$tag" != v?* ]]; then
    echo "Expected a version tag starting with v, got: $tag" >&2
    exit 1
fi
expected="${tag#v}"

case "$mode" in
    source)
        actual="$(python -c 'from archery import display_version; print(display_version)')"
        if [[ "$actual" != "$expected" ]]; then
            echo "Application version $actual does not match tag $tag" >&2
            exit 1
        fi
        actual="$(docker compose -f src/docker-compose/docker-compose.yml config --format json |
            python -c 'import json, sys; print(json.load(sys.stdin)["services"]["archery"]["image"])')"
        if [[ "$actual" != "hhyo/archery:$tag" ]]; then
            echo "Compose image $actual does not match tag $tag" >&2
            exit 1
        fi
        ;;
    image)
        actual="$(docker run --rm --entrypoint /bin/bash "$3" -ec \
            'cd /opt/archery; source /opt/venv4archery/bin/activate; python -c "from archery import display_version; print(display_version)"')"
        if [[ "$actual" != "$expected" ]]; then
            echo "Built image version $actual does not match tag $tag" >&2
            exit 1
        fi
        ;;
    registry)
        # Stop on any existing numbered tag, including a partial earlier publication.
        # Only a clear missing-manifest response permits a new push.
        for repo in hhyo/archery ghcr.io/hhyo/archery; do
            if output="$(docker manifest inspect "$repo:$tag" 2>&1)"; then
                echo "Version already exists: $repo:$tag" >&2
                exit 1
            fi
            if ! grep -Eiq 'manifest unknown|no such manifest' <<< "$output"; then
                echo "Could not confirm version is absent: $repo:$tag" >&2
                exit 1
            fi
        done
        ;;
    *)
        echo "Usage: $0 source TAG | image TAG IMAGE | registry TAG" >&2
        exit 2
        ;;
esac
echo "Version check ($mode): $tag"
