"""Load the plugin directory as a package (its folder name is not a valid/unique module name)."""

import importlib.util
import sys
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parent.parent
PKG = "mycelium_hermes_plugin"


def _load():
    if PKG in sys.modules:
        return sys.modules[PKG]
    spec = importlib.util.spec_from_file_location(PKG, PLUGIN_DIR / "__init__.py",
                                                  submodule_search_locations=[str(PLUGIN_DIR)])
    mod = importlib.util.module_from_spec(spec)
    sys.modules[PKG] = mod
    spec.loader.exec_module(mod)
    return mod


_load()


def _register_platform():
    """Register the platform the way the plugin loader would, so ``Platform("mycelium")`` resolves."""
    from gateway.platform_registry import PlatformEntry, platform_registry
    adapter = sys.modules[PKG + ".adapter"]

    class _Ctx:
        def register_platform(self, **kw):
            platform_registry.register(PlatformEntry(source="plugin", **kw), scope=None)

    adapter.register(_Ctx())


_register_platform()


@pytest.fixture
def plugin():
    import importlib
    return importlib.import_module(PKG + ".adapter")


@pytest.fixture
def client_mod():
    import importlib
    return importlib.import_module(PKG + ".mycelium_client")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    for k in ("MYCELIUM_URL", "MYCELIUM_KEY", "MYCELIUM_AGENT_NAME", "MYCELIUM_CURSOR_FILE",
              "MYCELIUM_ALLOWED_USERS", "MYCELIUM_ALLOW_ALL_USERS", "MYCELIUM_ANSWERS_ONLY",
              "MYCELIUM_TOOLS", "MYCELIUM_HOME_CHANNEL", "MYCELIUM_FORWARD_NOTICES"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
