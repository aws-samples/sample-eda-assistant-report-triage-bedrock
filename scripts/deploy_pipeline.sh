#!/usr/bin/env bash
#
# ChipAssist - deploy the fully automatic report pipeline
#   raw-reports/ upload -> parse -> classify (Claude) -> DynamoDB
#
# Run in Git Bash with the venv active, from any folder:
#   CHIPASSIST_BUCKET=<bucket> bash scripts/deploy_pipeline.sh
# Re-run it after changing any Lambda module; git push does not deploy. Safe to re-run.
set -euo pipefail
export MSYS_NO_PATHCONV=1   # stop Git Bash rewriting /aws/... paths

# Work from the folder that holds the Lambda modules, whichever layout this is:
#   Git repo:      scripts/deploy_pipeline.sh, modules in app/, samples/ at the root
#   Flat layout: script, modules and samples/ in one folder
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
if [ -f "$SCRIPT_DIR/../app/lambda_function.py" ]; then
  cd "$SCRIPT_DIR/../app"; SAMPLES=../samples
else
  cd "$SCRIPT_DIR"; SAMPLES=samples
fi

REGION=${AWS_REGION:-us-west-2}
BUCKET="${CHIPASSIST_BUCKET:?set CHIPASSIST_BUCKET to your knowledge-lake bucket name}"
TABLE=${CHIPASSIST_TABLE:-chipassist-classifications}
MODEL=${CHIPASSIST_MODEL_ARN:-us.anthropic.claude-sonnet-4-6}
FN=chipassist-report-parser
ROLE=chipassist-lambda-role
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)

echo "==> Account $ACCOUNT_ID | $REGION | bucket $BUCKET | table $TABLE"

# 1. DynamoDB tables (skip if they exist)
if aws dynamodb describe-table --table-name "$TABLE" --region "$REGION" >/dev/null 2>&1; then
  echo "==> Table $TABLE exists"
else
  python results_store.py create-table
fi
# Shared answer cache used by the Streamlit app (TTL on 'ttl')
CACHE_TABLE=${CHIPASSIST_ANSWER_CACHE_TABLE:-chipassist-answer-cache}
if aws dynamodb describe-table --table-name "$CACHE_TABLE" --region "$REGION" >/dev/null 2>&1; then
  echo "==> Table $CACHE_TABLE exists"
else
  python answer_cache.py create-table
fi

# 2. Extra permissions for the Lambda role: Bedrock + DynamoDB
cat > pipeline-policy.json <<EOF
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["bedrock:InvokeModel","bedrock:InvokeModelWithResponseStream"],
  "Resource":["arn:aws:bedrock:*::foundation-model/anthropic.claude-sonnet-4-6*",
              "arn:aws:bedrock:*:$ACCOUNT_ID:inference-profile/us.anthropic.claude-sonnet-4-6*"]},
 {"Effect":"Allow","Action":["dynamodb:PutItem","dynamodb:BatchWriteItem","dynamodb:DescribeTable"],
  "Resource":"arn:aws:dynamodb:$REGION:$ACCOUNT_ID:table/$TABLE"}]}
EOF
aws iam put-role-policy --role-name "$ROLE" --policy-name chipassist-pipeline \
  --policy-document file://pipeline-policy.json
echo "==> Role $ROLE: added Bedrock + DynamoDB permissions"

# 2b. Optional: Bedrock batch inference for large / overnight reports
#     ENABLE_BATCH=true ./deploy_pipeline.sh
ENABLE_BATCH=${ENABLE_BATCH:-false}
BATCH_ROLE=chipassist-batch-role
BATCH_ENV=""
if [ "$ENABLE_BATCH" = "true" ]; then
  # Service role Bedrock assumes to read batch input and write batch output
  cat > batch-trust.json <<EOF
{"Version":"2012-10-17","Statement":[{"Effect":"Allow",
 "Principal":{"Service":"bedrock.amazonaws.com"},"Action":"sts:AssumeRole",
 "Condition":{"StringEquals":{"aws:SourceAccount":"$ACCOUNT_ID"},
   "ArnLike":{"aws:SourceArn":"arn:aws:bedrock:$REGION:$ACCOUNT_ID:model-invocation-job/*"}}}]}
EOF
  cat > batch-role-policy.json <<EOF
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["s3:GetObject","s3:ListBucket"],
  "Resource":["arn:aws:s3:::$BUCKET","arn:aws:s3:::$BUCKET/batch-jobs/input/*"]},
 {"Effect":"Allow","Action":["s3:PutObject"],"Resource":"arn:aws:s3:::$BUCKET/batch-jobs/output/*"},
 {"Effect":"Allow","Action":["bedrock:InvokeModel"],
  "Resource":["arn:aws:bedrock:*::foundation-model/anthropic.claude-sonnet-4-6*",
              "arn:aws:bedrock:*:$ACCOUNT_ID:inference-profile/us.anthropic.claude-sonnet-4-6*"]}]}
EOF
  if ! aws iam get-role --role-name "$BATCH_ROLE" >/dev/null 2>&1; then
    aws iam create-role --role-name "$BATCH_ROLE" --assume-role-policy-document file://batch-trust.json >/dev/null
  fi
  aws iam put-role-policy --role-name "$BATCH_ROLE" --policy-name chipassist-batch \
    --policy-document file://batch-role-policy.json
  BATCH_ROLE_ARN="arn:aws:iam::$ACCOUNT_ID:role/$BATCH_ROLE"

  # Lambda may start batch jobs, pass the batch role, and read/write batch files
  cat > lambda-batch-policy.json <<EOF
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["bedrock:CreateModelInvocationJob","bedrock:GetModelInvocationJob"],"Resource":"*"},
 {"Effect":"Allow","Action":"iam:PassRole","Resource":"$BATCH_ROLE_ARN",
  "Condition":{"StringEquals":{"iam:PassedToService":"bedrock.amazonaws.com"}}},
 {"Effect":"Allow","Action":"s3:PutObject",
  "Resource":["arn:aws:s3:::$BUCKET/batch-jobs/input/*","arn:aws:s3:::$BUCKET/batch-jobs/meta/*"]},
 {"Effect":"Allow","Action":"s3:GetObject",
  "Resource":["arn:aws:s3:::$BUCKET/batch-jobs/output/*","arn:aws:s3:::$BUCKET/batch-jobs/meta/*"]}]}
EOF
  aws iam put-role-policy --role-name "$ROLE" --policy-name chipassist-batch-submit \
    --policy-document file://lambda-batch-policy.json
  BATCH_ENV=",CHIPASSIST_BATCH_MODE=auto,CHIPASSIST_BATCH_ROLE_ARN=$BATCH_ROLE_ARN"
  echo "==> Batch inference enabled (role $BATCH_ROLE)"
fi

# 3. Package all modules
rm -f pipeline.zip
python -m zipfile -c pipeline.zip lambda_function.py report_parser.py classifier.py prompts.py \
  results_store.py bedrock_cache.py batch_triage.py
python -m zipfile -l pipeline.zip

# 4. Update code + configuration (classification needs a longer timeout)
aws lambda update-function-code --function-name "$FN" --zip-file fileb://pipeline.zip \
  --region "$REGION" >/dev/null
aws lambda wait function-updated --function-name "$FN" --region "$REGION"
aws lambda update-function-configuration --function-name "$FN" --region "$REGION" \
  --timeout 300 --memory-size 512 \
  --environment "Variables={AUTO_CLASSIFY=true,CHIPASSIST_MODEL_ARN=$MODEL,CHIPASSIST_TABLE=$TABLE$BATCH_ENV}" \
  >/dev/null
aws lambda wait function-updated --function-name "$FN" --region "$REGION"
echo "==> $FN updated (timeout 300s, AUTO_CLASSIFY=true)"

# 4b. Batch: finished batch output files also trigger the Lambda.
#     Merges into the bucket's existing notification config instead of replacing it.
if [ "$ENABLE_BATCH" = "true" ]; then
  FN_ARN=$(aws lambda get-function --function-name "$FN" --region "$REGION" \
    --query Configuration.FunctionArn --output text)
  aws s3api get-bucket-notification-configuration --bucket "$BUCKET" > notif-current.json
  python - "$FN_ARN" <<'PY'
import json, sys
fn_arn = sys.argv[1]
text = open("notif-current.json").read().strip()
cfg = json.loads(text) if text else {}
cfg.pop("ResponseMetadata", None)
lam = cfg.setdefault("LambdaFunctionConfigurations", [])
rules = lambda c: {r["Name"].lower(): r["Value"] for r in c.get("Filter", {}).get("Key", {}).get("FilterRules", [])}
if not any(rules(c).get("prefix") == "batch-jobs/output/" for c in lam):
    lam.append({"Id": "chipassist-batch-output", "LambdaFunctionArn": fn_arn,
                "Events": ["s3:ObjectCreated:*"],
                "Filter": {"Key": {"FilterRules": [{"Name": "prefix", "Value": "batch-jobs/output/"},
                                                   {"Name": "suffix", "Value": ".jsonl.out"}]}}})
json.dump(cfg, open("notif-new.json", "w"))
print("==> notification rules:", [rules(c) for c in lam])
PY
  aws s3api put-bucket-notification-configuration --bucket "$BUCKET" \
    --notification-configuration file://notif-new.json
  echo "==> S3 trigger added for batch-jobs/output/*.jsonl.out"
fi

# 5. End-to-end test
STAMP=$(date +%H%M%S)
aws s3 cp "$SAMPLES/pt_timing.rpt" "s3://$BUCKET/raw-reports/pt_timing_$STAMP.rpt"
echo "==> Uploaded test report; waiting 45s for parse + classify..."
sleep 45
aws logs tail "/aws/lambda/$FN" --since 2m --region "$REGION" | grep -E '"classification|error' || true
echo
python results_store.py trend timing --since "$(date -u +%Y-%m-%d)"
