#!/usr/bin/env python3
"""Transfer a small, verified public Planalto delta from the Mac to GitHub Actions.

No Cloudflare credentials are needed on the sending Mac. Only the receiving
workflow invokes D1, using its existing secret. No source scrape is performed
here, and no full-table lookup or mass upsert is allowed.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlparse

MAX_ROWS = 20
MAX_PAYLOAD = 55000
MAX_DECOMPRESSED = 400_000
WORKFLOW = "lulometro-planalto-delta.yml"
REPO = "luizftoledo/datafixers-dashboards"
FIELDS = (
    "id", "url", "source", "type", "president_slug", "president", "mandate",
    "date", "title", "location", "description", "text", "word_count", "updated_at",
)


def validate(rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_ROWS:
        raise ValueError(f"Expected 1–{MAX_ROWS} records")
    ids = set()
    today = dt.date.today()
    for row in rows:
        if not isinstance(row, dict) or set(row) != set(FIELDS):
            raise ValueError("Unexpected fields")
        if any(not isinstance(row[k], str) for k in FIELDS if k != "word_count"):
            raise ValueError("Unexpected field type")
        if not re.fullmatch(r"[0-9a-f]{20}", row["id"]) or row["id"] in ids:
            raise ValueError("Invalid or duplicate ID")
        ids.add(row["id"])
        u = urlparse(row["url"])
        if (u.scheme != "https" or u.netloc != "www.gov.br" or u.query or u.fragment
                or not u.path.startswith("/planalto/pt-br/acompanhe-o-planalto/")
                or not any(c in u.path for c in ("/discursos-e-pronunciamentos/", "/entrevistas/"))):
            raise ValueError("Not an official Planalto speech or interview URL")
        if row["id"] != hashlib.sha1(row["url"].encode("utf-8")).hexdigest()[:20]:
            raise ValueError("Record ID does not match official URL")
        if row["source"] != "planalto" or row["type"] not in ("discurso", "entrevista"):
            raise ValueError("Unexpected source or type")
        if (row["president_slug"] != "luiz-inacio-lula-da-silva"
                or row["president"] != "Luiz Inacio Lula da Silva"
                or row["mandate"] != "Lula 3 (2023-)"):
            raise ValueError("Unexpected president")
        day = dt.date.fromisoformat(row["date"])
        if not dt.date(2023, 1, 1) <= day <= today:
            raise ValueError("Unexpected publication date")
        title = row["title"].strip()
        text = row["text"].strip()
        if not title or len(text) < 200 or len(text.encode()) > 120_000:
            raise ValueError("Invalid title or speech length")
        if any(m in (title + " " + text[:500]).lower() for m in (
            "request rejected", "enable javascript to view the page", "your support id is",
        )):
            raise ValueError("Blocked source, not a speech")
        if type(row["word_count"]) is not int or not 1 <= row["word_count"] <= 30000:
            raise ValueError("Invalid word count")
        if not row["updated_at"]:
            raise ValueError("Missing record signature")
    return rows


def pack(rows):
    payload = base64.b64encode(gzip.compress(
        json.dumps(validate(rows), ensure_ascii=False, separators=(",", ":")).encode(),
        mtime=0,
    )).decode("ascii")
    if len(payload) > MAX_PAYLOAD:
        raise ValueError("Payload exceeds safe dispatch limit")
    return payload


def unpack(payload):
    if not payload or len(payload) > MAX_PAYLOAD:
        raise ValueError("Invalid payload length")
    raw = base64.b64decode(payload, validate=True)
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
        decoded = gz.read(MAX_DECOMPRESSED + 1)
    if len(decoded) > MAX_DECOMPRESSED:
        raise ValueError("Payload expands beyond safe limit")
    return validate(json.loads(decoded))


def read_recent(path, after):
    rows = []
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            if row.get("source") != "planalto" or (row.get("date") or "") <= after:
                continue
            rows.append({k: row.get(k, "") for k in FIELDS})
    return sorted(rows, key=lambda r: (r["date"], r["id"]))


def dispatch(payload):
    # Pass public data on stdin, never a shell interpolation.
    subprocess.run(
        ["gh", "workflow", "run", WORKFLOW, "--repo", REPO, "--ref", "main", "--json"],
        input=json.dumps({"payload": payload}), text=True, check=True,
    )


def delta_sql(changed, existing, columns):
    """Update only these rows and their FTS entries in the same D1 import."""
    from upsert_lulometro_to_d1 import esc, build_upsert_sql
    fields = ",".join(columns)
    lines = []
    for row in changed:
        rid = esc(row["id"])
        if row["id"] in existing:
            lines.append(
                f"INSERT INTO lulometro_fts(lulometro_fts,rowid,{fields}) "
                f"SELECT 'delete',rowid,{fields} FROM lulometro_records "
                f"WHERE id={rid};"
            )
        lines.append(build_upsert_sql([row]))
        lines.append(
            f"INSERT INTO lulometro_fts(rowid,{fields}) "
            f"SELECT rowid,{fields} FROM lulometro_records "
            f"WHERE id={rid};"
        )
    return "\n".join(lines)


def receive(payload):
    from upsert_lulometro_to_d1 import esc, wrangler_exec
    rows = unpack(payload)
    ids = ",".join(esc(row["id"]) for row in rows)
    # id is the primary key; this reads at most MAX_ROWS matching records.
    raw = wrangler_exec("SELECT id, updated_at FROM lulometro_records WHERE id IN (" + ids + ")")
    if not raw:
        raise RuntimeError("D1 signature lookup failed; no changes made")
    existing = {
        row["id"]: row.get("updated_at", "")
        for part in raw for row in part.get("results", [])
    }
    changed = [r for r in rows if existing.get(r["id"]) != r["updated_at"]]
    if not changed:
        print(f"All {len(rows)} public speeches already synchronized.")
        return
    # Refuse to guess about FTS schema or double-update an index managed by triggers.
    schema = wrangler_exec(
        "SELECT type,name,sql FROM sqlite_master WHERE name='lulometro_fts' "
        "OR (type='trigger' AND tbl_name='lulometro_records')"
    )
    entries = [row for part in schema for row in part.get("results", [])]
    fts = [str(r.get("sql") or "") for r in entries if r.get("name") == "lulometro_fts"]
    if (len(fts) != 1 or not re.search(r"content\s*=\s*['\"]?lulometro_records", fts[0], re.I)
            or any(r.get("type") == "trigger" and "lulometro_fts" in str(r.get("sql", "")).lower()
                   for r in entries)):
        raise RuntimeError("Unexpected FTS schema; no changes made.")
    raw_columns = wrangler_exec("PRAGMA table_info(lulometro_fts)")
    columns = [row.get("name") for part in raw_columns for row in part.get("results", [])]
    if (not {"title", "text"}.issubset(columns)
            or not all(c in FIELDS for c in columns)
            or len(columns) != len(set(columns))):
        raise RuntimeError("Unexpected FTS columns; no changes made.")
    print("Verified production FTS columns:", ", ".join(columns))
    sql = delta_sql(changed, existing, columns)
    with tempfile.NamedTemporaryFile("w", suffix=".sql", encoding="utf-8") as tmp:
        tmp.write(sql)
        tmp.flush()
        if not wrangler_exec(tmp.name, is_file=True):
            raise RuntimeError("D1 rejected bounded delta")
    print(f"Synced {len(changed)} of {len(rows)} Planalto records and their search entries.")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="mode", required=True)
    send = sub.add_parser("send")
    send.add_argument("--records", type=Path, required=True)
    send.add_argument("--after", default=(dt.date.today()-dt.timedelta(days=45)).isoformat())
    send.add_argument("--payload-file", type=Path)
    send.add_argument("--dispatch", action="store_true")
    sub.add_parser("receive")
    args = ap.parse_args()
    if args.mode == "receive":
        receive(os.environ.get("PLANALTO_PAYLOAD", ""))
        return
    dt.date.fromisoformat(args.after)
    rows = read_recent(args.records, args.after)
    if not rows:
        print("No recent official records in local cache.")
        return
    payload = pack(rows)
    assert unpack(payload) == rows
    print(f"{len(rows)} official records ({len(payload)} encoded bytes):")
    for row in rows:
        print(f"{row['date']} | {row['title']}")
    if args.payload_file:
        args.payload_file.write_text(json.dumps({"payload": payload}), encoding="utf-8")
    if args.dispatch:
        dispatch(payload)
    else:
        print("Preview only; no dispatch and no D1 calls.")


if __name__ == "__main__":
    main()
