#!/usr/bin/env bash
#
# ChipAssist - load already-cloned open-source EDA docs into the knowledge lake
# (no git clone / pull - uses the repos you already have)
#
# Looks for each repo in   $ROOT/src/<name>   or   $ROOT/<name>
#   OpenROAD                                  -> eda-docs/openroad/
#   OpenROAD-flow-scripts (or ORFS)           -> design-methods/openroad-flow/, code-examples/openroad/
#   yosys                                     -> eda-docs/yosys/
#   skywater-pdk                              -> drc-rules/sky130/, eda-docs/sky130/
# Missing repos are skipped with a message.
#
# Files Bedrock KB can't read (.rst .tcl .sdc) are staged as <name>.<ext>.txt.
#
# Usage (Git Bash, venv not required):
#   chmod +x ingest_local_opensrc.sh
#   ./ingest_local_opensrc.sh            # stage + DRY RUN (shows what would upload)
#   ./ingest_local_opensrc.sh --apply    # upload + start KB sync
#   ROOT=/d/other/path ./ingest_local_opensrc.sh
#
set -euo pipefail
export MSYS_NO_PATHCONV=1

APPLY=false; [ "${1:-}" = "--apply" ] && APPLY=true
ROOT=${ROOT:-$HOME/chipassist-opensrc}
BUCKET="${CHIPASSIST_BUCKET:?set CHIPASSIST_BUCKET to your knowledge-lake bucket name}"
REGION=${AWS_REGION:-us-east-1}
STAGE=$ROOT/stage

[ -d "$ROOT" ] || { echo "ERROR: $ROOT not found"; exit 1; }
command -v aws >/dev/null || { echo "ERROR: aws CLI not found"; exit 1; }

# ---------------------------------------------------------------------------
# 1. Locate repos (first match wins)
# ---------------------------------------------------------------------------
find_repo() {  # find_repo <candidate names...>
  for n in "$@"; do
    for base in "$ROOT/src" "$ROOT"; do
      [ -d "$base/$n" ] && { echo "$base/$n"; return; }
    done
  done
  echo ""
}
OPENROAD=$(find_repo OpenROAD)
ORFS=$(find_repo OpenROAD-flow-scripts ORFS)
YOSYS=$(find_repo yosys)
SKY130=$(find_repo skywater-pdk)

echo "==> Repos found under $ROOT"
for v in OPENROAD ORFS YOSYS SKY130; do
  printf "   %-9s %s\n" "$v" "${!v:-(not found - skipped)}"
done

# ---------------------------------------------------------------------------
# 2. Stage docs into the lake folder layout
# ---------------------------------------------------------------------------
rm -rf "$STAGE"; mkdir -p "$STAGE"

stage() {  # stage <src dir> <lake prefix> <name patterns...>
  local from=$1 to=$2; shift 2
  if [ -z "$from" ] || [ ! -d "$from" ]; then
    printf "   %-40s skipped (folder not found)\n" "$to"; return
  fi
  local args=() first=true n=0
  for p in "$@"; do $first || args+=(-o); args+=(-name "$p"); first=false; done
  while IFS= read -r -d '' f; do
    [ -s "$f" ] || continue
    rel=${f#"$from"/}
    case "$f" in
      *.md|*.txt|*.html|*.pdf) dest="$STAGE/$to/$rel" ;;
      *)                       dest="$STAGE/$to/$rel.txt" ;;
    esac
    mkdir -p "$(dirname "$dest")"; cp "$f" "$dest"; n=$((n+1))
  done < <(find "$from" -type f \( "${args[@]}" \) \
             -not -path "*/.git/*" -not -path "*/test/*" -not -path "*/tests/*" -print0)
  printf "   %-40s %5d files\n" "$to" "$n"
}

echo "==> Staging into $STAGE"
[ -n "$OPENROAD" ] && stage "$OPENROAD/src"          eda-docs/openroad/tools      "README.md"
[ -n "$OPENROAD" ] && stage "$OPENROAD/docs"         eda-docs/openroad/docs       "*.md"
[ -n "$ORFS" ]     && stage "$ORFS/docs"             design-methods/openroad-flow "*.md"
[ -n "$ORFS" ]     && stage "$ORFS/flow/scripts"     code-examples/openroad       "*.tcl" "*.sdc"
[ -n "$YOSYS" ]    && stage "$YOSYS/docs/source"     eda-docs/yosys               "*.rst" "*.md"
[ -n "$SKY130" ]   && stage "$SKY130/docs/rules"     drc-rules/sky130             "*.rst"
[ -n "$SKY130" ]   && stage "$SKY130/docs"           eda-docs/sky130              "*.rst" "*.md"

# Licenses travel with the content
for r in "$OPENROAD" "$ORFS" "$YOSYS" "$SKY130"; do
  [ -n "$r" ] || continue
  for l in LICENSE LICENSE.md COPYING; do
    if [ -f "$r/$l" ]; then
      mkdir -p "$STAGE/licenses"; cp "$r/$l" "$STAGE/licenses/$(basename "$r")-$l.txt"; break
    fi
  done
done

TOTAL=$(find "$STAGE" -type f | wc -l | tr -d ' ')
[ "$TOTAL" -gt 0 ] || { echo "ERROR: nothing staged - check the repo paths above"; exit 1; }
echo "==> Staged $TOTAL files ($(du -sh "$STAGE" | cut -f1))"

# The Windows aws.exe can't read Git Bash paths like /c/Users/... (and
# MSYS_NO_PATHCONV=1 stops Git Bash converting them), so give aws a native path.
AWS_STAGE=$STAGE
command -v cygpath >/dev/null 2>&1 && AWS_STAGE=$(cygpath -w "$STAGE")

# ---------------------------------------------------------------------------
# 3. Upload (only new/changed files; never touches raw-reports/)
# ---------------------------------------------------------------------------
if ! $APPLY; then
  echo "==> Dry run - first 30 files that would upload:"
  aws s3 sync "$AWS_STAGE" "s3://$BUCKET/" --region "$REGION" --dryrun | head -n 30
  echo; echo "Nothing uploaded. Re-run with --apply to upload."
  exit 0
fi

echo "==> Uploading to s3://$BUCKET/"
aws s3 sync "$AWS_STAGE" "s3://$BUCKET/" --region "$REGION" --only-show-errors
for d in eda-docs/openroad design-methods/openroad-flow code-examples/openroad eda-docs/yosys drc-rules/sky130 eda-docs/sky130; do
  c=$(aws s3 ls "s3://$BUCKET/$d/" --recursive --region "$REGION" 2>/dev/null | wc -l | tr -d ' ')
  printf "   %-40s %5s objects in S3\n" "$d/" "$c"
done

# ---------------------------------------------------------------------------
# 4. Start a Knowledge Base sync
# ---------------------------------------------------------------------------
if [ -n "${CHIPASSIST_KB_ID:-}" ]; then
  DS=$(aws bedrock-agent list-data-sources --knowledge-base-id "$CHIPASSIST_KB_ID" --region "$REGION" \
        --query 'dataSourceSummaries[0].dataSourceId' --output text 2>/dev/null || true)
  if [ -n "$DS" ] && [ "$DS" != "None" ] && \
     aws bedrock-agent start-ingestion-job --knowledge-base-id "$CHIPASSIST_KB_ID" \
       --data-source-id "$DS" --region "$REGION" \
       --query 'ingestionJob.[ingestionJobId,status]' --output text; then
    echo "==> KB sync started"
  else
    echo "!! Could not start the sync from the CLI - click Sync in the Bedrock console"
  fi
else
  echo "==> CHIPASSIST_KB_ID not set - click Sync in the Bedrock console to index the new files"
fi

echo
echo "After the sync finishes, test with:"
echo '  python rag_pipeline.py "How do I run global placement in OpenROAD?"'
echo '  python rag_pipeline.py "What does the Yosys synth command do?"'
echo '  python rag_pipeline.py "What is the minimum met1 spacing in SKY130?"'
