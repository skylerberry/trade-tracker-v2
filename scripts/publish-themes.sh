#!/usr/bin/env bash
# The weekday Themes run: refresh, test, publish, look at the live site.
#
#   bash scripts/publish-themes.sh            # publishes to main, which deploys
#   bash scripts/publish-themes.sh --dry-run  # everything except commit and push
#
# The last line always starts with RESULT:. Any failure exits non-zero and
# leaves the published files as they were. Needs a clean checkout.
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONDONTWRITEBYTECODE=1

DRY=0
if [ "${1:-}" = "--dry-run" ]; then DRY=1; fi
CATALOG=data/daily-scan.json
RANKS=data/theme-ranks.json
ROSTER=data/theme-roster.json
LIVE="${THEMES_LIVE_URL:-https://skyler.tools/data/daily-scan.json}"

finish() { echo "RESULT: $1"; exit "$2"; }
as_of() { python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["asOf"])' "$1"; }

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  finish "FAILED: this checkout has uncommitted edits, so nothing was run." 1
fi

for attempt in 1 2; do
  git fetch -q --depth=200 origin main || finish "FAILED: GitHub could not be reached." 1
  git checkout -q -B themes-run origin/main

  # The site's own calendar knows weekends and market holidays.
  EXPECTED=$(node -e 'const s=require("fs").readFileSync("engine.js","utf8");console.log(new Function(s+";return ENGINE")().expectedPublishedSession())')
  PUBLISHED=$(as_of "$CATALOG")
  EDITED=$(git log --oneline "$(git log -1 --format=%H -- "$CATALOG")..HEAD" -- "$ROSTER")
  if [ "$PUBLISHED" = "$EXPECTED" ] && [ -z "$EDITED" ] && [ "$DRY" = 0 ]; then
    finish "CURRENT: $PUBLISHED is already published and the theme list hasn't changed. Nothing to do." 0
  fi

  if ! python3 scripts/refresh-themes.py --as-of "$EXPECTED"; then
    git checkout -q -- data
    finish "FAILED: the refresh for $EXPECTED stopped. The last good page, $PUBLISHED, stays up." 1
  fi
  GOT=$(as_of "$CATALOG")
  if [ "$GOT" != "$EXPECTED" ]; then
    git checkout -q -- data
    finish "FAILED: prices only reach $GOT, and $EXPECTED was expected. The last good page, $PUBLISHED, stays up." 1
  fi
  if ! npm test >/tmp/themes-npm.log 2>&1 || ! python3 -m unittest discover -s tests -p 'test_*.py' >/tmp/themes-py.log 2>&1; then
    tail -n 15 /tmp/themes-npm.log /tmp/themes-py.log 2>/dev/null || true
    git checkout -q -- data
    finish "FAILED: the site's tests did not pass. The last good page, $PUBLISHED, stays up." 1
  fi
  if [ "$DRY" = 1 ]; then
    git diff --stat -- data
    git checkout -q -- data
    finish "DRY RUN OK: $EXPECTED would be published." 0
  fi

  git add "$CATALOG" "$RANKS"
  if git diff --cached --quiet; then
    finish "CURRENT: rebuilding $EXPECTED changed nothing. Nothing to do." 0
  fi
  git commit -q -m "Refresh Themes after the close $EXPECTED"
  if git push -q origin HEAD:main; then break; fi
  # Someone else pushed in between. Start again from what they published, once.
  if [ "$attempt" = 2 ]; then finish "FAILED: GitHub refused the push twice. The last good page, $PUBLISHED, stays up." 1; fi
done

for _ in $(seq 1 "${THEMES_LIVE_TRIES:-20}"); do
  if curl -fsS -m 20 -o /tmp/themes-live.json "$LIVE?at=$(date +%s)" 2>/dev/null && [ "$(as_of /tmp/themes-live.json 2>/dev/null)" = "$EXPECTED" ]; then
    finish "PUBLISHED: $EXPECTED is live." 0
  fi
  sleep "${THEMES_LIVE_WAIT:-12}"
done
finish "PUSHED: $EXPECTED is on GitHub, but it could not be seen on the live site from here." 3
