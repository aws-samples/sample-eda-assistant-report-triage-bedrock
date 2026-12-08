"""Convert recently added LSF / Yosys docs in your knowledge-lake bucket to .txt.

Usage:
    pip install boto3 pypdf python-docx
    python convert_chipassist_docs_to_text.py --days 7            # dry run
    python convert_chipassist_docs_to_text.py --days 7 --apply    # convert + upload

Text files are written next to each source as <key>.txt (or under --out-prefix).
"""
import argparse, io, re, sys
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import boto3

import os

# No default bucket name (S3 names are global); set CHIPASSIST_BUCKET or pass --bucket.
BUCKET = os.getenv("CHIPASSIST_BUCKET", "")
KEYWORDS = re.compile(r"lsf|yosys|openlava|volclava", re.I)
EXTS = (".pdf", ".html", ".htm", ".docx", ".md", ".rst", ".xml", ".json")


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(); self.out = []; self.skip = 0
    def handle_starttag(self, t, a):
        if t in ("script", "style"): self.skip += 1
        if t in ("p", "br", "div", "li", "h1", "h2", "h3", "h4", "tr", "pre"): self.out.append("\n")
    def handle_endtag(self, t):
        if t in ("script", "style") and self.skip: self.skip -= 1
    def handle_data(self, d):
        if not self.skip: self.out.append(d)


def to_text(key, data):
    k = key.lower()
    if k.endswith(".pdf"):
        from pypdf import PdfReader
        r = PdfReader(io.BytesIO(data))
        return "\n\n".join(f"--- Page {i+1} ---\n{p.extract_text() or ''}" for i, p in enumerate(r.pages))
    if k.endswith(".docx"):
        import docx
        return "\n".join(p.text for p in docx.Document(io.BytesIO(data)).paragraphs)
    s = data.decode("utf-8", errors="replace")
    if k.endswith((".html", ".htm")):
        p = _HTMLText(); p.feed(s)
        s = "".join(p.out)
    return re.sub(r"\n{3,}", "\n\n", s).strip() + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7, help="only objects modified in last N days")
    ap.add_argument("--prefix", default="", help="limit to an S3 prefix")
    ap.add_argument("--out-prefix", default="", help="e.g. text/ ; default = alongside source")
    ap.add_argument("--bucket", default=BUCKET, required=not BUCKET,
                    help="knowledge-lake bucket (default: $CHIPASSIST_BUCKET)")
    ap.add_argument("--profile", default=None)
    ap.add_argument("--apply", action="store_true", help="actually upload (otherwise dry run)")
    a = ap.parse_args()

    s3 = boto3.Session(profile_name=a.profile).client("s3")
    cutoff = datetime.now(timezone.utc) - timedelta(days=a.days)
    todo = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=a.bucket, Prefix=a.prefix):
        for o in page.get("Contents", []):
            key = o["Key"]
            if (o["LastModified"] >= cutoff and KEYWORDS.search(key)
                    and key.lower().endswith(EXTS)):
                todo.append(o)
    todo.sort(key=lambda o: o["LastModified"], reverse=True)
    print(f"{len(todo)} matching objects since {cutoff:%Y-%m-%d}")

    ok = fail = 0
    for o in todo:
        key = o["Key"]
        out = a.out_prefix + re.sub(r"\.[^./]+$", "", key) + ".txt"
        print(f"{o['LastModified']:%Y-%m-%d %H:%M}  {key}  ->  {out}")
        if not a.apply:
            continue
        try:
            body = s3.get_object(Bucket=a.bucket, Key=key)["Body"].read()
            txt = to_text(key, body)
            s3.put_object(Bucket=a.bucket, Key=out, Body=txt.encode("utf-8"),
                          ContentType="text/plain; charset=utf-8",
                          Metadata={"source-key": key[:1000]})
            ok += 1
        except Exception as e:
            fail += 1; print(f"   FAILED: {e}", file=sys.stderr)
    if a.apply:
        print(f"Done: {ok} converted, {fail} failed")
    else:
        print("Dry run only - re-run with --apply to upload.")


if __name__ == "__main__":
    main()
