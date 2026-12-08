#!/usr/bin/env bash
#
# ChipAssist - quick classifier demo
# Shows the classifier reading DRC/STA samples from the knowledge lake.
#
# Usage (from the chipassist/ folder, venv active):
#   chmod +x demo_classifier.sh
#   ./demo_classifier.sh
#
set -euo pipefail

BUCKET="${CHIPASSIST_BUCKET:?set CHIPASSIST_BUCKET to your knowledge-lake bucket name}"
pause() { echo; read -r -p "Press Enter for the next step..." _; echo; }
step()  { echo "=================================================================="; echo "  $1"; echo "=================================================================="; }

step "0. Check AWS identity and region"
aws sts get-caller-identity --query Account --output text
echo "Region: ${AWS_REGION:-us-east-1} | Bucket: s3://$BUCKET"
pause

step "1. Upload the samples to the knowledge lake"
aws s3 cp drc_sample.txt "s3://$BUCKET/drc-rules/drc_sample.txt"
aws s3 cp sta_sample.txt "s3://$BUCKET/timing-reports/sta_sample.txt"
aws s3 ls "s3://$BUCKET/drc-rules/"
aws s3 ls "s3://$BUCKET/timing-reports/"
pause

step "2. Classify every DRC report in s3://$BUCKET/drc-rules/"
python classifier.py drc | tee demo_drc.json
pause

step "3. Classify every STA report in s3://$BUCKET/timing-reports/"
python classifier.py timing | tee demo_sta.json
pause

step "4. Classify one specific S3 file"
python classifier.py drc "s3://$BUCKET/drc-rules/drc_sample.txt" > /dev/null
echo "OK - single-object mode works"
pause

step "5. Triage summary (what a new engineer looks at first)"
python - <<'PY'
import json
for name in ("demo_drc.json", "demo_sta.json"):
    rows = json.load(open(name, encoding="utf-8"))
    type_field = "category" if "drc" in name else "violation_type"
    print(f"\n{name}")
    print(f"{'id':<4}{'type':<17}{'severity':<10}{'conf':<6}{'review':<8}source")
    order = {"critical": 0, "major": 1, "minor": 2}
    for r in sorted(rows, key=lambda r: order.get(r["severity"], 3)):
        print(f"{r['id']:<4}{r[type_field]:<17}{r['severity']:<10}{r['confidence']:<6.2f}"
              f"{'YES' if r['needs_review'] else '':<8}{(r.get('source') or '').rsplit('/', 1)[-1]}")
PY

echo
echo "Demo complete. Full JSON results: demo_drc.json, demo_sta.json"
