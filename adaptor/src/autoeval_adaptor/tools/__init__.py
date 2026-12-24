"""内置工具适配器，导入即完成注册。"""

from .ais_bench import accuracy as _accuracy  # noqa: F401
from .ais_bench import harbor_agent as _harbor_agent  # noqa: F401
from .pier import pier_agent as _pier_agent  # noqa: F401
