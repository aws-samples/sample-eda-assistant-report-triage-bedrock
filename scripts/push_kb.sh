#!/usr/bin/env bash
set -euo pipefail
BUCKET=${1:?usage: push_kb.sh <bucket> [region]}; REGION=${2:-us-west-2}
if ! aws s3api head-bucket --bucket "$BUCKET" 2>/dev/null; then
  if [ "$REGION" = "us-east-1" ]; then aws s3api create-bucket --bucket "$BUCKET" --region "$REGION"
  else aws s3api create-bucket --bucket "$BUCKET" --region "$REGION" --create-bucket-configuration LocationConstraint="$REGION"; fi
  aws s3api put-bucket-versioning --bucket "$BUCKET" --versioning-configuration Status=Enabled
fi
aws s3 sync ./kb-data "s3://$BUCKET"
echo "Now re-sync the Bedrock Knowledge Base data source."
