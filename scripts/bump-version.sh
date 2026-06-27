#!/usr/bin/env bash
set -euo pipefail

# Bump the translate-bridge plugin version.
#
# plugin.json is the single source of truth for the version; marketplace.json
# intentionally carries NO version field.
#
# Usage:
#   scripts/bump-version.sh                 # minor bump (X.Y.Z -> X.(Y+1).0)
#   scripts/bump-version.sh --update-major  # major bump (X.Y.Z -> (X+1).0.0)
#   scripts/bump-version.sh --update-patch  # patch bump (X.Y.Z -> X.Y.(Z+1))

REPO_ROOT="$(git rev-parse --show-toplevel)"
PLUGIN_JSON="$REPO_ROOT/plugins/translate-bridge/.claude-plugin/plugin.json"

# Parse args
BUMP=minor
for arg in "$@"; do
    case "$arg" in
        --update-major) BUMP=major ;;
        --update-patch) BUMP=patch ;;
        *) echo "Unknown argument: $arg"; exit 1 ;;
    esac
done

# Read current version from plugin.json
CURRENT=$(python3 -c "import json; print(json.load(open('$PLUGIN_JSON'))['version'])")
MAJOR=$(echo "$CURRENT" | cut -d. -f1)
MINOR=$(echo "$CURRENT" | cut -d. -f2)
PATCH=$(echo "$CURRENT" | cut -d. -f3)

case "$BUMP" in
    major) MAJOR=$((MAJOR + 1)); MINOR=0; PATCH=0 ;;
    minor) MINOR=$((MINOR + 1)); PATCH=0 ;;
    patch) PATCH=$((PATCH + 1)) ;;
esac

NEW_VERSION="$MAJOR.$MINOR.$PATCH"

echo "Bumping version: $CURRENT -> $NEW_VERSION"

# Update plugin.json (single source of truth)
python3 -c "
import json
p = '$PLUGIN_JSON'
with open(p) as f:
    data = json.load(f)
data['version'] = '$NEW_VERSION'
with open(p, 'w') as f:
    json.dump(data, f, indent=2)
    f.write('\n')
"

echo "Updated plugin.json -> $NEW_VERSION"
