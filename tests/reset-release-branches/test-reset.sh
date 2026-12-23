#!/usr/bin/env bash
# next-release and review are recreated from the default branch after a release.
exec python3 "$(dirname "$0")/cases.py"
