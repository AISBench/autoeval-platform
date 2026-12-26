ARG BASE
FROM ${BASE}
ARG BASE_ID
LABEL org.autoeval.parent-image=$BASE_ID
COPY manifest.json post-install.sh mini_timing.py wheels.sha256 /tmp/agent-deps/
RUN --mount=from=agent-wheels,target=/wheels \
    set -eu; cd /tmp/agent-deps; mkdir wheels; \
    while read -r hash path; do cp "/$path" "$path"; done < wheels.sha256; \
    sha256sum --quiet -c wheels.sha256; mkdir -p /opt/autoeval; \
    tar czf /opt/autoeval/mini-swe-agent.tar.gz manifest.json post-install.sh mini_timing.py wheels.sha256 wheels; \
    rm -rf /tmp/agent-deps
