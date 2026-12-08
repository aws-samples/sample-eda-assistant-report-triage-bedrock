"""
ChipAssist - batch triage with Amazon Bedrock batch inference

Large, non-urgent reports (overnight DRC runs) don't need an answer in
seconds. Bedrock batch inference runs them asynchronously at a lower price
than on-demand calls, then writes the results to S3.

Flow
  1. submit()  (called by the Lambda for a big or overnight report)
       - splits violations into records of N violations each (same prompt as
         the on-demand classifier: system prompt + few-shot examples)
       - writes  s3://<bucket>/batch-jobs/input/<run_id>.jsonl
                 s3://<bucket>/batch-jobs/meta/<run_id>.json   (records, source)
       - calls CreateModelInvocationJob, output -> s3://<bucket>/batch-jobs/output/
  2. Bedrock writes  batch-jobs/output/<job_id>/<run_id>.jsonl.out
  3. collect() (S3 ObjectCreated on that .jsonl.out triggers the same Lambda)
       - validates every row like the on-demand classifier (needs_review rule)
       - saves the run to DynamoDB with the run_id from step 1

When a report goes to batch (see should_batch)
  - CHIPASSIST_BATCH_MODE=off (default): never
  - CHIPASSIST_BATCH_MODE=auto: reports uploaded under raw-reports/overnight/,
    or with at least CHIPASSIST_BATCH_THRESHOLD violations (default 500)
  - CHIPASSIST_BATCH_MODE=always: every report that is big enough
  In every mode a job needs at least CHIPASSIST_BATCH_MIN_RECORDS records
  (Bedrock's default minimum per job is 100); smaller reports are classified
  on demand as before.

Env vars
  CHIPASSIST_BATCH_MODE         off | auto | always
  CHIPASSIST_BATCH_ROLE_ARN     service role Bedrock assumes to read/write S3 (required)
  CHIPASSIST_BATCH_MODEL_ID     default = CHIPASSIST_MODEL_ARN (Sonnet 4.6 profile)
  CHIPASSIST_BATCH_THRESHOLD    default 500 violations
  CHIPASSIST_BATCH_MIN_RECORDS  default 100
  CHIPASSIST_BATCH_PREFIX       default batch-jobs/

CLI
  python batch_triage.py submit drc samples/drc_sample.txt   # needs >= 100 records
  python batch_triage.py status <job_arn>
"""

from __future__ import annotations

import json
import os
import posixpath
import sys
import uuid
from datetime import datetime, timezone
from typing import Optional

import prompts

BATCH_PREFIX = os.getenv("CHIPASSIST_BATCH_PREFIX", "batch-jobs/")
INPUT_PREFIX = BATCH_PREFIX + "input/"
META_PREFIX = BATCH_PREFIX + "meta/"
OUTPUT_PREFIX = BATCH_PREFIX + "output/"
OVERNIGHT_PREFIX = "raw-reports/overnight/"
MAX_VIOLATIONS_PER_RECORD = 25  # same batch size as the on-demand classifier
ANTHROPIC_VERSION = "bedrock-2023-05-31"


def _min_records() -> int:
    return int(os.getenv("CHIPASSIST_BATCH_MIN_RECORDS", "100"))


def batch_mode() -> str:
    return os.getenv("CHIPASSIST_BATCH_MODE", "off").lower()


def should_batch(n_violations: int, key: str = "") -> bool:
    """Decide whether a parsed report goes to batch inference."""
    mode = batch_mode()
    if mode not in ("auto", "always") or not os.getenv("CHIPASSIST_BATCH_ROLE_ARN"):
        return False
    if n_violations < _min_records():
        return False  # too small for one job; classify on demand
    if mode == "always":
        return True
    threshold = int(os.getenv("CHIPASSIST_BATCH_THRESHOLD", "500"))
    return key.startswith(OVERNIGHT_PREFIX) or n_violations >= threshold


def chunk_size(n_violations: int) -> int:
    """Violations per record: as many as the on-demand classifier uses (25),
    but small enough that the job still has the minimum number of records."""
    return max(1, min(MAX_VIOLATIONS_PER_RECORD, n_violations // _min_records()))


def _to_anthropic(messages: list[dict]) -> list[dict]:
    """Converse-style messages -> Anthropic Messages API format (InvokeModel)."""
    out = []
    for m in messages:
        blocks = [{"type": "text", "text": b["text"]} for b in m.get("content", []) if "text" in b]
        out.append({"role": m["role"], "content": blocks})
    return out


def build_records(kind: str, violations: list[str], per_record: Optional[int] = None) -> list[dict]:
    """One JSONL record per group of violations, numbered id=1..N across the report."""
    import classifier

    spec = classifier.KINDS[kind]
    per_record = per_record or chunk_size(len(violations))
    few_shot = _to_anthropic(prompts.build_few_shot_messages(spec["examples"]))
    records = []
    for start in range(0, len(violations), per_record):
        batch = violations[start:start + per_record]
        numbered = [v if v.lstrip().startswith("id=") else f"id={start + i + 1} {v}"
                    for i, v in enumerate(batch)]
        records.append({
            "recordId": f"R{start // per_record + 1:06d}",
            "modelInput": {
                "anthropic_version": ANTHROPIC_VERSION,
                "max_tokens": 8000,
                "temperature": 0.0,
                "system": spec["system"],
                "messages": few_shot + [{"role": "user", "content": [
                    {"type": "text", "text": "Classify:\n" + "\n".join(numbered)}]}],
            },
        })
    return records


def _job_name(kind: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"chipassist-{kind}-{stamp}-{uuid.uuid4().hex[:6]}"


def submit(kind: str, violations: list[str], source_uri: str, bucket: str,
           s3=None, bedrock=None) -> dict:
    """Write the batch input + metadata to S3 and start a Bedrock batch job."""
    import boto3

    region = os.getenv("AWS_REGION", "us-east-1")
    s3 = s3 or boto3.client("s3", region_name=region)
    bedrock = bedrock or boto3.client("bedrock", region_name=region)
    role_arn = os.environ["CHIPASSIST_BATCH_ROLE_ARN"]
    model_id = os.getenv("CHIPASSIST_BATCH_MODEL_ID") or os.getenv(
        "CHIPASSIST_MODEL_ARN", "us.anthropic.claude-sonnet-4-6")

    run_id = _job_name(kind)
    records = build_records(kind, violations)
    input_key = f"{INPUT_PREFIX}{run_id}.jsonl"
    s3.put_object(Bucket=bucket, Key=input_key, ContentType="application/jsonl",
                  Body="\n".join(json.dumps(r) for r in records).encode("utf-8"))

    resp = bedrock.create_model_invocation_job(
        jobName=run_id,
        roleArn=role_arn,
        modelId=model_id,
        inputDataConfig={"s3InputDataConfig": {"s3Uri": f"s3://{bucket}/{input_key}",
                                               "s3InputFormat": "JSONL"}},
        outputDataConfig={"s3OutputDataConfig": {"s3Uri": f"s3://{bucket}/{OUTPUT_PREFIX}"}},
        timeoutDurationInHours=24,
    )
    meta = {"run_id": run_id, "kind": kind, "source": source_uri, "model_id": model_id,
            "job_arn": resp.get("jobArn"), "violations": violations,
            "records": len(records), "submitted_at": datetime.now(timezone.utc).isoformat()}
    s3.put_object(Bucket=bucket, Key=f"{META_PREFIX}{run_id}.json", ContentType="application/json",
                  Body=json.dumps(meta).encode("utf-8"))
    return {"mode": "batch", "run_id": run_id, "job_arn": resp.get("jobArn"),
            "records": len(records), "violations": len(violations)}


def is_batch_output(key: str) -> bool:
    return key.startswith(OUTPUT_PREFIX) and key.endswith(".jsonl.out")


def run_id_from_output_key(key: str) -> str:
    """batch-jobs/output/<job_id>/<run_id>.jsonl.out -> <run_id>"""
    return posixpath.basename(key)[: -len(".jsonl.out")]


def parse_output(kind: str, text: str, violations: list[str], source_uri: str) -> tuple[list[dict], list[str]]:
    """Turn Bedrock batch output lines into validated classifier rows."""
    import classifier

    spec = classifier.KINDS[kind]
    rows, errors = [], []
    for line in text.splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        rid = rec.get("recordId", "?")
        if rec.get("error"):
            errors.append(f"{rid}: {rec['error']}")
            continue
        content = (rec.get("modelOutput") or {}).get("content") or []
        out_text = "".join(b.get("text", "") for b in content if b.get("type") == "text")
        try:
            parsed = classifier.ViolationClassifier._parse_json_array(out_text)
        except ValueError as exc:
            errors.append(f"{rid}: {exc}")
            continue
        for row in parsed:
            row = classifier.ViolationClassifier._validate(row, spec, None)
            try:
                idx = int(row.get("id")) - 1
            except (TypeError, ValueError):
                idx = -1
            row["source"] = source_uri
            if 0 <= idx < len(violations):
                row["record"] = violations[idx]
            rows.append(row)
    rows.sort(key=lambda r: int(r.get("id") or 0) if str(r.get("id", "")).isdigit() else 0)
    return rows, errors


def collect(bucket: str, output_key: str, s3=None, store=None) -> dict:
    """Read a finished batch output file and store the classified run in DynamoDB."""
    import boto3

    s3 = s3 or boto3.client("s3", region_name=os.getenv("AWS_REGION", "us-east-1"))
    run_id = run_id_from_output_key(output_key)
    meta = json.loads(s3.get_object(Bucket=bucket, Key=f"{META_PREFIX}{run_id}.json")["Body"].read())
    text = s3.get_object(Bucket=bucket, Key=output_key)["Body"].read().decode("utf-8", errors="replace")
    rows, errors = parse_output(meta["kind"], text, meta["violations"], meta["source"])
    if store is None:
        from results_store import ResultsStore

        store = ResultsStore()
    if rows:
        store.save_run(meta["kind"], rows, run_id=run_id)  # same run_id: safe to re-run
    return {"mode": "batch-collect", "run_id": run_id, "classified": len(rows),
            "needs_review": sum(1 for r in rows if r.get("needs_review")),
            "critical": sum(1 for r in rows if r.get("severity") == "critical"),
            "record_errors": errors[:20], "expected_violations": len(meta["violations"])}


if __name__ == "__main__":
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass
    args = sys.argv[1:]
    if args[:1] == ["submit"] and len(args) == 3:
        import classifier

        pairs = classifier.load_violations(args[1], args[2])
        vios = [v for v, _ in pairs]
        if len(vios) < _min_records():
            print(f"Only {len(vios)} violations; a batch job needs at least {_min_records()}.")
            sys.exit(1)
        bucket = os.getenv("CHIPASSIST_BUCKET")
        if not bucket:
            print("Set CHIPASSIST_BUCKET to your knowledge-lake bucket name.")
            sys.exit(1)
        print(json.dumps(submit(args[1], vios, args[2], bucket), indent=2))
    elif args[:1] == ["status"] and len(args) == 2:
        import boto3

        job = boto3.client("bedrock", region_name=os.getenv("AWS_REGION", "us-east-1")) \
            .get_model_invocation_job(jobIdentifier=args[1])
        print(json.dumps({k: str(job.get(k)) for k in ("jobName", "status", "message",
                                                        "submitTime", "endTime")}, indent=2))
    else:
        print(__doc__)
