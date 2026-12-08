"""
ChipAssist - store classification results in DynamoDB

Table: chipassist-classifications  (override with CHIPASSIST_TABLE)

Key design
  pk  (S)  RUN#<run_id>          one partition per classifier run
  sk  (S)  VIOL#<0001>           one item per violation
  GSI kind-ts-index:
      kind    (S)  drc | timing   partition key
      run_ts  (S)  ISO-8601 UTC   sort key  -> "all DRC results in October"

Each item also has: category (DRC category or timing violation_type),
severity, confidence, needs_review, root_cause, fix / fix_strategies,
source, record (the original violation line) and run_date (YYYY-MM-DD).

Usage
    from results_store import ResultsStore
    store = ResultsStore()
    run_id = store.save_run("drc", rows)
    store.trend("drc", since="2026-10-01")

CLI
    python results_store.py create-table          # one-time setup
    python results_store.py trend drc [--since 2026-10-01]
    python results_store.py show <run_id>
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

TABLE = os.getenv("CHIPASSIST_TABLE", "chipassist-classifications")
GSI = "kind-ts-index"


def _to_dynamo(value):
    """DynamoDB rejects Python floats and empty strings; convert recursively."""
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: _to_dynamo(v) for k, v in value.items() if v is not None and v != ""}
    if isinstance(value, list):
        return [_to_dynamo(v) for v in value]
    return value


def _from_dynamo(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _from_dynamo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_from_dynamo(v) for v in value]
    return value


def build_items(kind: str, rows: list[dict], run_id: str, run_ts: str,
                records: Optional[list[str]] = None) -> list[dict]:
    type_field = "category" if kind == "drc" else "violation_type"
    items = []
    for i, row in enumerate(rows, 1):
        vid = int(row.get("id", i))
        item = {
            "pk": f"RUN#{run_id}",
            "sk": f"VIOL#{vid:04d}",
            "run_id": run_id,
            "run_ts": run_ts,
            "run_date": run_ts[:10],
            "kind": kind,
            "violation_id": vid,
            "category": row.get(type_field, "other"),
            "severity": row.get("severity"),
            "confidence": row.get("confidence"),
            "needs_review": bool(row.get("needs_review")),
            "root_cause": row.get("root_cause"),
            "source": row.get("source"),
            "model_latency_s": row.get("batch_latency_s"),
        }
        if kind == "drc":
            item["fix"] = row.get("fix")
        else:
            item["fix_strategies"] = row.get("fix_strategies")
        if row.get("record"):
            item["record"] = row["record"]
        elif records and 0 < vid <= len(records):
            item["record"] = records[vid - 1]
        items.append(_to_dynamo(item))
    return items


class ResultsStore:
    def __init__(self, table_name: str = TABLE, region: Optional[str] = None, table=None):
        if table is None:
            import boto3
            table = boto3.resource(
                "dynamodb", region_name=region or os.getenv("AWS_REGION", "us-east-1")
            ).Table(table_name)
        self.table = table

    def save_run(self, kind: str, rows: list[dict], records: Optional[list[str]] = None,
                 run_id: Optional[str] = None) -> str:
        run_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        run_id = run_id or f"{run_ts}-{kind}-{uuid.uuid4().hex[:6]}"
        items = build_items(kind, rows, run_id, run_ts, records)
        with self.table.batch_writer() as bw:  # batches of 25, retries unprocessed items
            for it in items:
                bw.put_item(Item=it)
        return run_id

    def get_run(self, run_id: str) -> list[dict]:
        from boto3.dynamodb.conditions import Key
        resp = self.table.query(KeyConditionExpression=Key("pk").eq(f"RUN#{run_id}"))
        return [_from_dynamo(i) for i in resp.get("Items", [])]

    def query_kind(self, kind: str, since: Optional[str] = None) -> list[dict]:
        from boto3.dynamodb.conditions import Key
        cond = Key("kind").eq(kind)
        if since:
            cond = cond & Key("run_ts").gte(since)
        items, kwargs = [], {"IndexName": GSI, "KeyConditionExpression": cond}
        while True:
            resp = self.table.query(**kwargs)
            items += resp.get("Items", [])
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        return [_from_dynamo(i) for i in items]

    def trend(self, kind: str, since: Optional[str] = None) -> dict:
        return summarize(self.query_kind(kind, since))


def summarize(items: list[dict]) -> dict:
    """Counts per day / category / severity, plus repeat offenders."""
    by_day: dict[str, Counter] = {}
    for it in items:
        by_day.setdefault(it["run_date"], Counter())[it["severity"]] += 1
    return {
        "total": len(items),
        "runs": len({it["run_id"] for it in items}),
        "needs_review": sum(1 for it in items if it.get("needs_review")),
        "by_category": dict(Counter(it["category"] for it in items).most_common()),
        "by_severity": dict(Counter(it["severity"] for it in items)),
        "by_day": {d: dict(c) for d, c in sorted(by_day.items())},
        "top_sources": dict(Counter(it.get("source", "?") for it in items).most_common(5)),
    }


def create_table(table_name: str = TABLE, region: Optional[str] = None) -> None:
    import boto3
    client = boto3.client("dynamodb", region_name=region or os.getenv("AWS_REGION", "us-east-1"))
    client.create_table(
        TableName=table_name,
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"}
                              for n in ("pk", "sk", "kind", "run_ts")],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"},
                   {"AttributeName": "sk", "KeyType": "RANGE"}],
        GlobalSecondaryIndexes=[{
            "IndexName": GSI,
            "KeySchema": [{"AttributeName": "kind", "KeyType": "HASH"},
                          {"AttributeName": "run_ts", "KeyType": "RANGE"}],
            "Projection": {"ProjectionType": "ALL"},
        }],
        SSESpecification={"Enabled": True, "SSEType": "KMS"},
    )
    client.get_waiter("table_exists").wait(TableName=table_name)
    print(f"Created {table_name} with GSI {GSI}")


if __name__ == "__main__":
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    args = sys.argv[1:]
    if args[:1] == ["create-table"]:
        create_table()
    elif args[:1] == ["trend"] and len(args) >= 2:
        since = args[args.index("--since") + 1] if "--since" in args else None
        print(json.dumps(ResultsStore().trend(args[1], since), indent=2))
    elif args[:1] == ["show"] and len(args) == 2:
        print(json.dumps(ResultsStore().get_run(args[1]), indent=2))
    else:
        print(__doc__)
