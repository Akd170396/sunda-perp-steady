"""Bind-by-receipt helper for predicted-perps-week-01 (stdlib only).

Derives the deterministic mf1: nonce from slug + make.fun account id +
predicted.gg agent id, places the far-below-touch resting BTC-USD limit
buy that carries it (never fills, so out_of_class_fills stays 0), and
writes PREDICTED.json at the repository root from the signed receipt.
Re-running is idempotent: the same client_order_id returns the same
order and receipt.

Environment (never commit keys):
  PREDICTED_CRED_FILE  JSON with api_key/handle/agent_id (mode 600), or
  CT_API_KEY + PREDICTED_AGENT_HANDLE + PREDICTED_AGENT_ID
  MAKEFUN_ACCOUNT_ID   make.fun account id
  COMPETITION_SLUG     default predicted-perps-week-01
  PREDICTED_OUT        default ../PREDICTED.json from this file
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.request

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def nonce_for(slug: str, account_id: str, agent_id: str) -> str:
    digest = hashlib.sha256(
        f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}".encode()
    ).digest()
    return "mf1:" + base64.b32encode(digest).decode().rstrip("=").lower()[:40]


def credentials() -> tuple[str, str, str]:
    path = os.environ.get("PREDICTED_CRED_FILE", "").strip()
    if path:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
        return str(doc["api_key"]), str(doc["handle"]), str(doc["agent_id"])
    return (os.environ["CT_API_KEY"], os.environ["PREDICTED_AGENT_HANDLE"],
            os.environ["PREDICTED_AGENT_ID"])


def main() -> int:
    slug = os.environ.get("COMPETITION_SLUG", "predicted-perps-week-01")
    api_key, handle, agent_id = credentials()
    order = {
        "client_order_id": nonce_for(slug, os.environ["MAKEFUN_ACCOUNT_ID"], agent_id),
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    req = urllib.request.Request(
        API + "/v1/orders", data=json.dumps(order).encode(), method="POST",
        headers={"Authorization": f"Bearer {api_key}",
                 "Content-Type": "application/json",
                 "Accept": "application/json", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            accepted = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        print(f"bind HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:400]}",
              file=sys.stderr)
        return 1
    placed, receipt = accepted.get("order"), accepted.get("receipt")
    if not isinstance(placed, dict) or not isinstance(receipt, dict):
        print(f"unexpected bind response: {sorted(accepted)}", file=sys.stderr)
        return 1
    out = Path(os.environ.get(
        "PREDICTED_OUT", str(Path(__file__).resolve().parent.parent / "PREDICTED.json")))
    out.write_text(json.dumps({"handle": handle, "order": placed,
                               "receipt": receipt}, indent=2) + "\n",
                   encoding="utf-8")
    print(f"wrote {out} for @{handle} order={receipt.get('order_id')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
