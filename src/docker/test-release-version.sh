#!/usr/bin/env bash
set -euo pipefail
# The test rewrites the version within the same second; do not cache those imports.
export PYTHONDONTWRITEBYTECODE=1
check="$PWD/src/docker/check-release-version.sh"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cd "$work"
mkdir -p archery src/docker-compose
printf 'display_version = "1.14.0"\n' > archery/__init__.py
printf 'services:\n  archery:\n    image: hhyo/archery:v1.14.1\n' > src/docker-compose/docker-compose.yml
if bash "$check" source v1.14.1 > result.txt 2>&1; then
    echo "An inconsistent application version was accepted" >&2
    exit 1
fi
grep -F "Application version 1.14.0 does not match tag v1.14.1" result.txt
printf 'display_version = "1.14.1"\n' > archery/__init__.py
bash "$check" source v1.14.1
printf 'services:\n  archery:\n    image: hhyo/archery:v1.14.10\n' > src/docker-compose/docker-compose.yml
if bash "$check" source v1.14.1 > result.txt 2>&1; then
    echo "An inconsistent Compose version was accepted" >&2
    exit 1
fi
grep -F "Compose image hhyo/archery:v1.14.10 does not match tag v1.14.1" result.txt

# Simulate registry lookups without network access or any publication.
mkdir -p bin
cat > bin/docker <<'SH'
#!/usr/bin/env bash
set -euo pipefail
[[ "$1 $2" == "manifest inspect" ]]
if [[ "$3" == ghcr.io/* ]]; then
    case "$SCENARIO" in
        existing) echo '{"schemaVersion":2}'; exit 0 ;;
        unknown) echo 'authentication required' >&2; exit 1 ;;
    esac
fi
echo "no such manifest: $3" >&2
exit 1
SH
chmod +x bin/docker
export PATH="$PWD/bin:$PATH"
SCENARIO=absent bash "$check" registry v1.14.2
if SCENARIO=existing bash "$check" registry v1.14.2 > result.txt 2>&1; then
    echo "An existing version was accepted" >&2
    exit 1
fi
grep -F "Version already exists: ghcr.io/hhyo/archery:v1.14.2" result.txt
if SCENARIO=unknown bash "$check" registry v1.14.2 > result.txt 2>&1; then
    echo "An unknown registry response was accepted" >&2
    exit 1
fi
grep -F "Could not confirm version is absent: ghcr.io/hhyo/archery:v1.14.2" result.txt
