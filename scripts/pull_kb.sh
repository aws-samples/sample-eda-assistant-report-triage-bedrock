#!/usr/bin/env bash
set -euo pipefail
BUCKET=${1:?usage: pull_kb.sh <bucket>}
aws s3 sync "s3://$BUCKET" ./kb-data --exclude "*.tmp"
aws s3api get-bucket-encryption --bucket "$BUCKET" > infra/bucket-encryption.json || true
aws s3api get-bucket-versioning --bucket "$BUCKET" > infra/bucket-versioning.json || true
aws s3api get-bucket-policy     --bucket "$BUCKET" > infra/bucket-policy.json 2>/dev/null || rm -f infra/bucket-policy.json
du -sh kb-data
