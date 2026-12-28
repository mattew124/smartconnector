#!/usr/bin/env bash
# Run CodeQL over this repo locally (python + GitHub Actions workflows). It is not a CI
# workflow: the repository is private, and uploading CodeQL results needs GitHub Advanced Security.
# Exits 1 if anything is found. Databases and SARIF go to .dev/codeql (gitignored).
# The first run downloads the query packs, so it needs network access.
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"

cd "$(dirname "$(readlink -f "$0")")/.."
OUT=.dev/codeql
LANGUAGES=(python actions)

command -v codeql >/dev/null || { echo "codeql: not installed (see the machine-wide install notes)" >&2; exit 1; }

rm -rf "$OUT"; mkdir -p "$OUT"
found=0
for lang in "${LANGUAGES[@]}"; do
  echo "== CodeQL: $lang"
  codeql database create "$OUT/db-$lang" --language="$lang" --build-mode=none \
    --source-root=. --codescanning-config=.github/codeql-config.yml --overwrite --threads=0 >"$OUT/$lang.log" 2>&1
  codeql database analyze "$OUT/db-$lang" "codeql/$lang-queries:codeql-suites/$lang-code-scanning.qls" \
    --format=sarif-latest --output="$OUT/$lang.sarif" --sarif-category="/language:$lang" --threads=0 --quiet
  n=$(python3 -I - "$OUT/$lang.sarif" <<'PY'
import json, sys
results = [r for run in json.load(open(sys.argv[1]))["runs"] for r in run["results"]]
for r in results:
    loc = r["locations"][0]["physicalLocation"]
    print(f'  {loc["artifactLocation"]["uri"]}:{loc["region"]["startLine"]}  {r["ruleId"]}', file=sys.stderr)
print(len(results))
PY
)
  echo "$lang: $n finding(s)"
  [ "$n" = 0 ] || found=1
done
if [ "$found" = 0 ]; then echo "CodeQL: clean"; else echo "CodeQL: findings above; SARIF in $OUT" >&2; exit 1; fi
