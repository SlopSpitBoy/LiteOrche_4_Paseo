"""Local CLI worker orchestration and minimal Python API."""

__version__ = "0.4.4"

__all__ = [
    "ask", "debate", "run", "run_parallel", "wait", "inspect", "reply",
    "approve", "cancel", "merge", "clean",
]

_API_NAMES = frozenset(__all__)


def __getattr__(name):
    if name in _API_NAMES:
        from . import api
        value = getattr(api, name)
        globals()[name] = value
        return value
    if name == "api":
        from importlib import import_module
        module = import_module(".api", __name__)
        globals()["api"] = module
        return module
    raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))


def __dir__():
    return sorted(set(globals()) | _API_NAMES)
