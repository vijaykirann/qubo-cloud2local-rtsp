#!/usr/bin/env bash
set -euo pipefail

IMAGE="${DOCKERHUB_IMAGE:-vijaykirann/qubo-cloud2local-rtsp}"
TAG="${1:-latest}"
PLATFORMS="${PLATFORMS:-linux/amd64,linux/arm64}"
BUILDER="${BUILDX_BUILDER:-qubo-multiarch}"

if ! docker buildx inspect "$BUILDER" >/dev/null 2>&1; then
  docker buildx create --name "$BUILDER" --use
else
  docker buildx use "$BUILDER"
fi

TAGS=(-t "${IMAGE}:${TAG}")
if [[ "$TAG" != "latest" ]]; then
  TAGS+=(-t "${IMAGE}:latest")
fi

echo "Building & pushing ${IMAGE}:${TAG} for ${PLATFORMS}..."
docker buildx build \
  --platform "$PLATFORMS" \
  "${TAGS[@]}" \
  --push \
  .
