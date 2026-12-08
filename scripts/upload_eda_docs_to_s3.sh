#!/usr/bin/env bash
# Upload EDA tool docs (text) to s3://$CHIPASSIST_BUCKET/eda-tools/<tool>/
# Usage (Git Bash, in the folder with the *_docs_text.zip files): ./upload_eda_docs_to_s3.sh [aws-profile]
set -euo pipefail
BUCKET="${CHIPASSIST_BUCKET:?set CHIPASSIST_BUCKET to your knowledge-lake bucket name}"
P=(); [ -n "${1:-}" ] && P=(--profile "$1")
declare -A LIC=([magic]=BSD-UC [netgen]=GPL-1.0 [openroad]=BSD-3-Clause [klayout]=GPL-3.0)
for t in magic netgen openroad klayout; do
  [ -f "${t}_docs_text.zip" ] || { echo "skip $t (zip not found)"; continue; }
  rm -rf "${t}_docs_text" && mkdir "${t}_docs_text"
  unzip -q "${t}_docs_text.zip" -d "${t}_docs_text"
  aws s3 sync "${t}_docs_text" "s3://$BUCKET/eda-tools/$t/" \
    --content-type "text/plain; charset=utf-8" --metadata "license=${LIC[$t]}" "${P[@]}"
  echo "$t: $(ls "${t}_docs_text" | wc -l) files -> s3://$BUCKET/eda-tools/$t/"
done
echo "Now sync your Bedrock Knowledge Base data source."
