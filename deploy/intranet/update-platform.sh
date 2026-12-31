#!/usr/bin/env bash
# Linux / Bash, Docker Compose v2. See docs/operations/platform-update.md.
set -Eeuo pipefail
umask 077
rev=${REV:?full source commit required for build, check and apply}
die() { echo "$*" >&2; exit 1; }
: "${REL:?absolute platform release directory required}"
[[ $REL = /* && $rev =~ ^[0-9a-f]{40}$ ]] || die "Use an absolute REL and full REV"
case ${1:-} in
build)
  repo=$(git rev-parse --show-toplevel)
  mkdir -m 700 "$REL"
  src=$(mktemp -d)
  git -C "$repo" archive "$rev" | tar -x -C "$src"
  cd "$src/frontend"
  npm ci
  npm run build
  tar czf "$REL/frontend-dist.tar.gz" dist
  cd "$src/backend"
  uv lock --check
  mkdir wheels
  uv export --frozen --no-dev --no-emit-project --no-hashes -o "$src/runtime.txt" --format requirements-txt
  python3.12 -m pip wheel --no-deps -r "$src/runtime.txt" -w wheels
  uv build --wheel --out-dir wheels .
  (cd wheels && sha256sum *.whl > SHA256SUMS)
  cd "$src"
  tag="autoeval/platform-backend:${rev:0:12}-$(uname -m)"
  docker build --label "org.opencontainers.image.revision=$rev" -t "$tag" -f deploy/intranet/backend.offline.Dockerfile .
  head=$(docker run --rm --network none "$tag" alembic heads)
  [[ $head =~ ^[[:alnum:]_]+' (head)'$ ]] || die "Expected one readable migration head: $head"
  echo "$head"
  docker image inspect -f '{{.Id}}' "$tag" > "$REL/image-id"
  docker save "$tag" | gzip -1 > "$REL/platform.tar.gz"
  echo "$rev" > "$REL/source-revision"
  (cd "$REL" && sha256sum image-id source-revision platform.tar.gz frontend-dist.tar.gz > SHA256SUMS && sha256sum SHA256SUMS)
  ;;
check|apply)
  cd "$REL"
  : "${SUMS_SHA256:?trusted digest of SHA256SUMS required}" "${API_CONTAINER:?existing API container required}"
  echo "$SUMS_SHA256  SHA256SUMS" | sha256sum -c -
  sha256sum -c SHA256SUMS
  test "$(cat source-revision)" = "$rev" || die "Release revision mismatch"
  image=$(cat image-id)
  docker load -i platform.tar.gz
  test "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")" = "$rev"
  case "$(uname -m)" in x86_64) arch=amd64;; aarch64|arm64) arch=arm64;; *) die "Unsupported architecture";; esac
  test "$(docker image inspect -f '{{.Os}}/{{.Architecture}}' "$image")" = "linux/$arch"
  label() { docker inspect -f "{{index .Config.Labels \"com.docker.compose.$1\"}}" "$API_CONTAINER"; }
  project=$(label project); wd=$(label project.working_dir); files=$(label project.config_files)
  test "$(label service)" = api && test -n "$project" && test -d "$wd" || die "Verify API Compose labels"
  exec 9>"$wd/.platform-update.lock"
  flock -n 9 || die "Another platform update is active"
  old=(docker compose --project-directory "$wd" -p "$project")
  envfiles=$(label project.environment_file)
  if [[ -n $envfiles && $envfiles != "<no value>" ]]; then
    IFS=, read -ra envpaths <<< "$envfiles"
    for f in "${envpaths[@]}"; do
      [[ $f = /* ]] || f="$wd/$f"
      test -r "$f" || die "Compose environment file unavailable: $f"
      old+=(--env-file "$f")
    done
  fi
  IFS=, read -ra paths <<< "$files"
  stable="$REL/platform.override.json"
  for f in "${paths[@]}"; do test -r "$f"; old+=(-f "$f"); done
  oldimage=$(docker inspect -f '{{.Image}}' "$API_CONTAINER")
  apps=(api dispatcher workflow planning planning-execution monitored result reconciler)
  # Include active optional roles that run the same backend image.
  for id in $(docker ps -q --filter "label=com.docker.compose.project=$project"); do
    s=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}}' "$id")
    if [[ $(docker inspect -f '{{.Image}}' "$id") = "$oldimage" && " ${apps[*]} " != *" $s "* ]]; then apps+=("$s"); fi
  done
  for s in ${EXTRA_SERVICES:-}; do apps+=("$s"); done
  services=$("${old[@]}" config --services)
  for s in "${apps[@]}" gateway postgres; do grep -Fxq "$s" <<< "$services" || die "Missing service $s"; done
  assets=$(mktemp -d "$REL/web.XXXXXXXX")
  # Preserve the active override through check, migration and service verification.
  override="$assets/platform.override.json"
  tar xzf frontend-dist.tar.gz -C "$assets"
  test -s "$assets/dist/index.html"
  chmod -R a+rX "$assets/dist"
  gateway_id=$("${old[@]}" ps -q gateway)
  test -n "$gateway_id" || die "Running gateway required to preserve its TLS and routing"
  docker cp -L "$gateway_id:/etc/nginx/conf.d/default.conf" "$assets/nginx.conf"
  python3 - "$override.next" "$image" "$assets/dist" "${apps[@]}" <<'PY'
import json, os, re, sys
from pathlib import Path
out, image, dist, *apps = sys.argv[1:]
services = {s: {"image": image} for s in apps}
wheel = os.environ.get("AE_EXECUTOR_TOKENIZERS_WHEEL")
if wheel:
    if not Path(wheel).is_absolute() or not Path(wheel).is_file():
        raise SystemExit("AE_EXECUTOR_TOKENIZERS_WHEEL must point to an absolute host file")
    target = "/app/tokenizers-offline.whl"
    for role in ("api", "planning", "planning-execution", "monitored", "probe", "result", "reconciler"):
        if role in services:
            services[role]["environment"] = {"AE_EXECUTOR_TOKENIZERS_WHEEL": target}
            services[role]["volumes"] = [{
                "type": "bind", "source": wheel, "target": target, "read_only": True,
                "bind": {"create_host_path": False},
            }]
# Copy the site's TLS and routing; migrate only the shipped trial Basic realm.
conf = Path(dist).parent / "nginx.conf"
source = conf.read_text()
updated = re.sub(r'(?m)^([ \t]*)auth_basic[ \t]+"AutoEval internal trial"[ \t]*;', r'\1auth_basic off;', source)
if updated != source:
    updated = re.sub(r'(?m)^[ \t]*auth_basic_user_file[ \t]+/etc/nginx/htpasswd;[ \t]*$', '', updated)
    conf.write_text(updated)
services["gateway"] = {"volumes": [
    f"{dist}:/usr/share/nginx/html:ro",
    f"{conf}:/etc/nginx/conf.d/default.conf:ro",
]}
Path(out).write_text(json.dumps({"services": services}))
PY
  new=("${old[@]}" -f "$override.next")
  "${new[@]}" config --quiet
  # Inspect included nginx files too. A custom realm needs site-specific review.
  "${new[@]}" run --rm -T --no-deps gateway nginx -T | awk '
    /^[[:space:]]*auth_basic[[:space:]]+/ && !/^[[:space:]]*auth_basic[[:space:]]+off[[:space:]]*;/ { basic = 1 }
    END { if (basic) { print "Review custom Basic authentication in gateway config" > "/dev/stderr"; exit 1 } }'
  run=("${new[@]}" run --rm -T --no-deps api)
  # Also validate a wheel inherited from an existing site override before stopping services.
  "${run[@]}" python - <<'PY'
import os
if os.environ.get("AE_EXECUTOR_TOKENIZERS_WHEEL"):
    from autoeval.planning.planning_transport import WHEEL, runtime_files
    if not runtime_files().get(WHEEL):
        raise SystemExit("Executor tokenizer wheel missing from runtime files")
PY
  mode=$("${run[@]}" python -c 'from autoeval.infrastructure.config import get_settings; print(get_settings().auth_mode)')
  case "$mode" in
    oauth|aiclusterhub|password) echo "Platform login: $mode" ;;
    *) die "Configure AE_AUTH_MODE=oauth, aiclusterhub or password before upgrading" ;;
  esac
  if [[ -n ${BOOTSTRAP_ADMIN:-} ]]; then
    [[ $BOOTSTRAP_ADMIN =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$ ]] || die "Invalid bootstrap username"
    [[ $1 == check || ( -t 0 && -t 1 ) ]] || die "Interactive terminal required for first admin"
  elif [[ $mode == password ]]; then
    "${run[@]}" python -m autoeval.identity.bootstrap --check || die "Verify a password superadmin or set BOOTSTRAP_ADMIN for first installation"
  fi
  head=$("${run[@]}" alembic heads)
  [[ $head =~ ^([[:alnum:]_]+)' (head)'$ ]] || die "Expected exactly one migration head: $head"
  target=${BASH_REMATCH[1]}
  "${run[@]}" alembic current
  printf 'Target %s, migration %s, services %s\n' "$rev" "$target" "${apps[*]}"
  [[ $1 = apply ]] || exit 0
  : "${BACKUP_DIR:?new absolute backup directory required}"
  [[ $BACKUP_DIR = /* ]] || die "Use an absolute backup directory"
  mkdir -m 700 "$BACKUP_DIR"
  if [[ -e $stable ]]; then cp "$stable" "$BACKUP_DIR/platform.override.json"; fi
  "${old[@]}" stop gateway "${apps[@]}"
  "${old[@]}" exec -T postgres pg_dump -U "${DB_USER:-autoeval}" -d "${DB_NAME:-autoeval}" -Fc > "$BACKUP_DIR/business.dump"
  "${old[@]}" exec -T postgres pg_restore -l < "$BACKUP_DIR/business.dump" > "$BACKUP_DIR/contents.txt"
  grep -q 'TABLE DATA' "$BACKUP_DIR/contents.txt"
  (cd "$BACKUP_DIR" && sha256sum business.dump > SHA256SUMS)
  "${run[@]}" alembic upgrade head
  current=$("${run[@]}" alembic current)
  grep -Fxq "$target (head)" <<< "$current"
  if [[ -n ${BOOTSTRAP_ADMIN:-} ]]; then
    "${new[@]}" run --rm --no-deps api python -m autoeval.identity.bootstrap "$BOOTSTRAP_ADMIN"
  fi
  mv "$override.next" "$override"
  new=("${old[@]}" -f "$override")
  "${new[@]}" up -d --wait --wait-timeout 180 --no-deps --pull never --force-recreate "${apps[@]}"
  for s in "${apps[@]}"; do
    ids=$("${new[@]}" ps -q "$s"); test -n "$ids"
    for id in $ids; do test "$(docker inspect -f '{{.Image}}' "$id")" = "$image"; done
  done
  "${new[@]}" exec -T api python - <<'PY'
import httpx
with httpx.Client(base_url="http://127.0.0.1:8000/api/autoeval/v1/", trust_env=False) as client:
    for route, expected in (("auth/providers", 200), ("auth/me", 401), ("admin/config", 401)):
        if client.get(route).status_code != expected:
            raise SystemExit(f"Unexpected anonymous access to {route}; gateway remains stopped")
PY
  "${new[@]}" up -d --wait --no-deps --pull never --force-recreate gateway
  cp "$override" "$stable.next"
  mv -f "$stable.next" "$stable"
  echo "Service management override: $stable"
  ;;
*) die "Usage: bash update-platform.sh build|check|apply";;
esac
