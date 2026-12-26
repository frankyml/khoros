"""
Khoros's launcher for an auto-detected test run, in the worktree:

  runner_launcher.py pytest [pytest arguments]       as `python -m pytest`
  runner_launcher.py unittest [unittest arguments]   as `python -m unittest`

`python -m <runner>` puts the current folder first on sys.path before the runner is imported, so a pytest.py,
unittest.py, _pytest/ or pluggy/ of the worktree (the change under test) would stand in for the test runner and
choose its own verdict. Here the runner, what it reports with (xml.etree for JUnit reports) and the pytest plugins
installed for the interpreter are imported with the current folder (and this file's folder) off sys.path (pytest gets
exactly those, as objects, with autoloading off: a worktree's *.dist-info cannot declare one); then sys.path is what
`python -m` gives (the worktree first), so the project's tests, conftest.py and modules behave as usual.

Before the worktree goes on the path, shadow_guard refuses the run (exit 86, "khoros: harness tampering: ...")
when a folder the run puts on the path holds a module named like one the interpreter could import from elsewhere
(an installed package, the standard library): code khoros trusts may import it late (pytest imports packaging for
minversion), and the worktree's would be imported instead. What pytest imports on demand is also imported here.
Residual risk: a folder the run puts on the path only once it runs (a conftest.py that edits sys.path).

Not `python -P` (Python 3.11+): the project's interpreter may be older. Stdlib only.
"""

import os
import sys


_PLUGIN_DISTS = []  # the distributions of the plugins loaded below: what they depend on may be imported late


def _trusted_imports(runner):
    """Import `runner` and what it reports with from the interpreter's own paths (sys.path holds no worktree).
    -> [(entry point name, plugin object)] of the pytest plugins installed for the interpreter (group pytest11),
    loaded here (ep.load(): `module`, `module:object`, extras or not). One that does not load is left out, and said
    so: it is never tried again later, with the worktree on the path."""
    import xml.etree.ElementTree  # noqa: F401  (JUnit reports)

    if runner == "unittest":
        import argparse  # noqa: F401
        import unittest  # noqa: F401
        from unittest import main  # noqa: F401
        return []
    import pytest  # noqa: F401
    for late in ("_pytest.junitxml", "packaging.version", "packaging.requirements", "iniconfig",
                 "pygments.lexers.python", "pygments.lexers.diff", "pygments.formatters.terminal",
                 "pygments.formatters.terminal256", "pygments.util"):
        try:  # what pytest imports only on demand (JUnit reports, minversion and required_plugins, colours)
            __import__(late)
        except Exception:  # noqa: BLE001 - not installed, or not that version: pytest copes, or needs none
            pass
    if os.environ.get("PYTEST_DISABLE_PLUGIN_AUTOLOAD"):
        return []  # the owner turned autoloading off: nothing to load
    try:
        from importlib.metadata import entry_points

        eps = entry_points()
        group = eps.select(group="pytest11") if hasattr(eps, "select") else eps.get("pytest11", [])
    except Exception:  # noqa: BLE001 - no metadata: pytest finds no plugins either
        group = []
    plugins = []
    for ep in group:
        if any(name == ep.name for name, _ in plugins):
            continue  # pytest loads the first of a name too
        try:
            plugins.append((ep.name, ep.load()))
            dist = getattr(ep, "dist", None)
            if dist is not None:
                _PLUGIN_DISTS.append(dist.metadata["Name"])
        except Exception as e:  # noqa: BLE001
            print(f"khoros: pytest plugin {ep.name} ({ep.value}) did not load, left out: {type(e).__name__}: {e}",
                  file=sys.stderr)
    return plugins


class _InstalledPlugins:
    """Registers the installed plugins with pytest under their entry-point names, as its autoloading would: so
    `-p no:<name>` (command line or ini) still turns one off, and `-p <name>` finds it registered and loads nothing.
    pytest calls pytest_addhooks for a plugin as soon as it is registered (a historic hook)."""

    def __init__(self, plugins):
        self.plugins = plugins

    def pytest_addhooks(self, pluginmanager):
        for name, plugin in self.plugins:
            if not pluginmanager.is_blocked(name) and pluginmanager.get_plugin(name) is None \
                    and not pluginmanager.is_registered(plugin):
                pluginmanager.register(plugin, name)


def _guard(mine):
    """khoros's shadow_guard, from this file's folder (which is not on sys.path)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("khoros_shadow_guard", os.path.join(mine, "shadow_guard.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv):
    if not argv or argv[0] not in ("pytest", "unittest"):
        print("usage: runner_launcher.py pytest|unittest [arguments]", file=sys.stderr)
        return 2
    runner, args = argv[0], argv[1:]
    here = os.getcwd()
    mine = os.path.dirname(os.path.abspath(__file__))
    path = [p for p in sys.path if p not in ("", ".") and os.path.abspath(p) not in (here, mine)]
    sys.path[:] = path
    plugins = _trusted_imports(runner)
    guard = _guard(mine)
    run_dirs = [here, *(guard.pytest_dirs(args, here) if runner == "pytest" else guard.unittest_dirs(args, here))]
    # a worktree module that would stand in for one trusted code may import later: refused. pytest's: the standard
    # library and what pytest and its plugins install and depend on; unittest's: the standard library
    guard.check(path, run_dirs, here, *((["pytest", *_PLUGIN_DISTS], ["pytest", "_pytest"]) if runner == "pytest"
                                        else ((), ())))
    sys.path[:] = [here, *path]  # as `python -m <runner>`
    if runner == "pytest":
        import pytest

        # pytest would look for plugins again now, with the worktree on the path: a *.dist-info folder there would
        # declare one (also under an installed plugin's name, which `-p <name>` looks up). It gets the installed
        # ones as objects, loaded above, and loads none by name.
        os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        sys.argv = ["pytest", *args]
        return int(pytest.main(args, plugins=[_InstalledPlugins(plugins)] if plugins else None))
    from unittest.main import main as unittest_main

    sys.argv = ["python -m unittest", *args]
    unittest_main(module=None)  # exits, as `python -m unittest` does
    return 0


if __name__ == "__main__":  # a multiprocessing child (spawn, forkserver) imports this file: it must not run again
    sys.exit(main(sys.argv[1:]))
