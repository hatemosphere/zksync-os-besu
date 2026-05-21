#!/usr/bin/env python3
"""Minimal Engine API driver - a mock Consensus Layer for a single-node Besu
dev chain.

Bypasses Teku entirely. Drives engine_forkchoiceUpdatedV3 / getPayloadV3 /
newPayloadV3 in a tight loop so blocks are produced as fast as Besu can pack
them, with no 12s/6s slot wait. Sets finalizedBlockHash = head every block so
the `finalized` block tag is always queryable.

Dev-only. No validator duties, no P2P, no real beacon. Stdlib only (uses hmac
for HS256 JWT - same crypto Teku/Lighthouse use to authenticate to the EL).
"""

import base64
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request


# Default block cadence: when the EL has work (pending txs), produce blocks as
# fast as we can. When idle, throttle so we are not hammering the loop.
BUSY_INTERVAL = float(os.environ.get("MOCK_CL_BUSY_INTERVAL", "0.1"))
IDLE_INTERVAL = float(os.environ.get("MOCK_CL_IDLE_INTERVAL", "1.0"))
# Engine API gives the EL a brief window to pack the next payload before we
# ask for it. Real CLs wait ~500ms; Besu pre-builds eagerly, so 50ms is fine.
PAYLOAD_BUILD_MS = int(os.environ.get("MOCK_CL_PAYLOAD_BUILD_MS", "50"))

ZERO_HASH = "0x" + "00" * 32
ZERO_ADDR = "0x" + "00" * 20


def b64url(raw: bytes) -> bytes:
    return base64.urlsafe_b64encode(raw).rstrip(b"=")


def make_jwt(secret: bytes) -> str:
    header = b64url(b'{"alg":"HS256","typ":"JWT"}')
    payload = b64url(
        json.dumps({"iat": int(time.time())}, separators=(",", ":")).encode()
    )
    signing_input = header + b"." + payload
    sig = hmac.new(secret, signing_input, hashlib.sha256).digest()
    return (signing_input + b"." + b64url(sig)).decode()


def rpc(url: str, method: str, params: list, secret: bytes | None = None):
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    ).encode()
    headers = {"content-type": "application/json"}
    if secret is not None:
        headers["authorization"] = f"Bearer {make_jwt(secret)}"
    req = urllib.request.Request(url, body, headers)
    resp = urllib.request.urlopen(req, timeout=30)
    payload = json.loads(resp.read())
    if "error" in payload:
        raise RuntimeError(f"{method} -> {payload['error']}")
    return payload["result"]


def wait_for_engine(url: str, secret: bytes, timeout: int = 120) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            rpc(url, "engine_exchangeCapabilities", [
                ["engine_forkchoiceUpdatedV3", "engine_getPayloadV3", "engine_newPayloadV3"]
            ], secret)
            return
        except Exception:
            time.sleep(1)
    raise SystemExit(f"engine API at {url} not ready after {timeout}s")


def has_pending_txs(eth_url: str) -> bool:
    try:
        status = rpc(eth_url, "txpool_status", [])
        pending = int(status.get("pending", "0x0"), 16)
        queued = int(status.get("queued", "0x0"), 16)
        return pending + queued > 0
    except Exception:
        return False


def main():
    if len(sys.argv) != 4:
        print(
            f"usage: {sys.argv[0]} <engine-url> <eth-rpc-url> <jwt-hex-path>",
            file=sys.stderr,
        )
        sys.exit(2)
    engine_url = sys.argv[1]
    eth_url = sys.argv[2]
    secret_path = sys.argv[3]

    secret_text = open(secret_path).read().strip()
    if secret_text.startswith("0x") or secret_text.startswith("0X"):
        secret_text = secret_text[2:]
    secret = bytes.fromhex(secret_text)

    print(f"[mock-cl] engine={engine_url} eth={eth_url}", flush=True)
    wait_for_engine(engine_url, secret)
    print("[mock-cl] engine ready", flush=True)

    # Bootstrap from current chain head (so restarting the daemon mid-chain
    # picks up where we left off instead of trying to reorg back to genesis).
    head = rpc(eth_url, "eth_getBlockByNumber", ["latest", False])
    head_hash = head["hash"]
    head_ts = int(head["timestamp"], 16)
    head_num = int(head["number"], 16)
    print(
        f"[mock-cl] resuming from block #{head_num} hash={head_hash[:18]} ts={head_ts}",
        flush=True,
    )

    block_idx = 0
    while True:
        # Use wall-clock time when ahead of head; otherwise bump by 1 so the
        # chain progresses at maximum speed during initial replay.
        now = int(time.time())
        new_ts = max(head_ts + 1, now)

        fc_state = {
            "headBlockHash": head_hash,
            "safeBlockHash": head_hash,
            "finalizedBlockHash": head_hash,
        }
        payload_attrs = {
            "timestamp": hex(new_ts),
            "prevRandao": ZERO_HASH,
            "suggestedFeeRecipient": ZERO_ADDR,
            "withdrawals": [],
            "parentBeaconBlockRoot": ZERO_HASH,
        }
        fcu = rpc(engine_url, "engine_forkchoiceUpdatedV3", [fc_state, payload_attrs], secret)
        payload_id = fcu.get("payloadId")
        if payload_id is None:
            time.sleep(0.2)
            continue

        time.sleep(PAYLOAD_BUILD_MS / 1000.0)
        envelope = rpc(engine_url, "engine_getPayloadV3", [payload_id], secret)
        payload = envelope["executionPayload"]
        # EIP-4844: derive versioned hashes from the KZG commitments the EL
        # included in this payload's blob bundle. newPayloadV3 fails the block
        # if these do not match the blob txs inside the payload.
        # versioned_hash = 0x01 || sha256(commitment)[1:]
        commitments = envelope.get("blobsBundle", {}).get("commitments", []) or []
        versioned_hashes = []
        for c in commitments:
            digest = hashlib.sha256(bytes.fromhex(c[2:] if c.startswith("0x") else c)).digest()
            versioned_hashes.append("0x01" + digest[1:].hex())
        rpc(
            engine_url,
            "engine_newPayloadV3",
            [payload, versioned_hashes, ZERO_HASH],
            secret,
        )

        new_hash = payload["blockHash"]
        # Advance forkchoice (no payload attrs - just commits the new head).
        rpc(
            engine_url,
            "engine_forkchoiceUpdatedV3",
            [
                {
                    "headBlockHash": new_hash,
                    "safeBlockHash": new_hash,
                    "finalizedBlockHash": new_hash,
                },
                None,
            ],
            secret,
        )

        head_hash = new_hash
        head_ts = int(payload["timestamp"], 16)
        block_idx += 1
        tx_count = len(payload.get("transactions", []))
        if tx_count > 0 or block_idx % 50 == 0:
            print(
                f"[mock-cl] block #{int(payload['blockNumber'], 16)} "
                f"hash={new_hash[:12]} txs={tx_count}",
                flush=True,
            )

        time.sleep(BUSY_INTERVAL if has_pending_txs(eth_url) else IDLE_INTERVAL)


if __name__ == "__main__":
    main()
