#!/usr/bin/env bash
# Build the amd64 app image from a release tag on the operator's Mac (Apple Silicon is arm64, the VMs are x86_64),
# save it as a gzip tarball with a sha256 file, and load it on vm-web01 / vm-web02-data.
#
#   scripts/deploy/ship_image.sh release-2026-12-rc4 [--dry-run] [--build-only]
#   scripts/deploy/ship_image.sh local-test --no-git-check --build-only     # local verification only
#
# Preconditions for a real run: `git describe --exact-match` == <git-tag> and a clean work tree (untracked files under
# evidence/ are ignored: the deploy logs of the earlier steps live there);  Docker is installed on
# the web VMs (bring_up.sh docker). The VMs cannot build (only tinyproxy-allowlisted egress), hence ship, not build.
# The remote .env is NOT touched: set WAR_ALARM_IMAGE there yourself (the script prints the value to use).
set -euo pipefail
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

BUILD_ONLY=0
NO_GIT_CHECK=0
wa_parse_flags "$@"
TAG=""
for a in ${WA_ARGS[@]+"${WA_ARGS[@]}"}; do
  case "$a" in
    --build-only) BUILD_ONLY=1 ;;
    --no-git-check) NO_GIT_CHECK=1 ;;
    -*) die "unknown flag: $a" ;;
    *) TAG="$a" ;;
  esac
done
[[ "$TAG" =~ ^[A-Za-z0-9._-]+$ ]] || die "usage: $0 <git-tag> [--dry-run] [--build-only] [--no-git-check]"
IMAGE="war-alarm"
TARBALL="$WA_REPO/dist/${IMAGE}_${TAG}_amd64.tar.gz"
SHAFILE="$TARBALL.sha256"
REMOTE_IMG_DIR="$WA_REMOTE_ROOT/images"

wa_init_log "ship_image_${TAG}"
cd "$WA_REPO"

if [[ "$NO_GIT_CHECK" == "1" ]]; then
  log "WARNING: --no-git-check (local test only; never use it for the real deployment image)"
elif [[ "$WA_DRY_RUN" == "1" ]]; then
  log "[dry-run] would require: git describe --exact-match --tags == $TAG and a clean work tree"
else
  [[ "$(git describe --exact-match --tags HEAD 2>/dev/null || true)" == "$TAG" ]] || die "HEAD is not tag '$TAG' (git checkout $TAG first)"
  dirty="$(wa_dirty_paths)"
  [[ -z "$dirty" ]] || die "work tree is not clean (untracked files under evidence/ are allowed): $(printf '%s' "$dirty" | head -5 | tr '\n' ' ')"
fi

wa_run mkdir -p "$WA_REPO/dist"
wa_run docker buildx build --platform linux/amd64 -t "$IMAGE:$TAG" -t "$IMAGE:latest" --load .
if [[ "$WA_DRY_RUN" == "1" ]]; then
  log "[dry-run] docker save $IMAGE:$TAG | gzip > ${TARBALL#"$WA_REPO"/}"
  log "[dry-run] shasum -a 256 -> ${SHAFILE#"$WA_REPO"/}"
else
  arch="$(docker image inspect "$IMAGE:$TAG" --format '{{.Os}}/{{.Architecture}}')"
  [[ "$arch" == "linux/amd64" ]] || die "built image is $arch, expected linux/amd64"
  log "local image platform: $arch"
  docker save "$IMAGE:$TAG" | gzip > "$TARBALL"
  (cd "$WA_REPO/dist" && shasum -a 256 "$(basename "$TARBALL")" > "$(basename "$SHAFILE")")
  log "saved ${TARBALL#"$WA_REPO"/} ($(du -h "$TARBALL" | cut -f1)), sha256 $(cut -d' ' -f1 "$SHAFILE")"
fi

if [[ "$BUILD_ONLY" == "1" ]]; then
  log "--build-only: not shipping"
  exit 0
fi

for host in web01 web02; do
  alias_name="$(wa_host_alias "$host")"
  log "== $host"
  wa_ssh "$host" "sudo mkdir -p $REMOTE_IMG_DIR && sudo chown $WA_SSH_USER:$WA_SSH_USER $REMOTE_IMG_DIR"
  wa_run scp -q "$TARBALL" "$SHAFILE" "$alias_name:$REMOTE_IMG_DIR/"
  wa_ssh "$host" "cd $REMOTE_IMG_DIR && sha256sum -c $(basename "$SHAFILE")"
  wa_ssh "$host" "gunzip -c $REMOTE_IMG_DIR/$(basename "$TARBALL") | sudo docker load"
  if [[ "$WA_DRY_RUN" == "1" ]]; then
    log "[dry-run] ssh $alias_name sudo docker image inspect $IMAGE:$TAG --format '{{.Architecture}}'   (must print amd64)"
  else
    # shellcheck disable=SC2086
    remote_arch="$(ssh $WA_SSH_OPTS "$alias_name" "sudo docker image inspect $IMAGE:$TAG --format '{{.Architecture}}'")"
    [[ "$remote_arch" == "amd64" ]] || die "$host: image architecture is '$remote_arch', expected amd64"
    log "$host: image $IMAGE:$TAG loaded, architecture amd64"
  fi
done

log "Set in ~/.waralarm/env/web01.env and web02.env (then push_env.sh): WAR_ALARM_IMAGE=$IMAGE:$TAG"
log "(the image is also tagged $IMAGE:latest, which is the .env.example default)"
