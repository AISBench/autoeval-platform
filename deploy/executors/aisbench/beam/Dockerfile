ARG AISBENCH_BASE
FROM ${AISBENCH_BASE} AS build
COPY revision source.pack requirements.txt *.whl /build/
WORKDIR /build
RUN set -eu; \
    rev="$(cat revision)"; \
    git init -q /src; \
    git -C /src index-pack --stdin < source.pack; \
    git -C /src checkout -q -b locked "$rev"; \
    test "$(git -C /src rev-parse HEAD)" = "$rev"; \
    timeout 45 python3 -m pip install --no-index --no-cache-dir --no-build-isolation --no-deps \
      --target /beam/site "git+file:///src@$rev"; \
    python3 -m pip install --no-index --no-cache-dir --no-deps --require-hashes \
      --find-links /build --target /beam/site -r requirements.txt; \
    cp /src/examples/local_process_acceptance.py revision /beam/

FROM ${AISBENCH_BASE}
COPY --from=build /beam /opt/beam
COPY check.py policy.json /opt/beam/
ENV PATH=/opt/beam/site/bin:$PATH HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1
RUN printf '%s\n' "import sys; sys.path.insert(0, '/opt/beam/site')" \
      > "$(python3 -c 'import site; print(site.getsitepackages()[0])')/zz-beam.pth" \
    && python3 /opt/beam/check.py
