#!/usr/bin/env bash
# Minimal end-to-end smoke probe against the docker-compose stack.
# Assumes `docker compose up -d` is already running.
#
# Validates the L1<->L2 plumbing without needing a funded L2 wallet:
#   1. L1 (Besu) responds to JSON-RPC.
#   2. L2 (zksync-os) responds and progresses blocks.
#   3. L1 sender posts BlockCommit events on the DiamondProxy.
#
# Requirements on host: curl, jq.
set -euo pipefail

L1_RPC="${L1_RPC:-http://127.0.0.1:8545}"
L2_RPC="${L2_RPC:-http://127.0.0.1:3050}"
DIAMOND_PROXY="${DIAMOND_PROXY:-0x18f438bc08d755e164a7ae7c077e2ea93b0179ef}"
# keccak256("BlockCommit(uint256,bytes32,bytes32)")
BLOCK_COMMIT_TOPIC="${BLOCK_COMMIT_TOPIC:-0x8f2916b2f2d78cc5890ead36c06c0f6d5d112c7e103589947e8e2f0d6eddb763}"
TIMEOUT_SECS="${TIMEOUT_SECS:-180}"

log() { printf '[smoke] %s\n' "$*"; }

rpc() {
  local url=$1 method=$2 params=${3:-[]}
  curl -fsS -X POST -H 'content-type: application/json' \
    --data "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"$method\",\"params\":$params}" "$url"
}

block_number() {
  rpc "$1" eth_blockNumber | jq -r .result | python3 -c 'import sys; print(int(sys.stdin.read().strip(),16))'
}

wait_ready() {
  local name=$1 url=$2 deadline=$((SECONDS + TIMEOUT_SECS))
  while (( SECONDS < deadline )); do
    if rpc "$url" eth_blockNumber >/dev/null 2>&1; then
      log "$name ready"
      return 0
    fi
    sleep 2
  done
  log "$name not ready within ${TIMEOUT_SECS}s"
  return 1
}

commit_count() {
  local resp
  resp=$(rpc "$L1_RPC" eth_getLogs "[{\"fromBlock\":\"0x0\",\"toBlock\":\"latest\",\"address\":\"$DIAMOND_PROXY\",\"topics\":[\"$BLOCK_COMMIT_TOPIC\"]}]")
  echo "$resp" | jq -r '.result | length // 0'
}

wait_ready L1 "$L1_RPC"
wait_ready L2 "$L2_RPC"

l2_before=$(block_number "$L2_RPC")
log "L2 block at start: $l2_before"

deadline=$((SECONDS + TIMEOUT_SECS))
saw_l2_progress=0
saw_commit=0
while (( SECONDS < deadline )); do
  if (( ! saw_l2_progress )); then
    l2_now=$(block_number "$L2_RPC")
    if (( l2_now > l2_before )); then
      log "L2 progressed ($l2_before -> $l2_now)"
      saw_l2_progress=1
    fi
  fi
  if (( ! saw_commit )); then
    n=$(commit_count)
    if (( n > 0 )); then
      log "BlockCommit observed on L1 (count=$n)"
      saw_commit=1
    fi
  fi
  if (( saw_l2_progress && saw_commit )); then
    log "PASS"
    exit 0
  fi
  sleep 3
done

log "FAIL: l2_progress=$saw_l2_progress commit=$saw_commit"
exit 1
