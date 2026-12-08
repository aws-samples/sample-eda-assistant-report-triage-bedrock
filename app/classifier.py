"""
ChipAssist — DRC + timing classification

Takes violations already parsed into short text records (report_parser.py
produces these), classifies them with Claude via the Converse API using the
few-shot prompts in prompts.py, validates the JSON, and returns rows ready
for a Streamlit table or DynamoDB.

Input sources
  - Local file:        samples/drc_sample.txt
  - S3 object:         s3://amzn-s3-demo-bucket/drc-rules/drc_sample.txt
  - S3 prefix (folder): s3://amzn-s3-demo-bucket/timing-reports/
  - Default (no path): the knowledge lake folder for the kind
        drc    -> s3://$CHIPASSIST_BUCKET/drc-rules/
        timing -> s3://$CHIPASSIST_BUCKET/timing-reports/

Usage
    from classifier import ViolationClassifier
    clf = ViolationClassifier()
    rows = clf.classify("drc", ["rule=M1.S.1 'Metal1 spacing < 0.065um' at (234,567)"])

CLI
    python classifier.py drc                      # read all DRC samples from the lake
    python classifier.py timing                   # read all STA samples from the lake
    python classifier.py drc s3://amzn-s3-demo-bucket/drc-rules/drc_sample.txt
    python classifier.py drc samples/drc_sample.txt   # local file still works
    python report_parser.py samples/pt_timing.rpt | python classifier.py timing -   # piped
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from typing import Optional

import boto3
from botocore.config import Config

import bedrock_cache
import prompts

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

KINDS = {
    "drc": {
        "system": prompts.DRC_SYSTEM_PROMPT,
        "examples": prompts.DRC_FEW_SHOT,
        "type_field": "category",
        "allowed": prompts.DRC_CATEGORIES,
    },
    "timing": {
        "system": prompts.TIMING_SYSTEM_PROMPT,
        "examples": prompts.TIMING_FEW_SHOT,
        "type_field": "violation_type",
        "allowed": prompts.TIMING_CATEGORIES,
    },
}

# ---------------------------------------------------------------------------
# Knowledge-lake loading
# ---------------------------------------------------------------------------
# No default bucket name (S3 names are global); set CHIPASSIST_BUCKET to your own bucket.
LAKE_BUCKET = os.getenv("CHIPASSIST_BUCKET", "")
LAKE_PREFIXES = {"drc": "drc-rules/", "timing": "timing-reports/"}
TEXT_SUFFIXES = (".txt", ".rpt", ".log", ".drc", ".sta")

# Only lines that look like violation records are classified, so rule-deck
# prose or methodology text in the same folder is skipped.
_RECORD_START = {"drc": ("rule=", "id="), "timing": ("type=", "id=")}


def _parse_s3_uri(uri: str) -> tuple[str, str]:
    body = uri[len("s3://"):]
    bucket, _, key = body.partition("/")
    return bucket, key


def _record_lines(kind: str, text: str) -> list[str]:
    starts = _RECORD_START[kind]
    return [ln.strip() for ln in text.splitlines() if ln.strip().startswith(starts)]


def load_violations(kind: str, source: Optional[str] = None,
                    region: Optional[str] = None) -> list[tuple[str, str]]:
    """Return (violation_line, source_location) pairs.

    source may be a local path, an s3:// object, an s3:// prefix, or None
    (= the default knowledge-lake folder for this kind).
    """
    if source is None:
        if not LAKE_BUCKET:
            raise ValueError("No source given and CHIPASSIST_BUCKET is not set. "
                             "Pass a file or s3:// path, or set CHIPASSIST_BUCKET to your bucket name.")
        source = f"s3://{LAKE_BUCKET}/{LAKE_PREFIXES[kind]}"

    # Piped input: "-" (or /dev/stdin, which Windows Python can't open)
    if source in ("-", "/dev/stdin", "/proc/self/fd/0"):
        text = sys.stdin.read()
        return [(ln, "stdin") for ln in _record_lines(kind, text)]

    # Local file
    if not source.startswith("s3://"):
        with open(source, encoding="utf-8") as f:
            return [(ln, source) for ln in _record_lines(kind, f.read())]

    s3 = boto3.client("s3", region_name=region or os.getenv("AWS_REGION", "us-east-1"))
    bucket, key = _parse_s3_uri(source)

    # Single object vs. prefix
    if key and not key.endswith("/"):
        keys = [key]
    else:
        keys = []
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=key):
            for obj in page.get("Contents", []):
                k = obj["Key"]
                if k.endswith(TEXT_SUFFIXES) and not k.endswith(".metadata.json"):
                    keys.append(k)

    out: list[tuple[str, str]] = []
    for k in keys:
        body = s3.get_object(Bucket=bucket, Key=k)["Body"].read().decode("utf-8", errors="replace")
        loc = f"s3://{bucket}/{k}"
        out.extend((ln, loc) for ln in _record_lines(kind, body))
    return out


class ViolationClassifier:
    def __init__(self, model_id: Optional[str] = None, region: Optional[str] = None,
                 batch_size: int = 25, rag=None):
        self.region = region or os.getenv("AWS_REGION", "us-east-1")
        self.model_id = model_id or os.getenv("CHIPASSIST_MODEL_ARN", "us.anthropic.claude-sonnet-4-6")
        self.batch_size = batch_size
        self.rag = rag  # optional ChipAssistRAG to pull rule-deck/methodology context
        self.last_usage: dict = {}  # token usage of the last batch, incl. cache reads
        self.llm = boto3.client(
            "bedrock-runtime",
            config=Config(region_name=self.region, retries={"max_attempts": 5, "mode": "adaptive"},
                          read_timeout=120),
        )

    # ------------------------------------------------------------------
    def classify(self, kind: str, violations: list[str]) -> list[dict]:
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {list(KINDS)}")
        rows: list[dict] = []
        for start in range(0, len(violations), self.batch_size):
            batch = violations[start:start + self.batch_size]
            numbered = [v if v.lstrip().startswith("id=") else f"id={start + i + 1} {v}"
                        for i, v in enumerate(batch)]
            rows.extend(self._classify_batch(kind, numbered))
        return rows

    def classify_from_lake(self, kind: str, source: Optional[str] = None) -> list[dict]:
        """Load violations from the knowledge lake (or a path) and classify them.

        Each result row gets a `source` field with the S3 file it came from.
        """
        pairs = load_violations(kind, source, self.region)
        if not pairs:
            return []
        rows = self.classify(kind, [v for v, _ in pairs])
        for i, row in enumerate(rows):
            idx = int(row.get("id", i + 1)) - 1
            row["source"] = pairs[idx][1] if 0 <= idx < len(pairs) else None
            row["record"] = pairs[idx][0] if 0 <= idx < len(pairs) else None
        return rows

    def _reference_context(self, kind: str, batch: list[str]) -> str:
        if not self.rag:
            return ""
        query = ("DRC rule fixes: " if kind == "drc" else "timing closure fixes: ") + " ".join(batch[:5])[:800]
        try:
            srcs = self.rag.retrieve_only(query)
        except Exception:  # noqa: BLE001
            return ""
        return "\n\nReference context:\n" + "\n\n".join(f"[{i}] {s.snippet}" for i, s in enumerate(srcs, 1))

    def build_request(self, kind: str, batch: list[str]) -> dict:
        """Converse request for one batch. The system prompt and few-shot examples
        are the same for every batch, so they end with a cache point; only the
        violations after it change."""
        spec = KINDS[kind]
        messages = prompts.build_few_shot_messages(spec["examples"])
        system = [{"text": spec["system"]}]
        if bedrock_cache.prompt_cache_enabled(self.model_id):
            system.append(dict(bedrock_cache.CACHE_POINT))
            if messages:
                messages[-1]["content"].append(dict(bedrock_cache.CACHE_POINT))
        messages.append({"role": "user", "content": [{"text": "Classify:\n" + "\n".join(batch)
                                                      + self._reference_context(kind, batch)}]})
        return {
            "modelId": self.model_id,
            "system": system,
            "messages": messages,
            "inferenceConfig": {"maxTokens": 8000, "temperature": 0.0},
        }

    def _classify_batch(self, kind: str, batch: list[str]) -> list[dict]:
        spec = KINDS[kind]
        t0 = time.perf_counter()
        resp = bedrock_cache.converse_with_cache_fallback(self.llm, self.build_request(kind, batch))
        self.last_usage = bedrock_cache.usage_summary(resp.get("usage"))
        text = "".join(b.get("text", "") for b in resp["output"]["message"]["content"])
        rows = self._parse_json_array(text)
        latency = round(time.perf_counter() - t0, 2)
        return [self._validate(r, spec, latency) for r in rows]

    # ------------------------------------------------------------------
    @staticmethod
    def _parse_json_array(text: str) -> list[dict]:
        m = re.search(r"\[.*\]", text, re.DOTALL)
        if not m:
            raise ValueError(f"Model did not return a JSON array:\n{text[:500]}")
        data = json.loads(m.group(0))
        return [d for d in data if isinstance(d, dict)]

    @staticmethod
    def _validate(row: dict, spec: dict, latency: float) -> dict:
        tf = spec["type_field"]
        if row.get(tf) not in spec["allowed"]:
            row[tf] = "other"
        if row.get("severity") not in prompts.SEVERITIES:
            row["severity"] = "major"
        try:
            conf = float(row.get("confidence", 0.5))
        except (TypeError, ValueError):
            conf = 0.5
        row["confidence"] = max(0.0, min(1.0, conf))
        # Human-in-the-loop rule from the risk plan
        row["needs_review"] = row["severity"] == "critical" or row["confidence"] < 0.7
        row["batch_latency_s"] = latency
        return row


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--store"]
    store_results = "--store" in sys.argv
    if len(args) not in (1, 2) or args[0] not in KINDS:
        print("usage: python classifier.py {drc|timing} [local file | - (stdin) | s3://amzn-s3-demo-bucket/key | s3://amzn-s3-demo-bucket/prefix/] [--store]")
        print(f"       no path = s3://{LAKE_BUCKET}/{{drc-rules|timing-reports}}/")
        print("       --store  save results to the chipassist-classifications DynamoDB table")
        sys.exit(1)
    kind = args[0]
    src = args[1] if len(args) == 2 else None
    shown = src or f"s3://{LAKE_BUCKET}/{LAKE_PREFIXES[kind]}"
    print(f"Loading {kind} violations from {shown} ...", file=sys.stderr)
    t = time.perf_counter()
    out = ViolationClassifier().classify_from_lake(kind, src)
    if not out:
        print(f"No {kind} violation records found in {shown} "
              f"(lines must start with {' or '.join(_RECORD_START[kind])}).", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(out, indent=2))
    print(f"\n{len(out)} violations classified in {time.perf_counter() - t:.1f}s "
          f"(target < 30s for 50+); {sum(r['needs_review'] for r in out)} flagged for review", file=sys.stderr)
    if store_results:
        from results_store import ResultsStore
        store = ResultsStore()
        run_id = store.save_run(kind, out)
        print(f"Saved {len(out)} results to {store.table.name} as run {run_id}", file=sys.stderr)
