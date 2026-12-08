#!/usr/bin/env bash
#
# ChipAssist - load open-source, LSF-compatible scheduler docs into the lake
#
#   volclava (ByteDance, based on OpenLava 2.0, GPL 2.0)  -> lsf-docs/openlava/
#     - docs/ folder
#     - man pages for bsub, bjobs, bqueues, bhosts, ... (rendered to plain text)
#     - README / README_OPENLAVA / COPYING
#
# OpenLava came from an early open-sourced LSF, so its commands and file formats
# match most of LSF. Newer IBM Spectrum LSF features are NOT covered.
#
# This script does not download anything. Fetch the volclava source yourself
# and point REPO at it (default: $ROOT/volclava).
#
# Usage (Git Bash or Linux):
#   ./ingest_openlava_docs.sh            # stage + dry run
#   ./ingest_openlava_docs.sh --apply    # upload to S3
#
set -euo pipefail
export MSYS_NO_PATHCONV=1

APPLY=false; [ "${1:-}" = "--apply" ] && APPLY=true
BUCKET="${CHIPASSIST_BUCKET:?set CHIPASSIST_BUCKET to your knowledge-lake bucket name}"
REGION=${AWS_REGION:-us-west-2}
ROOT=${ROOT:-$HOME/chipassist-opensrc}
REPO=${REPO:-$ROOT/volclava}
STAGE=$ROOT/stage-openlava
PREFIX=lsf-docs/openlava

if [ ! -d "$REPO/docs" ]; then
  echo "ERROR: no volclava source at $REPO"
  echo "Get a copy of the volclava source yourself (review its GPL-2.0 license first),"
  echo "then put it at $REPO or set REPO=/path/to/volclava."
  exit 1
fi
echo "==> Using volclava source at $REPO"

rm -rf "$STAGE"; mkdir -p "$STAGE/docs" "$STAGE/man" "$STAGE/about"

# 1. docs/ folder (anything text-like; unsupported extensions get .txt)
n=0
while IFS= read -r -d '' f; do
  [ -s "$f" ] || continue
  rel=${f#"$REPO/docs/"}
  case "$f" in
    *.md|*.txt|*.html|*.pdf) dest="$STAGE/docs/$rel" ;;
    *.png|*.jpg|*.jpeg|*.gif|*.svg) continue ;;
    *) dest="$STAGE/docs/$rel.txt" ;;
  esac
  mkdir -p "$(dirname "$dest")"; cp "$f" "$dest"; n=$((n+1))
done < <(find "$REPO/docs" -type f -print0 2>/dev/null)
echo "   docs/            $n files"

# 2. man pages (*.1 user commands, *.5 config files, *.8 admin) -> plain text
m=0
while IFS= read -r -d '' f; do
  name=$(basename "$f")
  out="$STAGE/man/openlava_man_${name}.txt"
  if command -v man >/dev/null && man -l "$f" >/dev/null 2>&1; then
    man -l "$f" 2>/dev/null | col -bx > "$out"
  elif command -v groff >/dev/null; then
    groff -man -Tutf8 "$f" 2>/dev/null | col -bx > "$out"
  else
    cp "$f" "$out"   # raw troff source - still searchable
  fi
  [ -s "$out" ] && m=$((m+1)) || rm -f "$out"
done < <(find "$REPO" -type f \( -name "*.[158]" \) -not -path "*/.git/*" -print0)
echo "   man pages        $m files"

# 3. readme + licence
for f in README.md README_OPENLAVA COPYING; do
  [ -f "$REPO/$f" ] && cp "$REPO/$f" "$STAGE/about/$f.txt"
done

total=$(find "$STAGE" -type f | wc -l | tr -d ' ')
[ "$total" -gt 0 ] || { echo "ERROR: nothing staged"; exit 1; }
echo "==> Staged $total files ($(du -sh "$STAGE" | cut -f1))"
ls "$STAGE/man" | sed -n 's/openlava_man_\(b[a-z]*\)\..*/\1/p' | sort -u | tr '\n' ' '; echo

AWS_STAGE=$STAGE
command -v cygpath >/dev/null 2>&1 && AWS_STAGE=$(cygpath -w "$STAGE")

if ! $APPLY; then
  aws s3 sync "$AWS_STAGE" "s3://$BUCKET/$PREFIX/" --region "$REGION" --dryrun | head -n 20
  echo; echo "Dry run only. Re-run with --apply to upload."
  exit 0
fi

aws s3 sync "$AWS_STAGE" "s3://$BUCKET/$PREFIX/" --region "$REGION" --only-show-errors
aws s3 ls "s3://$BUCKET/$PREFIX/" --recursive --summarize --region "$REGION" | tail -2
echo "==> Uploaded. Click Sync in the Bedrock console, then test:"
echo '  python rag_pipeline.py "How do I submit a job array of 1000 tasks with bsub?"'
