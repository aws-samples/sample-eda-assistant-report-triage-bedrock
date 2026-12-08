#!/usr/bin/env bash
# Upload Magic VLSI docs (text) to s3://$CHIPASSIST_BUCKET/eda-tools/magic/
# Usage (Git Bash, in the folder containing magic_docs_text.zip): ./upload_magic_docs_to_s3.sh [aws-profile]
set -euo pipefail
BUCKET="${CHIPASSIST_BUCKET:?set CHIPASSIST_BUCKET to your knowledge-lake bucket name}"
PREFIX="eda-tools/magic"
P=(); [ -n "${1:-}" ] && P=(--profile "$1")
rm -rf magic_docs_text && mkdir magic_docs_text
unzip -q magic_docs_text.zip -d magic_docs_text
aws s3 sync magic_docs_text "s3://$BUCKET/$PREFIX/" --content-type "text/plain; charset=utf-8" \
  --metadata "source=github.com/RTimothyEdwards/magic,license=BSD-UC" "${P[@]}"
echo "Uploaded $(ls magic_docs_text | wc -l) files to s3://$BUCKET/$PREFIX/"
echo "Remember to sync your Bedrock Knowledge Base data source."
