#!/bin/sh
set -eu
cd /opt/egress-sidecar

# Accept canonical whole seconds only. Limit length before shell arithmetic.
seconds() {
    value=${1%s}
    case "$1" in
        "$value"s) ;;
        *) return 1 ;;
    esac
    case "$value" in
        ''|0*|*[!0-9]*|?????*) return 1 ;;
    esac
    [ "$value" -le "$2" ]
}

read_timeout=${EGRESS_CONTROL_READ_TIMEOUT-300s}
dial_timeout=${EGRESS_CONTROL_DIAL_TIMEOUT-60s}
seconds "$read_timeout" 3600 || { echo 'EGRESS_CONTROL_READ_TIMEOUT requires 1s..3600s' >&2; exit 2; }
seconds "$dial_timeout" 120 || { echo 'EGRESS_CONTROL_DIAL_TIMEOUT requires 1s..120s' >&2; exit 2; }

# GOST's router reads dialTimeout from service metadata. Its HTTP sniffer
# reads readTimeout from handler metadata. Preserve the original policy setup.
if [ ! -f gost.yaml.in ]; then mv gost.yaml gost.yaml.in; fi
sed -e "/^      so_mark:/a\\      dialTimeout: $dial_timeout" \
    -e "/^        sniffing: true/a\\        readTimeout: $read_timeout" gost.yaml.in > gost.yaml
echo "egress readTimeout=$read_timeout dialTimeout=$dial_timeout"
exec ./entrypoint.sh
