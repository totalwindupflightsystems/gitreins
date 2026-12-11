#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT

cp -- "$repo_root/docker-compose.yml" "$scratch/docker-compose.yml"
cp -- "$repo_root/docker/.env.example" "$scratch/.env"
cd -- "$scratch"

if ! env -i PATH="$PATH" HOME="$HOME" docker compose -f docker-compose.yml config -q; then
  printf '%s\n' 'Compose configuration validation failed for the clean env template.' >&2
  exit 1
fi
printf '%s\n' 'Compose configuration validates with the clean env template.'
