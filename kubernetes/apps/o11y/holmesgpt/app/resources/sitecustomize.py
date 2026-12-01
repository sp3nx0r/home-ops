# Holmes sends tools + a JSON-schema response_format in one request for non-Gemini models;
# llama.cpp then grammar-constrains the first token, so qwen answers checks without calling tools.
# Rebind _is_gemini_route in holmes.checks.checks only, so checks take the two-phase path
# (tool loop, then a tools-free structured call). Drop once Holmes makes this configurable.
import importlib.abc
import sys

_TARGET = "holmes.checks.checks"


class _TwoPhaseChecks(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name != _TARGET:
            return None
        sys.meta_path.remove(self)
        for finder in sys.meta_path:
            spec = getattr(finder, "find_spec", lambda *a: None)(name, path, target)
            if spec is not None:
                break
        else:
            return None
        exec_module = spec.loader.exec_module

        def _exec_module(module):
            exec_module(module)
            module._is_gemini_route = lambda _model: True
            print("sitecustomize: health checks use the two-phase path", file=sys.stderr)

        spec.loader.exec_module = _exec_module
        return spec


sys.meta_path.insert(0, _TwoPhaseChecks())
