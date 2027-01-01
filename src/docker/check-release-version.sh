#!/usr/bin/env bash
# Run from the repository root. No registry credentials or publication.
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
    *)
        echo "Usage: $0 source TAG | image TAG IMAGE" >&2
        exit 2
        ;;
esac
echo "Version check ($mode): $tag"
