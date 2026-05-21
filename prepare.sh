#!/usr/bin/env bash
# Generate EL genesis + JWT for the Besu+mock-CL+replayer stack.
# Output lands under ./generated/ and is consumed by docker-compose.yml.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
OUT="$HERE/generated"
WORK="$OUT/_work"
GEN_IMAGE="ethpandaops/ethereum-genesis-generator:master"

rm -rf "$OUT"
mkdir -p "$WORK/config" "$OUT"

echo "==> Extracting senders + CREATE2 factory from anvil dump"
python3 "$HERE/scripts/extract-senders.py" \
    "$HERE/l1-state.json.gz" \
    > "$WORK/preload.json"

cat > "$WORK/config/values.env" <<EOF
PRESET_BASE=mainnet
CHAIN_ID=31337
NUMBER_OF_VALIDATORS=1
GENESIS_TIMESTAMP=$(date +%s)
GENESIS_DELAY=0
GENESIS_GASLIMIT=30000000
DENEB_FORK_EPOCH=0
ELECTRA_FORK_EPOCH=18446744073709551615
FULU_FORK_EPOCH=18446744073709551615
GLOAS_FORK_EPOCH=18446744073709551615
HEZE_FORK_EPOCH=18446744073709551615
ADDITIONAL_PRELOADED_CONTRACTS=/data/preload.json
EOF

echo "==> Generating EL genesis (image: $GEN_IMAGE)"
docker run --rm -u "$(id -u)" \
    -v "$WORK:/data" \
    -v "$WORK/config/values.env:/config/values.env" \
    "$GEN_IMAGE" el > "$WORK/gen.log" 2>&1 || { tail -50 "$WORK/gen.log"; exit 1; }

echo "==> Generating JWT secret"
openssl rand -hex 32 > "$OUT/jwt.hex"

echo "==> Staging artifacts"
cp "$WORK/metadata/besu.json" "$OUT/genesis.json"

rm -rf "$WORK"
echo "Done. Run: docker compose up"
