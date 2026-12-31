#!/bin/sh
set -eu
cd /harbor/agent-deps
sha256sum --quiet -c wheels.sha256
for cmd in bash curl gcc git make pip3 python3; do command -v "$cmd" >/dev/null; done
python3 -c 'import sys; assert sys.version_info[:2] == (3, 12)'
export UV_NO_INDEX=1 UV_FIND_LINKS="$PWD/wheels" UV_PYTHON_DOWNLOADS=never
export UV_TOOL_DIR=/opt/autoeval/uv-tools UV_TOOL_BIN_DIR=/usr/local/bin
export LITELLM_LOCAL_MODEL_COST_MAP=True
uv_wheel=wheels/uv-0.7.13-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl
python3 - "$uv_wheel" <<'PY'
import shutil, sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as archive:
    member, = (name for name in archive.namelist() if name.endswith("/scripts/uv"))
    with archive.open(member) as source, open("/usr/local/bin/uv", "wb") as output:
        shutil.copyfileobj(source, output)
PY
chmod 755 /usr/local/bin/uv
/usr/local/bin/uv tool install --offline --no-index --find-links "$UV_FIND_LINKS" --python "$(command -v python3)" mini-swe-agent==2.4.6 \
    --with 'litellm[proxy]==1.96.2' --with 'pydantic==2.12.5'
"$UV_TOOL_DIR/mini-swe-agent/bin/python" mini_timing.py
mini-swe-agent --help >/dev/null
