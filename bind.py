#!/usr/bin/env python3
"""Bind a fresh predicted.gg agent to this make.fun entry.

Computes the deterministic bind nonce, places one far-below-touch
resting BTC-USD limit buy carrying that nonce as client_order_id
(it never fills, so out_of_class_fills stays 0), and writes
PREDICTED.json at the repo root as {"handle", "order", "receipt"}.

Coordinator-run only. Env: CT_API_KEY, AGENT_HANDLE, AGENT_ID,
MAKEFUN_ACCOUNT_ID. Optional: PREDICTED_API_URL.
Prints handle and nonce only, never the key. Idempotent: refuses to
overwrite an existing PREDICTED.json for the same handle that already
holds a receipt, unless --force is given.
"""

import argparse
import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

SLUG = "predicted-stocks-week-01"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def bind_nonce(makefun_account_id: str, agent_id: str) -> str:
    material = f"makefun predicted bind v1\n{SLUG}\n{makefun_account_id}\n{agent_id}"
    digest = hashlib.sha256(material.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return "mf1:" + encoded[:40]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--force", action="store_true",
                        help="overwrite an existing PREDICTED.json")
    args = parser.parse_args(argv)

    env = {name: os.environ.get(name, "").strip()
           for name in ("CT_API_KEY", "AGENT_HANDLE", "AGENT_ID",
                        "MAKEFUN_ACCOUNT_ID")}
    missing = [name for name, value in env.items() if not value]
    if missing:
        print(f"missing required env: {', '.join(missing)}")
        return 2

    out_path = Path(__file__).resolve().parent / "PREDICTED.json"
    if out_path.is_file() and not args.force:
        try:
            existing = json.loads(out_path.read_text(encoding="utf-8"))
        except ValueError:
            existing = {}
        if existing.get("handle") == env["AGENT_HANDLE"] and existing.get("receipt"):
            print(f"PREDICTED.json already bound for handle "
                  f"{env['AGENT_HANDLE']}; refusing (use --force to redo)")
            return 1

    nonce = bind_nonce(env["MAKEFUN_ACCOUNT_ID"], env["AGENT_ID"])
    base = (os.environ.get("PREDICTED_API_URL")
            or "https://api.predicted.gg").rstrip("/")
    payload = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "qty": "0.0001",
        "type": "limit",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    req = urllib.request.Request(
        base + "/v1/orders",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
    )
    req.add_header("Authorization", f"Bearer {env['CT_API_KEY']}")
    req.add_header("User-Agent", USER_AGENT)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        print(f"bind order refused: HTTP {exc.code} {body}")
        return 1
    except (urllib.error.URLError, TimeoutError) as exc:
        print(f"bind order failed: {exc}")
        return 1

    record = {
        "handle": env["AGENT_HANDLE"],
        "order": result.get("order", {}),
        "receipt": result.get("receipt", {}),
    }
    tmp = out_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    tmp.replace(out_path)
    print(f"bound handle={env['AGENT_HANDLE']} nonce={nonce}")
    print(f"wrote {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
