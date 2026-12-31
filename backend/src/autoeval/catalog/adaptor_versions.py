"""Explicit tool/runtime separation for the pinned adaptor generations."""

import copy

LEGACY_ADAPTOR = "1fb877ace4a087cb805e9a3d5878dcce6349bc35"
CURRENT_ADAPTOR = "955089ab32ef696c231d628f5ad0d9da28f430c4"
DEEPSWE_ADAPTOR = "db6bf10c61d28d37da32b1b122ba2c216bc8c3b7"
# 新增 pier 工具与统一结果解析的适配器代次
PIER_ADAPTOR = "e5fc4f8f8f08bc06c933b2d0b95c34db02f26e32"
PROCESS_ADAPTOR = "5d78e6b5eac8ce652b4477459858c08c8082a1d6"
PROCESS_ADAPTORS = ("dab837b8d14c4c71944478563616dbdcb7f15a72", "3b9d0b0686a47e3e8292d4a97757525271b20876", PROCESS_ADAPTOR)
LOCAL_CLI_ADAPTORS = (DEEPSWE_ADAPTOR, *PROCESS_ADAPTORS, PIER_ADAPTOR)
EXECUTION_ADAPTORS = (CURRENT_ADAPTOR, *LOCAL_CLI_ADAPTORS)
# 编译输入只接受已登记代次，避免出现无法执行的适配器版本
ADAPTOR_REVISION_PATTERN = "^(?:" + "|".join((LEGACY_ADAPTOR, *EXECUTION_ADAPTORS)) + ")$"
STANDARD_REVISION = "4d7e3620bb9a32011155defda33094777a3cd3c6"
RUNTIME_FIELDS = {
    "execution",
    "container_name",
    "docker_image",
    "base_image",
    "mounts",
    "env_isolation",
    "case_images",
    "datasets_dir",
    "benchmark_version",
    "benchmark_repo",
    "benchmark_ref",
    "keep_container",
}


def separate_runtime(config, revision):
    if revision not in (LEGACY_ADAPTOR, *EXECUTION_ADAPTORS):
        raise ValueError("Unsupported adaptor revision")
    config = copy.deepcopy(config)
    runtime = {key: value for key, value in config["params"].items() if key in RUNTIME_FIELDS}
    if revision in EXECUTION_ADAPTORS:
        config["params"] = {
            key: value for key, value in config["params"].items() if key not in RUNTIME_FIELDS
        }
    return config, runtime, ["--no-template"] if revision == LEGACY_ADAPTOR else []
