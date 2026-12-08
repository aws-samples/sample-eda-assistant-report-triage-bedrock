#!/usr/bin/env bash
# Back up s3://$CHIPASSIST_BUCKET to a versioned backup bucket (same region).
# Run in Git Bash / any bash. Needs: aws CLI with credentials.
# Usage: ./backup_chipassist_s3_to_s3.sh [aws-profile] [backup-bucket-name]
set -euo pipefail

SRC="${CHIPASSIST_BUCKET:?set CHIPASSIST_BUCKET to your knowledge-lake bucket name}"
PROFILE_ARG=()
[ -n "${1:-}" ] && PROFILE_ARG=(--profile "$1")
ACCOUNT=$(aws sts get-caller-identity --query Account --output text "${PROFILE_ARG[@]}")

# 1. Detect source region (null/None = us-east-1)
REGION=$(aws s3api get-bucket-location --bucket "$SRC" --query LocationConstraint --output text "${PROFILE_ARG[@]}")
[ "$REGION" = "None" ] || [ "$REGION" = "null" ] && REGION="us-east-1"
# Default backup name includes the account ID and Region, so it cannot collide with
# (or be pre-registered as) a bucket in another account.
DST="${2:-$SRC-backup-$ACCOUNT-$REGION}"
echo "Source: s3://$SRC ($REGION)  ->  Backup: s3://$DST"

# 2. Create backup bucket if missing
if aws s3api head-bucket --bucket "$DST" "${PROFILE_ARG[@]}" 2>/dev/null; then
  aws s3api head-bucket --bucket "$DST" --expected-bucket-owner "$ACCOUNT" "${PROFILE_ARG[@]}" \
    || { echo "ERROR: s3://$DST exists but is not owned by account $ACCOUNT"; exit 1; }
else
  if [ "$REGION" = "us-east-1" ]; then
    aws s3api create-bucket --bucket "$DST" --region "$REGION" "${PROFILE_ARG[@]}"
  else
    aws s3api create-bucket --bucket "$DST" --region "$REGION" \
      --create-bucket-configuration LocationConstraint="$REGION" "${PROFILE_ARG[@]}"
  fi
  echo "Created bucket $DST"
fi

# 3. Harden: versioning, block public access, default encryption, keep old versions 90 days
aws s3api put-bucket-versioning --bucket "$DST" \
  --versioning-configuration Status=Enabled "${PROFILE_ARG[@]}"
aws s3api put-public-access-block --bucket "$DST" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true "${PROFILE_ARG[@]}"
aws s3api put-bucket-encryption --bucket "$DST" --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}' "${PROFILE_ARG[@]}"
aws s3api put-bucket-lifecycle-configuration --bucket "$DST" --lifecycle-configuration \
  '{"Rules":[{"ID":"expire-old-versions","Status":"Enabled","Filter":{},"NoncurrentVersionExpiration":{"NoncurrentDays":90}}]}' "${PROFILE_ARG[@]}"

# 4. Copy everything. --delete adds delete markers only; prior versions stay recoverable.
aws s3 sync "s3://$SRC" "s3://$DST" --delete --only-show-errors "${PROFILE_ARG[@]}"

# 5. Verify counts
S=$(aws s3 ls "s3://$SRC" --recursive "${PROFILE_ARG[@]}" | wc -l)
D=$(aws s3 ls "s3://$DST" --recursive "${PROFILE_ARG[@]}" | wc -l)
echo "Objects: source=$S backup=$D"
aws s3api get-bucket-versioning --bucket "$DST" "${PROFILE_ARG[@]}"
[ "$S" = "$D" ] && echo "Backup OK" || echo "WARNING: counts differ"
