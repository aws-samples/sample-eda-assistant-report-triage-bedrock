#!/usr/bin/env bash
#
# ChipAssist - download open-source EDA docs and load them into the knowledge lake
#
#   OpenROAD            tool manuals (per-tool READMEs) + user docs   -> eda-docs/openroad/
#   OpenROAD-flow-scripts  RTL-to-GDS flow docs                      -> design-methods/openroad-flow/
#                        real flow Tcl scripts                       -> code-examples/openroad/
#   Yosys               synthesis manual + command reference         -> eda-docs/yosys/
#   SkyWater SKY130 PDK  design rules (DRC) + PDK docs               -> drc-rules/sky130/  eda-docs/sky130/
#
# Files Bedrock KB can't read (.rst, .tcl, .ys ...) are copied as <name>.<ext>.txt,
# so no separate conversion step is needed. .md stays as-is.
#
# Usage (Git Bash, from the app/ folder):
#   chmod +x ingest_opensource_docs.sh
#   ./ingest_opensource_docs.sh            # download + stage + DRY RUN upload (shows what would change)
#   ./ingest_opensource_docs.sh --apply    # actually upload, then start a KB sync
#
set -euo pipefail
export MSYS_NO_PATHCONV=1

APPLY=false; [ "${1:-}" = "--apply" ] && APPLY=true
BUCKET="${CHIPASSIST_BUCKET:?set CHIPASSIST_BUCKET to your knowledge-lake bucket name}"
REGION=${AWS_REGION:-us-east-1}
WORK=${WORK_DIR:-$HOME/chipassist-opensrc-downloads}
SRC=$WORK/src
STAGE=$WORK/stage

mkdir -p "$SRC"
rm -rf "$STAGE"; mkdir -p "$STAGE"

# ---------------------------------------------------------------------------
# 1. Shallow-clone (or update) each repo - docs only, no submodules
# ---------------------------------------------------------------------------
clone() {  # clone <name> <url>
  if [ -d "$SRC/$1/.git" ]; then
    echo "==> Updating $1"; git -C "$SRC/$1" pull --ff-only --quiet || true
  else
    echo "==> Cloning $1"; git clone --depth 1 --quiet "$2" "$SRC/$1"
  fi
}
clone OpenROAD     https://github.com/The-OpenROAD-Project/OpenROAD.git
clone ORFS         https://github.com/The-OpenROAD-Project/OpenROAD-flow-scripts.git
clone yosys        https://github.com/YosysHQ/yosys.git
clone skywater-pdk https://github.com/google/skywater-pdk.git

# ---------------------------------------------------------------------------
# 2. Stage files into the lake folder layout
#    stage <src dir> <lake prefix> <find -name patterns...>
# ---------------------------------------------------------------------------
stage() {
  local from=$1 to=$2; shift 2
  [ -d "$from" ] || { echo "   (skip: $from not found)"; return; }
  local args=() first=true
  for p in "$@"; do $first || args+=(-o); args+=(-name "$p"); first=false; done
  local n=0
  while IFS= read -r -d '' f; do
    rel=${f#"$from"/}
    case "$f" in
      *.md|*.txt|*.html|*.pdf) dest="$STAGE/$to/$rel" ;;
      *)                       dest="$STAGE/$to/$rel.txt" ;;   # unsupported ext -> .txt
    esac
    [ -s "$f" ] || continue                                     # skip empty files
    mkdir -p "$(dirname "$dest")"; cp "$f" "$dest"; n=$((n+1))
  done < <(find "$from" -type f \( "${args[@]}" \) -not -path "*/.git/*" -not -path "*/test*/*" -print0)
  printf "   %-45s %4d files\n" "$to" "$n"
}

echo "==> Staging into $STAGE"
stage "$SRC/OpenROAD/src"               eda-docs/openroad/tools        "README.md"
stage "$SRC/OpenROAD/docs"              eda-docs/openroad/docs         "*.md"
stage "$SRC/ORFS/docs"                  design-methods/openroad-flow   "*.md"
stage "$SRC/ORFS/flow/scripts"          code-examples/openroad         "*.tcl" "*.sdc"
stage "$SRC/yosys/docs/source"          eda-docs/yosys                 "*.rst"
stage "$SRC/skywater-pdk/docs/rules"    drc-rules/sky130               "*.rst"
stage "$SRC/skywater-pdk/docs"          eda-docs/sky130                "*.rst"

# Licenses travel with the content
for r in OpenROAD ORFS yosys skywater-pdk; do
  for l in LICENSE LICENSE.md COPYING; do
    [ -f "$SRC/$r/$l" ] && { mkdir -p "$STAGE/licenses"; cp "$SRC/$r/$l" "$STAGE/licenses/$r-$l.txt"; break; }
  done
done

TOTAL=$(find "$STAGE" -type f | wc -l)
SIZE=$(du -sh "$STAGE" | cut -f1)
echo "==> Staged $TOTAL files ($SIZE)"

# ---------------------------------------------------------------------------
# 3. Upload (sync = only new/changed files; never touches raw-reports/)
# ---------------------------------------------------------------------------
for d in eda-docs design-methods code-examples drc-rules licenses; do
  [ -d "$STAGE/$d" ] || continue
  if $APPLY; then
    aws s3 sync "$STAGE/$d" "s3://$BUCKET/$d/" --region "$REGION" --only-show-errors
    echo "   uploaded $d/"
  else
    echo "--- $d/ (dry run) ---"
    aws s3 sync "$STAGE/$d" "s3://$BUCKET/$d/" --region "$REGION" --dryrun | head -n 15
  fi
done

if ! $APPLY; then
  echo; echo "Dry run only. Re-run with --apply to upload."; exit 0
fi

# ---------------------------------------------------------------------------
# 4. Start a Knowledge Base sync (if KB ID is known)
# ---------------------------------------------------------------------------
if [ -n "${CHIPASSIST_KB_ID:-}" ]; then
  DS=$(aws bedrock-agent list-data-sources --knowledge-base-id "$CHIPASSIST_KB_ID" \
        --region "$REGION" --query 'dataSourceSummaries[0].dataSourceId' --output text 2>/dev/null || true)
  if [ -n "$DS" ] && [ "$DS" != "None" ]; then
    aws bedrock-agent start-ingestion-job --knowledge-base-id "$CHIPASSIST_KB_ID" \
      --data-source-id "$DS" --region "$REGION" \
      --query 'ingestionJob.[ingestionJobId,status]' --output text \
      && echo "==> KB sync started" \
      || echo "!! Could not start sync from CLI - click Sync in the Bedrock console"
  fi
else
  echo "==> Set CHIPASSIST_KB_ID (or click Sync in the Bedrock console) to index the new files"
fi

echo
echo "Test it once the sync finishes:"
echo '  python rag_pipeline.py "How do I run global placement in OpenROAD?"'
echo '  python rag_pipeline.py "What does the Yosys synth command do?"'
echo '  python rag_pipeline.py "What is the minimum met1 spacing in SKY130?"'
