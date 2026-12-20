#!/usr/bin/env bash
# Print the backend's version, or fail if an earlier release had a different backend under the same one. Packages record the
# version of the backend that wrote them (#245), so one version must mean one backend, in the app (tags v*) and on PyPI (backend-v*).
# Needs the whole history with its tags.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
version_at() { git show "$1:backend/pyproject.toml" 2>/dev/null | sed -n 's/^version = "\(.*\)"\r\{0,1\}$/\1/p'; }

new="$(version_at HEAD)"
[ -n "$new" ] || { echo "::error::Can't read the version in backend/pyproject.toml." >&2; exit 1; }
tags="$(git tag --list 'v[0-9]*' 'backend-v[0-9]*')"
[ -n "$tags" ] || { echo "::error::No release tags here to compare with." >&2; exit 1; }
for tag in $tags; do
  if [ "$(version_at "$tag" || true)" = "$new" ] && ! git diff --quiet "$tag" HEAD -- backend; then
    echo "::error::backend/ changed since $tag but its version is still $new. Raise it in backend/pyproject.toml and backend/src/reprocrowd/__init__.py, run 'uv lock' in backend/, and tag again." >&2
    exit 1
  fi
done
echo "$new"
