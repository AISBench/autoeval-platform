#!/bin/sh
set -eu

helper="$(dirname "$0")/autoeval-rootless-docker"
probe=autoeval/harbor-kernel-probe:alpine-3.23.4
sidecar=autoeval/harbor-egress:timeouts-v1-amd64

if [ "$#" -ne 2 ]; then
    exit 2
fi
if [ "$1" != ensure ]; then
    exec "$helper" "$@"
fi

socket=$("$helper" "$@")
seed_image() {
    image=$1
    expected=$2
    [ "$(docker image inspect --format '{{.Id}}' "$image")" = "$expected" ] || return 1
    installed=$(docker --host "unix://$socket" image inspect --format '{{.Id}}' "$image" 2>/dev/null || true)
    if [ "$installed" != "$expected" ]; then
        docker save "$image" | docker --host "unix://$socket" load >&2
        [ "$(docker --host "unix://$socket" image inspect --format '{{.Id}}' "$image")" = "$expected" ]
    fi
}

if ! (set -e
    seed_image "$probe" sha256:3cb067eab609612d81b4d82ff8ad71d73482bb3059a87b642d7e14f0ed659cde || exit 1
    seed_image "$sidecar" sha256:4cf657021dad432abf9d8914b1dc52fc97f3b1c1a18b9044f7512e47110b422d || exit 1
); then
    "$helper" remove "$2" >&2
    exit 1
fi
printf '%s\n' "$socket"
