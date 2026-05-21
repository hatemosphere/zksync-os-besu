# zksync-os-besu

Minimal docker-compose stack running [zksync-os-server](https://github.com/matter-labs/zksync-os-server)
on a Hyperledger Besu L1, with no manual zkstack deployment and no real
consensus client.

Uses the prebuilt `ghcr.io/matter-labs/zksync-os-server:f3f0108-1779388405736` image - no
local Rust build required.

## Architecture

```
+--------+     Engine API (JWT)       +-----------+
|  besu  | <------------------------- |  mock-cl  |
+--------+                            +-----------+
    ^
    | eth_sendRawTransaction
    |
+-----------------+
| anvil-replayer  |   (one-shot, idempotent)
+-----------------+
    |
    v
+-------------+
| zksync-os   |  ghcr.io/matter-labs/zksync-os-server:f3f0108-1779388405736
+-------------+
```

- **besu (`hyperledger/besu:26.5.0`)** - execution layer, post-merge, custom
  genesis with chainId 31337, cancun active from genesis.
- **mock-cl** - tiny Python daemon (stdlib only) that talks Engine API V3 to
  Besu: signs JWT, calls `engine_forkchoiceUpdatedV3` + `engine_getPayloadV3`
  + `engine_newPayloadV3` in a tight loop. No slot timing. Sets
  `finalizedBlockHash = head` every block so the `finalized` block tag works.
- **anvil-replayer** - reads `l1-state.json.gz` (anvil state dump shipped
  alongside the matter-labs/zksync-os-server repo) and submits every
  historical transaction (119 of them) in block-by-block order via
  `eth_sendRawTransaction`. Reconstructs raw RLP from the dump's signature
  fields. Idempotent.
- **zksync-os** - prebuilt server image. Boots after the replayer completes,
  finds the `GenesisUpgrade` event on the populated L1 chain, runs.

## Why this shape

`zksync-os-server`'s L1 watcher requires the `GenesisUpgrade` event log on
L1 to discover protocol version, the L2 init transaction, and force-deploy
bytecode preimages. Loading anvil's state dump into Besu via `alloc` only
restores state - it does NOT restore historical event logs. To get the
event, we replay the original deployment transactions on a fresh Besu chain.

Naively replaying through Teku would take ~12 min (6s slot * 107 anvil
blocks). The mock CL is the workaround: no slot timing, blocks produced as
fast as Besu can execute, so the replay finishes in ~30-60s.

Cancun + EIP-4844 are active from genesis because the L1 sender posts batch
commits as blob transactions. The mock CL derives
`expectedBlobVersionedHashes` from the payload's KZG commitments before
calling `engine_newPayloadV3`.

## Layout

```
.
├── docker-compose.yml
├── prepare.sh                 # one-time genesis + JWT generation
├── l1-state.json.gz           # anvil dump from matter-labs/zksync-os-server
├── scripts/
│   ├── extract-senders.py     # anvil dump → genesis preload (senders + CREATE2 factory + operator EOAs)
│   ├── mock-cl.py             # Engine API V3 driver, replaces Teku
│   ├── replay-anvil.py        # RLP-encodes anvil dump txs, submits in order
│   └── smoke-test.sh          # post-boot smoke probe
└── server/
    ├── local_dev.yaml         # zksync-os local-dev config (from upstream repo)
    ├── chain.yaml             # chain-specific config (from upstream repo)
    ├── l2_genesis.json        # L2 genesis state (from upstream repo)
    └── docker_overrides.yaml  # L1 RPC URL + DB paths for the docker setup
```

## Usage

Pre-requisites: Docker, `openssl`, Python 3.

```bash
# One-time: generate Besu EL genesis + JWT.
./prepare.sh

# Bring up the stack.
docker compose up

# In another shell, smoke probe.
./scripts/smoke-test.sh
```

Boot sequence (first run, fresh volumes):

1. Besu starts; Engine API on 8551, JSON-RPC on 8545.
2. Mock CL produces blocks (every ~0.1s while mempool busy, ~1s idle).
3. Replayer waits for the first block, submits 119 anvil txs one anvil-block
   batch at a time, waits for each batch to mine.
4. Replayer exits with code 0 once all 119 txs are mined.
5. zksync-os-server starts; finds the genesis upgrade event; sequences,
   proves (fake provers), commits, executes.

Total wall-clock on a recent laptop: ~60-90 seconds.

On subsequent `up`s (with volumes intact) the replayer detects an already-
populated chain and exits in milliseconds; the server starts in a few
seconds.

## Ports

- 8545 - L1 (Besu) JSON-RPC
- 3050 - L2 JSON-RPC
- 3060 - L2 WS
- 3124 - prover API
- 3312 - Prometheus metrics

## Resetting

```bash
docker compose down -v
```

Drops volumes (besu chain data + server DB), forcing a fresh replay on next
`up`.

## Known caveats

- The mock CL is dev-only. No attestations, no sync committee, no beacon
  block API. Do not point real consensus tooling at it.
- The replayer requires anvil-block-batch ordering to be respected. Besu's
  mempool sorts by gas price, which would break the deployment script's
  inter-sender dependencies if we flooded the mempool without ordering.
- Pre-funded sender balances are inflated (10M ETH each) to never run out
  during replay. Operator wallets are funded with their original anvil dump
  balances so the server's L1 sender starts identically to the upstream
  `integration-tests/` harness.

## Upstream

This stack is a thin wrapper around
[matter-labs/zksync-os-server](https://github.com/matter-labs/zksync-os-server).
Server image is pinned to `ghcr.io/matter-labs/zksync-os-server:f3f0108-1779388405736`
(built by upstream CI from
[matter-labs/zksync-os-server@f3f0108](https://github.com/matter-labs/zksync-os-server/commit/f3f0108150ed846e8c2c588f3d501e1dcb6dce9b)).
Tag format: `<7-char-sha>-<unix-ms-of-build>`. Bump in `docker-compose.yml`
when chain configs in `server/` are refreshed from upstream.
