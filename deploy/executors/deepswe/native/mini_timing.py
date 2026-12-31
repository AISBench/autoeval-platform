"""Install request timing only in a dedicated, pinned Mini-SWE-Agent environment."""

import time
from contextlib import suppress
from contextvars import ContextVar
from functools import wraps


def install(model):
    if getattr(model, "_autoeval_timed", False):
        return
    call, query = model._query, model.query
    active = ContextVar("mini_request", default=None)

    @wraps(call)
    def timed(self, *args, **kwargs):
        # In 2.4.6 this method makes one synchronous LiteLLM call. Retry
        # backoff, prompt preparation and tool execution all happen outside it.
        start = time.perf_counter()
        response = call(self, *args, **kwargs)
        elapsed = time.perf_counter() - start
        with suppress(Exception):
            current = active.get()
            rid = response.get("id")
            if current is not None and isinstance(rid, str) and rid:
                current.append((rid, elapsed * 1000))
        return response

    @wraps(query)
    def observed(self, *args, **kwargs):
        calls = []
        token = active.set(calls)
        try:
            message = query(self, *args, **kwargs)
            with suppress(KeyError, TypeError, AttributeError, ValueError):
                response = message["extra"]["response"]
                ((rid, elapsed),) = calls
                if response["id"] == rid:
                    response.setdefault("duration_ms", elapsed)
            return message
        finally:
            active.reset(token)

    model._query, model.query = timed, observed
    model._autoeval_timed = True


def install_into_venv():
    import sys
    import sysconfig
    from importlib.metadata import version
    from pathlib import Path

    if sys.prefix == sys.base_prefix or (version("mini-swe-agent"), version("litellm")) != (
        "2.4.6",
        "1.96.2",
    ):
        raise RuntimeError("Expected the pinned Mini-SWE-Agent virtual environment")
    package = Path(sysconfig.get_path("purelib")) / "minisweagent/models"
    module = package / "litellm_model.py"
    source = module.read_text(encoding="utf-8")
    hook = "\nfrom ._autoeval_timing import install as _install_timing\n_install_timing(LitellmModel)\n"
    if (
        source.count("return litellm.completion(") != 1
        or '"response": response.model_dump()' not in source
    ):
        raise RuntimeError("Unsupported Mini-SWE-Agent response boundary")
    (package / "_autoeval_timing.py").write_bytes(Path(__file__).read_bytes())
    if not source.endswith(hook):
        module.write_text(source + hook, encoding="utf-8")


if __name__ == "__main__":
    install_into_venv()
