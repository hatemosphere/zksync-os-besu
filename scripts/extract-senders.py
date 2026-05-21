#!/usr/bin/env python3
"""Pull the list of unique transaction senders from an anvil state dump and
emit a minimal ADDITIONAL_PRELOADED_CONTRACTS JSON: pre-funded EOAs that pay
for replayed transactions plus the singleton CREATE2 factory at
0x4e59...4956c (Nick's-method deterministic deployment that anvil bundles
into its default genesis but Besu does not).
"""

import gzip
import json
import sys
from pathlib import Path

# 10M ETH each, plenty to cover gas across full replay
ALLOC_BALANCE = "0x84595161401484A000000"  # 10_000_000 ETH in wei

CREATE2_FACTORY_ADDR = "0x4e59b44847b379578588920ca78fbf26c0b4956c"
CREATE2_FACTORY_CODE = (
    "0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
    "e03601600081602082378035828234f58015156039578182fd5b8082525050506014600cf3"
)


def load(path: Path) -> dict:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt") as f:
        return json.load(f)


def main():
    if len(sys.argv) != 2:
        print(f"usage: {sys.argv[0]} <l1-state.json[.gz]>", file=sys.stderr)
        sys.exit(1)
    dump = load(Path(sys.argv[1]))
    senders = {t["info"]["from"].lower() for t in dump.get("transactions", [])}
    out: dict = {}

    # Tx senders need plenty of ETH to pay for the replayed deployment txs.
    for addr in sorted(senders):
        out[addr] = {"balance": ALLOC_BALANCE}

    # Anvil pre-funded operator wallets (chain admin, blob/prove/execute
    # operators, governor, etc.) before block 0 via its own genesis. None of
    # the 119 replayed txs in the dump transfer to them, so we have to copy
    # those balances over here. We copy every EOA-shaped account (no code) so
    # the dump's exact funding setup is reproduced.
    for addr, acc in dump.get("accounts", {}).items():
        addr_lc = addr.lower()
        code = acc.get("code", "0x")
        is_eoa = not code or code in ("0x", "0x0")
        if not is_eoa:
            continue
        if addr_lc in out:
            continue
        balance = acc.get("balance", "0x0")
        if balance in ("0x0", "0x00", 0, "0"):
            continue
        out[addr_lc] = {"balance": balance}

    out[CREATE2_FACTORY_ADDR] = {"balance": "0x0", "code": CREATE2_FACTORY_CODE}
    json.dump(out, sys.stdout)


if __name__ == "__main__":
    main()
