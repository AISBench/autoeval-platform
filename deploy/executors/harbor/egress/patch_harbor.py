"""Install the fixed sidecar contract in the Harbor used by this runner."""

import inspect
import json
import shutil
from pathlib import Path

from harbor.environments.docker.docker import DockerEnvironment

HERE = Path(__file__).resolve().parent


def replace_once(source, old, new):
    if source.count(old) != 1:
        raise ValueError(f"Unsupported Harbor source, expected exactly one {old!r}")
    return source.replace(old, new)


def install():
    module = Path(inspect.getfile(DockerEnvironment))
    compose = DockerEnvironment._DOCKER_COMPOSE_EGRESS_CONTROL_PATH
    image_id = json.loads((HERE / "release.json").read_text())["image_id"]

    source = replace_once(
        module.read_text(),
        "await self._ensure_egress_control_sidecar_image_built()",
        f'self._env_vars.egress_control_sidecar_image_name = "{image_id}"',
    )
    source = replace_once(
        source,
        "            await self.prepare_logs_for_host()",
        "            if self._enable_egress_control:\n"
        "                from .autoeval_egress_diagnostics import collect_timeouts\n"
        "                await collect_timeouts(self)\n"
        "            await self.prepare_logs_for_host()",
    )
    overlay = replace_once(
        compose.read_text(),
        'entrypoint: ["/opt/egress-sidecar/entrypoint.sh"]',
        'pull_policy: never\n    entrypoint: ["/autoeval-egress.sh"]',
    )
    overlay = replace_once(
        overlay,
        "    environment:\n",
        "    environment:\n"
        '      EGRESS_CONTROL_READ_TIMEOUT: "${EGRESS_CONTROL_READ_TIMEOUT-300s}"\n'
        '      EGRESS_CONTROL_DIAL_TIMEOUT: "${EGRESS_CONTROL_DIAL_TIMEOUT-60s}"\n',
    )
    shutil.copyfile(HERE / "diagnostics.py", module.with_name("autoeval_egress_diagnostics.py"))
    module.write_text(source)
    compose.write_text(overlay)


if __name__ == "__main__":
    install()
