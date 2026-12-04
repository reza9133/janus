#!/usr/bin/env bash
# One command for a GitHub Codespace: gate, (deploy), live end-to-end run on Studionet, commit the report.
# Targets Studio v0.123 (Consensus v0.6, transaction fees) and the GenVM v0.4 runner v0.6.0-rc16.
#
#   scripts/run_live_e2e.sh --deploy                 # deploy janus, then run everything
#   scripts/run_live_e2e.sh --address 0xYourJanus    # run against a contract you already deployed
#
# Everything after the first step is passed through to scripts/live_e2e.py
# (for example --commit-seconds 2400 or --strict-model). Environment switches:
#   SKIP_PREFLIGHT=1   skip the offline gate (not recommended for a submission run)
#   COMMIT_REPORT=0    do not commit and push the report afterwards
#
# Unlike a document-hosting contract, Janus keeps every text on chain, so nothing has to be
# pushed or hosted before the run.
set -euo pipefail
cd "$(dirname "$0")/.."

say() { printf '\n==> %s\n' "$*"; }
die() { printf 'run_live_e2e: %s\n' "$*" >&2; exit 1; }

[ "$#" -ge 1 ] || die "pass --deploy or --address 0x... (see the header of this script)"

say "Python tooling"
python -m pip install --quiet -r requirements.txt
export GENVM_VERSION="${GENVM_VERSION:-v0.6.0-rc16}"

if [ "${SKIP_PREFLIGHT:-0}" != "1" ]; then
  say "Offline release gate (lint, schema, every Direct Mode test)"
  python scripts/preflight.py --write-schema
fi

if [[ " $* " == *" --address "* ]]; then
  say "Cheap read-only check of tooling and the read API"
  python scripts/live_e2e.py "$@" --check-only
fi

say "Live end-to-end run (about 60-90 minutes of real Studionet time)"
set +e
python scripts/live_e2e.py "$@"
status=$?
set -e

report="$(ls -t reports/live-e2e-*.md 2>/dev/null | head -1 || true)"
[ -n "$report" ] && say "Report: $report" && head -14 "$report"

if [ "${COMMIT_REPORT:-1}" = "1" ] && [ -n "$report" ] && git rev-parse --git-dir >/dev/null 2>&1; then
  say "Committing the report"
  # reports/*.json is git-ignored, so the JSON report has to be added with -f.
  git add -f reports/live-e2e-*.md reports/live-e2e-*.json
  git commit -m "Live e2e report $(basename "$report" .md)" || true
  git push || printf 'push failed; the report is committed locally.\n'
fi
exit "$status"
