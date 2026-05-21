#!/usr/bin/env python3
"""Replay an anvil state dump's transactions against a target JSON-RPC endpoint.

Reads l1-state.json[.gz], walks blocks in order, reconstructs the signed raw
RLP payload for every legacy / EIP-1559 transaction (signatures are already in
the dump), and submits each via eth_sendRawTransaction. Waits for the receipt
before moving on so ordering is preserved.

Stdlib only - no web3 / eth_account / rlp dependencies.
"""

import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


# --------- RLP encoding -----------------------------------------------------


def _length_prefix(length: int, base: int) -> bytes:
    if length < 56:
        return bytes([base + length])
    enc = _int_to_be(length)
    return bytes([base + 55 + len(enc)]) + enc


def _int_to_be(n: int) -> bytes:
    if n < 0:
        raise ValueError("negative int")
    if n == 0:
        return b""
    return n.to_bytes((n.bit_length() + 7) // 8, "big")


def rlp_encode(item) -> bytes:
    if isinstance(item, bool):
        # avoid bool-as-int surprises
        raise TypeError("bool not supported")
    if isinstance(item, int):
        return rlp_encode(_int_to_be(item))
    if isinstance(item, bytes):
        if len(item) == 1 and item[0] < 0x80:
            return item
        return _length_prefix(len(item), 0x80) + item
    if isinstance(item, list):
        body = b"".join(rlp_encode(x) for x in item)
        return _length_prefix(len(body), 0xC0) + body
    raise TypeError(f"unsupported rlp type: {type(item).__name__}")


# --------- field decoding ---------------------------------------------------


def hb(v) -> bytes:
    if v is None or v == "0x":
        return b""
    if isinstance(v, str):
        v = v[2:] if v.startswith("0x") else v
        if len(v) % 2:
            v = "0" + v
        return bytes.fromhex(v)
    raise TypeError(v)


def hi(v) -> int:
    if v is None:
        return 0
    if isinstance(v, str):
        return int(v, 16)
    if isinstance(v, int):
        return v
    raise TypeError(v)


# --------- tx encoding ------------------------------------------------------


def encode_legacy(fields: dict) -> bytes:
    chain_id = hi(fields["chainId"])
    nonce = hi(fields["nonce"])
    gas_price = hi(fields["gasPrice"])
    gas = hi(fields["gas"])
    to = hb(fields["to"]) if fields.get("to") else b""
    value = hi(fields["value"])
    data = hb(fields.get("input") or "0x")
    r = hi(fields["r"])
    s = hi(fields["s"])
    y_parity = hi(fields["yParity"])
    # EIP-155 v
    v = chain_id * 2 + 35 + y_parity
    return rlp_encode([nonce, gas_price, gas, to, value, data, v, r, s])


def encode_eip1559(fields: dict) -> bytes:
    chain_id = hi(fields["chainId"])
    nonce = hi(fields["nonce"])
    max_prio = hi(fields["maxPriorityFeePerGas"])
    max_fee = hi(fields["maxFeePerGas"])
    gas = hi(fields["gas"])
    to = hb(fields["to"]) if fields.get("to") else b""
    value = hi(fields["value"])
    data = hb(fields.get("input") or "0x")
    access_list = fields.get("accessList") or []
    encoded_access = []
    for entry in access_list:
        encoded_access.append(
            [
                hb(entry["address"]),
                [hb(k) for k in entry.get("storageKeys", [])],
            ]
        )
    r = hi(fields["r"])
    s = hi(fields["s"])
    y_parity = hi(fields["yParity"])
    body = rlp_encode(
        [
            chain_id,
            nonce,
            max_prio,
            max_fee,
            gas,
            to,
            value,
            data,
            encoded_access,
            y_parity,
            r,
            s,
        ]
    )
    return b"\x02" + body


def encode_tx(envelope: dict) -> bytes:
    if "Legacy" in envelope:
        return encode_legacy(envelope["Legacy"])
    if "EIP1559" in envelope:
        return encode_eip1559(envelope["EIP1559"])
    if "EIP2930" in envelope:
        raise NotImplementedError("EIP2930 not used in this dump")
    raise ValueError(f"unsupported tx envelope: {list(envelope)}")


# --------- JSON-RPC ---------------------------------------------------------


def rpc(url: str, method: str, params: list):
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    ).encode()
    req = urllib.request.Request(
        url, body, {"content-type": "application/json"}
    )
    for attempt in range(5):
        try:
            resp = urllib.request.urlopen(req, timeout=30)
            payload = json.loads(resp.read())
            if "error" in payload:
                raise RuntimeError(f"{method} -> {payload['error']}")
            return payload["result"]
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt == 4:
                raise
            time.sleep(1 + attempt)


def wait_for_chain(url: str, timeout: int = 300):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            return rpc(url, "eth_blockNumber", [])
        except Exception:
            time.sleep(2)
    raise SystemExit(f"L1 RPC at {url} unreachable after {timeout}s")


def wait_for_receipt(url: str, tx_hash: str, timeout: int = 120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = rpc(url, "eth_getTransactionReceipt", [tx_hash])
        if r is not None:
            return r
        time.sleep(0.5)
    raise SystemExit(f"timeout waiting for receipt {tx_hash}")


# --------- main -------------------------------------------------------------


def load_dump(path: Path) -> dict:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt") as f:
        return json.load(f)


def main():
    if len(sys.argv) != 3:
        print(f"usage: {sys.argv[0]} <rpc-url> <l1-state.json[.gz]>", file=sys.stderr)
        sys.exit(2)
    url = sys.argv[1]
    dump_path = Path(sys.argv[2])

    print(f"[replay] waiting for L1 at {url}", flush=True)
    wait_for_chain(url)
    print(f"[replay] L1 reachable, loading dump {dump_path}", flush=True)

    dump = load_dump(dump_path)
    blocks = dump.get("blocks", [])
    # Anvil dumps blocks in arbitrary order; sort by header.number so per-sender
    # nonces stay monotonically increasing as we walk transactions.
    blocks = sorted(blocks, key=lambda b: int(b["header"]["number"], 16))

    # Idempotency: if the dump's first tx is already mined on L1, we already
    # replayed in a previous boot. Compose recreates this container on every
    # `up`, so detect and exit cleanly.
    first_tx = None
    for b in blocks:
        if b.get("transactions"):
            first_tx = b["transactions"][0]["transaction"]
            break
    if first_tx is not None:
        first_hash = first_tx[list(first_tx.keys())[0]]["hash"]
        existing = rpc(url, "eth_getTransactionReceipt", [first_hash])
        if existing is not None:
            print(f"[replay] first tx {first_hash[:14]} already mined, skipping", flush=True)
            return

    # Submit each anvil block as one Besu batch and wait for ALL txs in that
    # batch to be mined before moving on. This preserves cross-sender
    # ordering: anvil had at most one tx per block, so any later anvil block
    # cannot observe state that depends on a not-yet-mined tx from this one.
    submitted_total = 0
    for block in blocks:
        batch = []
        for tx_wrapper in block.get("transactions", []):
            if tx_wrapper.get("impersonated_sender"):
                print(
                    f"[replay] WARN skipping impersonated tx in block "
                    f"{block['header']['number']}",
                    flush=True,
                )
                continue
            raw = encode_tx(tx_wrapper["transaction"])
            tx_hash = rpc(url, "eth_sendRawTransaction", ["0x" + raw.hex()])
            batch.append(tx_hash)
        for h in batch:
            receipt = wait_for_receipt(url, h)
            if receipt.get("status", "0x0") != "0x1":
                raise SystemExit(
                    f"tx {h} reverted on Besu (anvil block "
                    f"{int(block['header']['number'], 16)}); aborting replay"
                )
        submitted_total += len(batch)
        if submitted_total and submitted_total % 25 == 0:
            print(f"[replay] {submitted_total} txs mined", flush=True)
    print(f"[replay] done: {submitted_total} txs", flush=True)


if __name__ == "__main__":
    main()
