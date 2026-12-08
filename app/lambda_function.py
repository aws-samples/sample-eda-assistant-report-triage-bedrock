"""
ChipAssist — end-to-end report pipeline Lambda (parse, classify, store in DynamoDB)

Triggers: S3 ObjectCreated on s3://<bucket>/raw-reports/            (new report)
          S3 ObjectCreated on s3://<bucket>/batch-jobs/output/*.jsonl.out (batch job done)
Flow   : parse -> write records to the lake -> classify with Claude -> save to DynamoDB
           DRC    -> s3://<bucket>/drc-rules/parsed/<name>.txt
           Timing -> s3://<bucket>/timing-reports/parsed/<name>.txt
           JSON   -> s3://<bucket>/raw-reports/parsed-json/<name>.json
           Results-> DynamoDB chipassist-classifications (one run per report)
         Large or overnight reports (raw-reports/overnight/) go to Bedrock batch
         inference instead (see batch_triage.py); their results are stored
         when the batch output file lands.

Env vars
  AUTO_CLASSIFY        true (default) | false  -> false = parse only
  CHIPASSIST_MODEL_ARN default us.anthropic.claude-sonnet-4-6
  CHIPASSIST_TABLE     default chipassist-classifications
  OUTPUT_BUCKET        default = source bucket
  CHIPASSIST_BATCH_*   batch inference settings (see batch_triage.py); off by default

Package: zip lambda_function.py report_parser.py classifier.py prompts.py results_store.py
             bedrock_cache.py batch_triage.py
"""

from __future__ import annotations

import gzip
import json
import os
import posixpath
import time
import urllib.parse
from dataclasses import asdict

import boto3

import batch_triage
from report_parser import parse_report, to_records

s3 = boto3.client("s3")
OUT_PREFIX = {"drc": "drc-rules/parsed/", "timing": "timing-reports/parsed/"}
RAW_PREFIX = "raw-reports/"
AUTO_CLASSIFY = os.getenv("AUTO_CLASSIFY", "true").lower() == "true"

# Created once per container and reused across invocations
_classifier = None
_store = None


def _get_classifier():
    global _classifier
    if _classifier is None:
        from classifier import ViolationClassifier
        _classifier = ViolationClassifier()
    return _classifier


def _get_store():
    global _store
    if _store is None:
        from results_store import ResultsStore
        _store = ResultsStore()
    return _store


def _classify_and_store(kind: str, records: list[str], txt_uri: str) -> dict:
    t0 = time.perf_counter()
    rows = _get_classifier().classify(kind, records)
    for i, row in enumerate(rows):
        idx = int(row.get("id", i + 1)) - 1
        row["source"] = txt_uri
        if 0 <= idx < len(records):
            row["record"] = records[idx]
    run_id = _get_store().save_run(kind, rows)
    return {
        "run_id": run_id,
        "classified": len(rows),
        "needs_review": sum(1 for r in rows if r.get("needs_review")),
        "critical": sum(1 for r in rows if r.get("severity") == "critical"),
        "classify_s": round(time.perf_counter() - t0, 1),
    }


def _process(bucket: str, key: str) -> dict:
    body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    if key.endswith(".gz"):
        body = gzip.decompress(body)
    fmt, vios = parse_report(body.decode("utf-8", errors="replace"))

    result = {"source": f"s3://{bucket}/{key}", "format": fmt, "violations": len(vios), "outputs": []}
    if not vios:
        print(json.dumps({**result, "note": "no violations or unknown format"}))
        return result

    out_bucket = os.getenv("OUTPUT_BUCKET", bucket)
    name = posixpath.basename(key)
    for suffix in (".gz", ".rpt", ".rdb", ".db", ".txt", ".log"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    kind = vios[0].kind

    # 1) Parsed records for the lake
    txt_key = f"{OUT_PREFIX[kind]}{name}.txt"
    s3.put_object(Bucket=out_bucket, Key=txt_key, Body=to_records(vios).encode("utf-8"),
                  ContentType="text/plain")
    json_key = f"{RAW_PREFIX}parsed-json/{name}.json"  # kept out of KB-indexed folders
    s3.put_object(Bucket=out_bucket, Key=json_key,
                  Body=json.dumps({"format": fmt, "source": result["source"],
                                   "violations": [asdict(v) for v in vios]}, indent=2).encode("utf-8"),
                  ContentType="application/json")
    txt_uri = f"s3://{out_bucket}/{txt_key}"
    result["outputs"] = [txt_uri, f"s3://{out_bucket}/{json_key}"]

    # 2) Classify + store (parse output is already saved even if this fails)
    if AUTO_CLASSIFY:
        records = [v.record for v in vios]
        # 2a) Large or overnight report -> Bedrock batch inference (lower cost, async)
        if batch_triage.should_batch(len(records), key):
            try:
                result["classification"] = batch_triage.submit(kind, records, txt_uri, out_bucket, s3=s3)
                print(json.dumps(result))
                return result
            except Exception as exc:  # noqa: BLE001 - fall back to on-demand below
                result["batch_error"] = f"{type(exc).__name__}: {exc}"
        # 2b) On-demand classification, results in seconds
        try:
            result["classification"] = _classify_and_store(kind, records, txt_uri)
        except Exception as exc:  # noqa: BLE001
            result["classification_error"] = f"{type(exc).__name__}: {exc}"

    print(json.dumps(result))
    return result


def _collect_batch(bucket: str, key: str) -> dict:
    """A batch job finished: store its classified violations in DynamoDB."""
    result = batch_triage.collect(bucket, key, s3=s3, store=_get_store())
    result["source"] = f"s3://{bucket}/{key}"
    print(json.dumps(result))
    return result


def lambda_handler(event, context):
    results = []
    for rec in event.get("Records", []):
        bucket = rec["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(rec["s3"]["object"]["key"])
        try:
            if batch_triage.is_batch_output(key):
                results.append(_collect_batch(bucket, key))
                continue
            if not key.startswith(RAW_PREFIX) or key.startswith(f"{RAW_PREFIX}parsed-json/"):
                continue  # loop guard
            results.append(_process(bucket, key))
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"source": f"s3://{bucket}/{key}", "error": str(exc)}))
            results.append({"source": key, "error": str(exc)})
    return {"processed": len(results), "results": results}
