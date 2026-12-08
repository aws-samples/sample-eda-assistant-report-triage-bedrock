"""
ChipAssist - shared answer cache in DynamoDB

New engineers ask the same questions again and again ("what is the SDC command
for a 500 MHz clock?"). The first answer is stored here, keyed by a normalized
form of the question, so later askers get an instant reply without a
Retrieve + model call.

Table: chipassist-answer-cache  (override with CHIPASSIST_ANSWER_CACHE_TABLE)
  pk   (S)  sha256 of "<version>|<kb_id>|<mode>|<normalized question>"
  ttl  (N)  epoch seconds; DynamoDB TTL deletes stale answers automatically
Other attributes: question, normalized, mode, model_id, answer, sources (JSON),
created_at, hits.

Rules
  - Only first-turn questions are cached; follow-ups depend on the conversation.
  - "Not found" answers are not cached, so they can improve after a KB sync.
  - Bump CHIPASSIST_ANSWER_CACHE_VERSION after a big Knowledge Base sync to
    start a fresh cache (old entries simply expire through TTL).
  - Cache errors never break an answer: they are logged and ignored.

Env vars
  CHIPASSIST_ANSWER_CACHE        on (default) | off
  CHIPASSIST_ANSWER_CACHE_TABLE  default chipassist-answer-cache
  CHIPASSIST_ANSWER_CACHE_TTL_DAYS  default 7
  CHIPASSIST_ANSWER_CACHE_VERSION   default v1

CLI
  python answer_cache.py create-table
  python answer_cache.py get "What is the SDC command for a 500MHz clock?"
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import time
import unicodedata
from typing import Optional

logger = logging.getLogger("chipassist.cache")

TABLE = os.getenv("CHIPASSIST_ANSWER_CACHE_TABLE", "chipassist-answer-cache")
NOT_FOUND_MARKER = "couldn't find this in the chipassist knowledge base"

# Filler words that don't change the meaning of a lookup question.
_FILLER = {"please", "pls", "plz", "kindly", "hi", "hello", "hey", "thanks", "thank", "you",
           "can", "could", "would", "will", "you", "tell", "me", "the", "a", "an"}
_UNIT_FIXES = [
    (re.compile(r"(\d+(?:\.\d+)?)\s*(mhz|ghz|khz|ns|ps|um|nm|mm|gb|mb|kb|%)\b"), r"\1\2"),
]


def normalize_question(question: str) -> str:
    """Reduce trivial variations so equivalent questions share one cache entry.

    "What is the SDC command for a 500 MHz clock?" and
    "what is the sdc command for a 500mhz clock"  -> same key.
    Commands, numbers, units and identifiers are kept, because they change
    the answer.
    """
    q = unicodedata.normalize("NFKC", question or "").lower().strip()
    q = q.replace("\u2019", "'").replace("\u2018", "'")
    for pat, repl in _UNIT_FIXES:
        q = pat.sub(repl, q)
    q = re.sub(r"[?!.,;:]+(\s|$)", r"\1", q)      # sentence punctuation, keep 0.065 / -n
    q = re.sub(r"\s+", " ", q).strip()
    words = [w for w in q.split(" ") if w not in _FILLER]
    return " ".join(words) or q


def cache_key(normalized: str, mode: str, kb_id: str, version: str) -> str:
    raw = f"{version}|{kb_id}|{mode}|{normalized}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def is_cacheable_answer(answer: str) -> bool:
    a = (answer or "").strip()
    return bool(a) and NOT_FOUND_MARKER not in a.lower()


class AnswerCache:
    """Small wrapper around one DynamoDB table. Safe to share across threads."""

    def __init__(self, table_name: str = TABLE, region: Optional[str] = None,
                 ttl_days: Optional[float] = None, version: Optional[str] = None, table=None):
        if table is None:
            import boto3
            from botocore.config import Config

            table = boto3.resource(
                "dynamodb",
                config=Config(region_name=region or os.getenv("AWS_REGION", "us-east-1"),
                              retries={"max_attempts": 3, "mode": "adaptive"},
                              connect_timeout=2, read_timeout=2),
            ).Table(table_name)
        self.table = table
        self.ttl_s = int(float(ttl_days if ttl_days is not None
                               else os.getenv("CHIPASSIST_ANSWER_CACHE_TTL_DAYS", "7")) * 86400)
        self.version = version or os.getenv("CHIPASSIST_ANSWER_CACHE_VERSION", "v1")

    @classmethod
    def from_env(cls, region: Optional[str] = None) -> Optional["AnswerCache"]:
        if os.getenv("CHIPASSIST_ANSWER_CACHE", "on").lower() in ("off", "false", "0", "no"):
            return None
        try:
            return cls(region=region)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Answer cache disabled: %s", exc)
            return None

    def _key(self, question: str, mode: str, kb_id: str) -> tuple[str, str]:
        norm = normalize_question(question)
        return cache_key(norm, mode, kb_id, self.version), norm

    def get(self, question: str, mode: str, kb_id: str) -> Optional[dict]:
        """Return the cached entry, or None on a miss, expiry or any error."""
        try:
            pk, _ = self._key(question, mode, kb_id)
            item = self.table.get_item(Key={"pk": pk}).get("Item")
            if not item or int(item.get("ttl", 0)) < time.time():
                return None
            # Best-effort hit counter; never block the answer on it.
            try:
                self.table.update_item(Key={"pk": pk}, UpdateExpression="ADD hits :one",
                                       ExpressionAttributeValues={":one": 1})
            except Exception:  # noqa: BLE001
                pass
            return {
                "answer": item["answer"],
                "sources": json.loads(item.get("sources") or "[]"),
                "model_id": item.get("model_id"),
                "created_at": int(item.get("created_at", 0)),
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("Answer cache read failed: %s", exc)
            return None

    def put(self, question: str, mode: str, kb_id: str, answer: str,
            sources: list[dict], model_id: str) -> bool:
        if not is_cacheable_answer(answer):
            return False
        try:
            pk, norm = self._key(question, mode, kb_id)
            now = int(time.time())
            self.table.put_item(Item={
                "pk": pk, "question": question[:2000], "normalized": norm[:2000], "mode": mode,
                "model_id": model_id, "answer": answer, "sources": json.dumps(sources),
                "created_at": now, "ttl": now + self.ttl_s, "hits": 0,
            })
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Answer cache write failed: %s", exc)
            return False


def create_table(table_name: str = TABLE, region: Optional[str] = None) -> None:
    import boto3

    client = boto3.client("dynamodb", region_name=region or os.getenv("AWS_REGION", "us-east-1"))
    client.create_table(
        TableName=table_name,
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        SSESpecification={"Enabled": True, "SSEType": "KMS"},
    )
    client.get_waiter("table_exists").wait(TableName=table_name)
    client.update_time_to_live(TableName=table_name,
                               TimeToLiveSpecification={"Enabled": True, "AttributeName": "ttl"})
    print(f"Created {table_name} with TTL on 'ttl'")


if __name__ == "__main__":
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass
    args = sys.argv[1:]
    if args[:1] == ["create-table"]:
        create_table()
    elif args[:1] == ["get"] and len(args) >= 2:
        q = " ".join(args[1:])
        import prompts

        hit = AnswerCache().get(q, prompts.mode_for(q), os.getenv("CHIPASSIST_KB_ID", ""))
        print(json.dumps(hit, indent=2) if hit else f"miss (normalized: {normalize_question(q)!r})")
    else:
        print(__doc__)
