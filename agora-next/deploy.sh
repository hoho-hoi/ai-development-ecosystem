#!/bin/bash
# Put a module from a git repository where the wrapper serves it: the folder first, VERSION last.
#   deploy.sh REPOSITORY REF PATH DESTINATION
# A repository is a local clone or a URL. CD runs this when the branch moves; so can you.
set -euo pipefail
repo=$1 ref=$2 path=$3 dest=$4
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
git clone -q --depth 1 --branch "$ref" "$([ -d "$repo" ] && echo "file://$(realpath "$repo")" || echo "$repo")" "$tmp/repo"
[ -f "$tmp/repo/$path/module.yaml" ] || [ -f "$tmp/repo/$path/execution/module.yaml" ] || { echo "no module.yaml in $path at $ref" >&2; exit 1; }
version=$(git -C "$tmp/repo" log -1 --format=%h)
mkdir -p "$dest"
rsync -a --delete --exclude /VERSION "$tmp/repo/$path/" "$dest/"
echo "$version" > "$tmp/VERSION"; mv "$tmp/VERSION" "$dest/VERSION"
echo "$dest is now $version"
