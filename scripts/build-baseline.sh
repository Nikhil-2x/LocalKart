#!/usr/bin/env bash
# Rebuild the original faulty images from the starter commit into .baseline/.
set -euo pipefail
cd "$(dirname "$0")/.."
starter=b6b8fa9
services=(checkoutservice cartservice productcatalogservice paymentservice currencyservice)
mkdir -p .baseline
git archive "$starter" "${services[@]/#/src/}" | tar -x -C .baseline
# Build fix only (no behaviour change): use the Node headers already in the image.
for s in paymentservice currencyservice; do
  cp "src/$s/Dockerfile" ".baseline/src/$s/Dockerfile"
done
docker compose -f docker-compose.yml -f docker-compose.baseline.yml build "${services[@]}"
