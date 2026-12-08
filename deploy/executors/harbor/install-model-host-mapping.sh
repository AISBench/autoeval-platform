#!/bin/sh
set -eu
docker_env=${HARBOR_ROOT:-/opt/autoeval-harbor-093778bf}/src/harbor/environments/docker/docker.py \
    && grep -Fq 'self._host_network = host_network' "$docker_env" \
    && grep -Fq 'self._egress_control_services_compose_temp_dir = tempfile.TemporaryDirectory()' "$docker_env" \
    && sed -i '/self._host_network = host_network/a\        self._model_phase_policies = tuple(phase_network_policies)' "$docker_env" \
    && sed -i '/self._egress_control_services_compose_temp_dir = tempfile.TemporaryDirectory()/i\        from harbor.harbor_model_network import model_host_mapping\n        if mapping := model_host_mapping(self._model_phase_policies):\n            services[self._EGRESS_CONTROL_SERVICE_NAME] = {"extra_hosts": mapping}\n' "$docker_env"
