"""Sandbox entrypoint for predicted-perps-week-01 (stdlib only).

The grader runs this offline twice and expects byte-identical output:
validate the bind-by-receipt file at the repository root, then copy it
unchanged to /output/PREDICTED.json. The live perp bot itself runs
outside the sandbox (python/main.py) against predicted.gg.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

LIMIT = 16_384


def checked_bind_bytes(src: Path) -> bytes:
    raw = src.read_bytes()
    if not 0 < len(raw) <= LIMIT:
        raise ValueError(f"PREDICTED.json size {len(raw)} outside 1..{LIMIT}")
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("PREDICTED.json must be a JSON object")
    handle = doc.get("handle")
    if not isinstance(handle, str) or not handle.strip():
        raise ValueError("PREDICTED.json needs the agent handle")
    order, receipt = doc.get("order"), doc.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise ValueError("PREDICTED.json needs order and receipt objects")
    nonce = str(order.get("client_order_id") or "")
    if len(nonce) != 44 or not nonce.startswith("mf1:"):
        raise ValueError("bind nonce must be mf1:<40 chars>")
    if not receipt.get("signature"):
        raise ValueError("bind receipt needs a signature")
    return raw


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        raw = checked_bind_bytes(bot_dir / "PREDICTED.json")
    except (OSError, ValueError) as exc:
        print(f"cannot copy PREDICTED.json: {exc}", file=sys.stderr)
        return 1
    tmp = out_dir / "PREDICTED.json.tmp"
    tmp.write_bytes(raw)
    os.replace(tmp, out_dir / "PREDICTED.json")
    print(f"copied {len(raw)} bytes to {out_dir / 'PREDICTED.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
