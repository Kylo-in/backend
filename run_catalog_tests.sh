#!/usr/bin/env bash
#
# Regression check for the catalog "Suggest from catalog" filtering logic.
# Run this after ANY change to: catalog fields, the suggest tool, matching,
# import shaping, or card rendering. It is the net that stops one fix from
# silently breaking another.
#
#   ./run_catalog_tests.sh                 # the suggest-tool suite (fast)
#   ./run_catalog_tests.sh apps.catalog    # everything in the catalog app
#   ./run_catalog_tests.sh apps.chatbots   # a different app
#
# --keepdb reuses the test database so a run takes ~1s instead of re-migrating.
# Drop it (or delete test_<db>) if you changed a migration.

set -euo pipefail
cd "$(dirname "$0")"

PY="./kylovenv/bin/python"
[ -x "$PY" ] || PY="python"

TARGET="${1:-apps.catalog.test_suggest_tool}"

echo "▶ Running tests: $TARGET"
"$PY" manage.py test "$TARGET" --keepdb --noinput -v2
