#!/usr/bin/env bash
# Build the Midway of Madness dashboard into public/ for GitHub Pages.
#
# The dashboard is generated from parsed replays, which are not stored in git,
# so this collects replays (OpenDota + Valve CDN), parses them, and builds the
# single-file dashboard. Data already in output/ (restored from the CI cache)
# is kept, so each run adds to the dataset.
#
# Environment:
#   MOM_TARGET        Max new replays to collect this run (default 300, 0 = skip collecting)
#   OPENDOTA_API_KEY  Optional, raises OpenDota rate limits
set -euo pipefail

cd "$(dirname "$0")/.."

TARGET="${MOM_TARGET:-300}"
PYTHON="${PYTHON:-python3}"

echo "==> Building the Java replay parser"
chmod +x parser/gradlew
./parser/gradlew -p parser installDist --no-daemon -q

echo "==> Fetching Valve game data files"
"$PYTHON" analysis/fetch_vpk_data.py

if [ "$TARGET" != "0" ]; then
  echo "==> Collecting up to $TARGET new replays"
  # A collector failure (rate limit, network) should not throw away a build
  # that can still be made from data collected on earlier runs.
  "$PYTHON" pipeline/daily_collector.py --target "$TARGET" --batch-size 100 --plain --force \
    || echo "WARNING: collector exited with an error; continuing with the data already collected"
fi

if ! ls output/parquet/batch_*/matches.parquet >/dev/null 2>&1; then
  echo "ERROR: no parsed matches in output/parquet, so there is nothing to build the dashboard from." >&2
  echo "       Replays are only downloadable for a few days after a match is played." >&2
  exit 1
fi

echo "==> Exporting dashboard data"
"$PYTHON" analysis/export_dashboard_data.py --data-dir output --out output/dashboard_data.json

echo "==> Computing context WPA (what to buy given what you own)"
"$PYTHON" analysis/shop_wpa.py --data-dir output --out-dir output/wpa >/dev/null \
  || echo "WARNING: shop_wpa.py failed; publishing without context_wpa.json"

echo "==> Fetching icons"
"$PYTHON" analysis/fetch_icons.py || echo "WARNING: icon fetch failed; building without some icons"

echo "==> Building public/index.html"
mkdir -p public
"$PYTHON" analysis/build_dashboard.py --data-json output/dashboard_data.json --out-html public/index.html

# Keep the CI cache small: only the parsed dataset and collector state are worth keeping.
rm -rf output/staging_replays output/scratch output/dashboard_data.json output/slices output/wpa
