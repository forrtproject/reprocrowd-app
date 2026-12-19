#!/usr/bin/env bash
# The installer moved to desktop/scripts/install.sh. ReproCrowd 0.1.x copies installed from source tell their users to
# run `git pull && scripts/install.sh`, so this forwards there until no such copies are left.
exec "$(dirname "$0")/../desktop/scripts/install.sh" "$@"
