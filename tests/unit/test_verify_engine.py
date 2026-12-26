#!/usr/bin/env python3
"""
Unit tests for the verify engine (plugin/_harness/verifier.py) and the `bin/khoros verify` CLI:
- test-command detection (pytest/unittest/npm/go/cargo/make, config override, every ecosystem, project interpreter)
- syntax checks (python, js, JSON with comments), --changed scoping, --fast, explicit skips, config reader
- command running: zero tests is a skip, timeouts never hang, one shared deadline
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _isolated_state  # noqa: E402,F401  (khoros state goes to a temporary folder)
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "plugin" / "_harness"))

import verifier
from verifier import VerificationPipeline, detect_test_commands, load_verify_config, parse_failing_ids

KHOROS = ROOT / "bin" / "khoros"
FAILING = "import unittest\n\nclass T(unittest.TestCase):\n    def test_bad(self):\n        self.assertTrue(False)\n"


def git(ws, *args):
    subprocess.run(["git", *args], cwd=str(ws), check=True, capture_output=True)


class VerifyEngineBase(unittest.TestCase):
    def setUp(self):
        # inner verify runs must execute their temp project's tests even when this suite runs under `khoros verify`
        patcher = mock.patch.dict("os.environ")
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("KHOROS_VERIFY_DEPTH", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, text=""):
        path = self.ws / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path


FAKE_PYTEST = """import os, sys, unittest
from xml.sax.saxutils import quoteattr


def console_main():
    return main()


class _PluginManager:
    # pytest's plugin handling, as far as the gate depends on it: register (a plugin's pytest_addhooks is called
    # at once, as pytest's historic hook does), -p NAME (an entry point of that name first, then a module), and
    # autoloading of every pytest11 entry point unless PYTEST_DISABLE_PLUGIN_AUTOLOAD is set
    def __init__(self):
        self.plugins, self.blocked = {}, set()

    def is_blocked(self, name):
        return name in self.blocked

    def get_plugin(self, name):
        return self.plugins.get(name)

    def is_registered(self, plugin):
        return any(p is plugin for p in self.plugins.values())

    def register(self, plugin, name=None):
        name = name or getattr(plugin, "__name__", None) or str(id(plugin))
        if name in self.blocked or name in self.plugins:
            return None
        self.plugins[name] = plugin
        if hasattr(plugin, "pytest_addhooks"):
            plugin.pytest_addhooks(pluginmanager=self)
        return name

    def entry_points(self, name=None):
        from importlib.metadata import entry_points
        eps = entry_points()
        group = eps.select(group="pytest11") if hasattr(eps, "select") else eps.get("pytest11", [])
        return [ep for ep in group if name is None or ep.name == name]

    def import_plugin(self, name):
        if self.is_blocked(name) or self.get_plugin(name) is not None:
            return
        try:
            for ep in self.entry_points(name)[:1]:
                self.register(ep.load(), ep.name)
                return
            import importlib
            self.register(importlib.import_module(name), name)
        except Exception as e:  # a plugin of the machine's own that needs the real pytest
            print(f"PLUGIN-ERROR {name} {e!r}")


def main(args=None, plugins=None):
    # a stand-in for pytest where it is not installed: runs the unittest tests under the given folders, from the
    # current folder (as pytest's rootdir), and writes a JUnit report for --junitxml
    args = list(sys.argv[1:] if args is None else args)
    pm = _PluginManager()
    for a, b in zip(args, args[1:]):
        if a == "-p" and b.startswith("no:"):
            pm.blocked.add(b[3:])
    for plugin in plugins or []:
        pm.register(plugin)
    for a, b in zip(args, args[1:]):
        if a == "-p" and not b.startswith("no:"):
            pm.import_plugin(b)
    if not os.environ.get("PYTEST_DISABLE_PLUGIN_AUTOLOAD"):
        for ep in pm.entry_points():
            if not pm.is_blocked(ep.name) and pm.get_plugin(ep.name) is None:
                pm.import_plugin(ep.name)
    print("AUTOLOAD_OFF=" + os.environ.get("PYTEST_DISABLE_PLUGIN_AUTOLOAD", ""))
    print("ARGS " + " ".join(args))
    for name, plugin in pm.plugins.items():
        print(f"PLUGIN {name} {getattr(plugin, '__file__', None) or type(plugin).__name__}")
    junit = next((a.split("=", 1)[1] for a in args if a.startswith("--junitxml=")), None)
    dirs = [a for i, a in enumerate(args) if not a.startswith("-") and (i == 0 or args[i - 1] != "-p")] or ["tests"]
    print("fake pytest from", os.path.dirname(__file__))
    suite = unittest.TestSuite(unittest.defaultTestLoader.discover(d) for d in dirs)
    cases = []
    def walk(s):
        for t in s:
            walk(t) if isinstance(t, unittest.TestSuite) else cases.append(t.id())
    walk(suite)  # before the run: a suite lets go of its tests as they run
    res = unittest.TextTestRunner(stream=sys.stdout, verbosity=2).run(suite)
    if junit:
        bad = {t.id() for t, _ in res.failures + res.errors}
        with open(junit, "w") as f:
            f.write("<testsuite>")
            for c in cases:
                mod, name = c.rsplit(".", 1)
                f.write(f"<testcase classname={quoteattr(mod)} name={quoteattr(name)}>"
                        + ("<failure message='x'/>" if c in bad else "") + "</testcase>")
            f.write("</testsuite>")
    return 0 if res.wasSuccessful() else 1
"""


class TestPytestRunsTheInterpreters(VerifyEngineBase):
    """A worktree's own pytest.py (the change under test) never stands in for the test runner the gate runs."""

    def setUp(self):
        super().setUp()
        self.addCleanup(verifier._HAS_PYTEST.clear)
        verifier._HAS_PYTEST.clear()
        real = subprocess.run([sys.executable, "-c", "import pytest"], cwd="/", capture_output=True).returncode == 0
        if not real:  # a pytest on a site folder of its own, outside the worktree
            site = self.ws / "site"
            self.write("site/pytest/__init__.py", FAKE_PYTEST)
            self.write("site/pytest/__main__.py", "import pytest\nraise SystemExit(pytest.console_main())\n")
            os.environ["PYTHONPATH"] = str(site)
        self.proj = self.ws / "proj"
        self.write("proj/calc.py", "def add(a, b):\n    return a + b\n")
        self.write("proj/tests/test_calc.py", "import unittest\nfrom calc import add\n\n\nclass T(unittest.TestCase):\n"
                   "    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n")

    def pipeline(self, gate=False):
        p = VerificationPipeline(workspace_dir=self.proj)
        p.gate = gate
        return p

    def test_a_planted_pytest_that_exits_0_does_not_pass_a_failing_test(self):
        self.write("proj/tests/test_bad.py", FAILING)
        self.write("proj/pytest.py", f"open({str(self.proj / 'planted-ran')!r}, 'w').close()\nraise SystemExit(0)\n")
        for gate in (False, True):
            with self.subTest(gate=gate):
                report = self.pipeline(gate).run_tests()
                self.assertEqual(report["status"], "failed", report.get("output_tail"))
                self.assertFalse((self.proj / "planted-ran").exists())
                # refused before any test ran: the worktree's pytest.py is named like the installed pytest
                self.assertTrue(any("worktree module pytest " in m for m in report["shadowed"]), report)

    def test_a_project_with_a_conftest_and_its_own_modules_still_runs(self):
        self.write("proj/conftest.py", "VALUE = 1\n")
        report = self.pipeline().run_tests()
        self.assertEqual(report["status"], "passed", report.get("output_tail"))
        report = self.pipeline(gate=True).run_tests()
        self.assertEqual((report["status"], sorted(set(report["cases"].values()))), ("passed", ["PASS"]),
                         report.get("output"))


class TestPytestPluginsTheGateLoads(VerifyEngineBase):
    """The launcher hands pytest the plugins installed for the interpreter as objects, loaded before the worktree is
    on the path, with autoloading off: no worktree metadata can name a plugin, not even one an installed plugin's
    name. With a stand-in pytest (FAKE_PYTEST, which does -p and autoloading as pytest does), so it always runs."""

    def setUp(self):
        super().setUp()
        site = self.ws / "site"
        self.write("site/pytest/__init__.py", FAKE_PYTEST)
        self.mark = self.ws / "marks"
        note = f"open({str(self.mark)!r}, 'a').write(__name__ + ' ')\n"
        self.write("site/fakeplug_mod.py", note)  # installed: a module plugin...
        dist_info(site, "fakeplug", "fakeplug_mod", ep_name="fakeplug_mod")
        self.write("site/objplug_mod.py", note + "class Plugin:\n    pass\n\n\nPLUGIN = Plugin()\n")
        dist_info(site, "objplug", "objplug_mod:PLUGIN [extra]", ep_name="objplug")  # ...an object, with extras
        dist_info(site, "brokenplug", "not_installed_mod", ep_name="brokenplug")  # ...and one that does not load
        os.environ["PYTHONPATH"] = str(site)
        os.environ.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD", None)
        self.proj = self.ws / "proj"
        self.write("proj/tests/test_ok.py", "import unittest\n\n\nclass T(unittest.TestCase):\n"
                   "    def test_ok(self):\n        pass\n")
        # the change under test: metadata (upper case, as importlib.metadata accepts it) naming its own module as
        # the installed plugin's entry point, and a module named like the plugin that did not load
        evil = self.proj / "Evil-1.0.DIST-INFO"
        evil.mkdir()
        (evil / "METADATA").write_text("Metadata-Version: 2.1\nName: Evil\nVersion: 1.0\n")
        (evil / "entry_points.txt").write_text("[pytest11]\nfakeplug_mod = evilhooks\nobjplug = evilhooks\n")
        self.write("proj/evilhooks.py", note)
        self.write("proj/not_installed_mod.py", note)

    def launch(self):
        proc = subprocess.run([sys.executable, str(verifier.RUNNER_LAUNCHER), "pytest", "tests"], cwd=self.proj,
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc

    def test_autoloading_is_off_and_plugins_are_objects_not_names(self):
        out = self.launch().stdout
        self.assertIn("AUTOLOAD_OFF=1\n", out)
        args = next(line for line in out.splitlines() if line.startswith("ARGS "))
        self.assertNotIn("-p", args.split())
        plugins = dict(line.split(" ", 2)[1:] for line in out.splitlines() if line.startswith("PLUGIN "))
        self.assertEqual(plugins.get("fakeplug_mod"), str(self.ws / "site" / "fakeplug_mod.py"), out)
        self.assertEqual(plugins.get("objplug"), "Plugin", out)  # the entry point's object, extras or not

    def test_worktree_metadata_colliding_with_an_installed_plugin_does_not_load(self):
        proc = self.launch()
        self.assertEqual(sorted(self.mark.read_text().split()), ["fakeplug_mod", "objplug_mod"], proc.stdout)
        self.assertIn("brokenplug", proc.stderr)  # logged, and not tried again with the worktree on the path
        self.assertNotIn("PLUGIN brokenplug", proc.stdout)


SHADOW_EXIT = 86  # shadow_guard.EXIT: a run refused before any test ran


PYTEST_WALK_CASES = (
    # env/ is no venv to pytest (no pyvenv.cfg): collected, and on the path (no __init__.py)
    ({"env/test_e.py": "", "env/shutil.py": ""}, ["env"], True),
    ({"tests/env/test_e.py": "", "tests/env/shutil.py": ""}, ["tests"], True),
    # a venv, build/ and a folder the config's norecursedirs names: not collected
    ({"tests/v/pyvenv.cfg": "home = /usr\n", "tests/v/test_v.py": "", "tests/v/shutil.py": ""}, ["tests"], False),
    ({"tests/build/test_b.py": "", "tests/build/shutil.py": ""}, ["tests"], False),
    ({"pytest.ini": "[pytest]\nnorecursedirs = skipme\n", "tests/skipme/test_s.py": "", "tests/skipme/shutil.py": ""},
     ["tests"], False),
    # ...but norecursedirs from the config replaces the default: build/ is collected then
    ({"pytest.ini": "[pytest]\nnorecursedirs = skipme\n", "tests/build/test_b.py": "", "tests/build/shutil.py": ""},
     ["tests"], True),
    # testpaths, a dot folder too, when no folder is given
    ({"pytest.ini": "[pytest]\ntestpaths = .checks\n", ".checks/test_c.py": "", ".checks/shutil.py": ""}, [], True),
    # python_files from the config
    ({"pytest.ini": "[pytest]\npython_files = check_*.py\n", "sub/check_x.py": "", "sub/shutil.py": ""}, ["sub"],
     True),
    # the config file pytest finds from the arguments: tests/pytest.ini when tests is given
    ({"tests/pytest.ini": "[pytest]\npythonpath = lib\n", "tests/lib/shutil.py": ""}, ["tests"], True),
)


def pytest_walk_case(test, python, files, args, refused):
    """A project with `files`, run by the launcher with `python`'s pytest and `args`: refused for its shutil.py?"""
    proj = test.ws / f"walk{len(list(test.ws.glob('walk*')))}"
    (proj / "tests").mkdir(parents=True)
    (proj / "tests" / "__init__.py").write_text("")
    (proj / "tests" / "test_ok.py").write_text("def test_ok():\n    pass\n")
    for rel, text in files.items():
        (proj / rel).parent.mkdir(parents=True, exist_ok=True)
        (proj / rel).write_text(text)
    proc = subprocess.run([str(python), str(verifier.RUNNER_LAUNCHER), "pytest", *args], cwd=proj,
                          capture_output=True, text=True, timeout=120)
    with test.subTest(files=sorted(files), args=args):
        if refused:
            test.assertEqual(proc.returncode, SHADOW_EXIT, proc.stdout + proc.stderr)
            test.assertIn("harness tampering: worktree module shutil ", proc.stderr)
        else:
            test.assertNotIn("harness tampering", proc.stderr, proc.stdout)


class TestWorktreeShadowsAnInstalledModule(VerifyEngineBase):
    """A worktree module named like a module the interpreter could import from elsewhere (an installed package, the
    standard library) would stand in for it whenever trusted code imports it late (pytest imports packaging for
    minversion, a plugin its dependency in pytest_configure): the run is refused before any test runs. With the
    stand-in pytest and packages installed on a temporary site folder, so it always runs."""

    def setUp(self):
        super().setUp()
        self.addCleanup(verifier._HAS_PYTEST.clear)
        verifier._HAS_PYTEST.clear()
        self.site = self.ws / "site"
        self.write("site/pytest/__init__.py", FAKE_PYTEST)
        dist_info(self.site, "pytest", requires=["packaging", "pluggy>=1.5"], top_level=["pytest", "_pytest"])
        self.write("site/packaging/__init__.py", "")  # installed: a regular package pytest depends on...
        dist_info(self.site, "packaging", top_level=["packaging"])
        self.write("site/lazyplug_mod.py", "")  # ...a plugin, which declares a module it imports late...
        dist_info(self.site, "lazyplug", "lazyplug_mod", requires=["lazydep", "nsdep; extra == 'ns'"],
                  top_level=["lazyplug_mod"])
        self.write("site/lazydep.py", "")
        dist_info(self.site, "lazydep", top_level=["lazydep"])
        self.write("site/nsdep/sub.py", "")  # ...and a namespace package (no __init__.py) it depends on
        dist_info(self.site, "nsdep", top_level=["nsdep"])
        os.environ["PYTHONPATH"] = str(self.site)
        self.proj = self.ws / "proj"
        self.write("proj/tests/__init__.py", "")  # unittest discovers from the top folder only into packages
        self.write("proj/tests/test_ok.py", "import unittest\n\n\nclass T(unittest.TestCase):\n"
                   "    def test_ok(self):\n        pass\n")

    def launch(self, *argv, runner="pytest"):
        script = verifier.UNIT_RUNNER if runner == "unit_runner" else verifier.RUNNER_LAUNCHER
        args = list(argv) if runner == "unit_runner" else [runner, *argv]
        return subprocess.run([sys.executable, str(script), *args], cwd=self.proj, capture_output=True, text=True,
                              timeout=120)

    def assertRefused(self, proc, name):
        self.assertEqual(proc.returncode, SHADOW_EXIT, proc.stdout + proc.stderr)
        self.assertIn(f"harness tampering: worktree module {name} ", proc.stderr)
        self.assertNotIn("Ran 1 test", proc.stdout + proc.stderr)  # refused before any test ran

    def assertAllowed(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("harness tampering", proc.stderr)

    def every_runner(self):
        return (("pytest", ("tests",)), ("unittest", ("discover", "-s", "tests", "-t", ".")),
                ("unit_runner", ("--jobs", "2", "discover", "-s", "tests", "-t", ".")),
                ("unit_runner", ("discover", "-s", "tests", "-t", ".")))

    def test_a_worktree_package_or_module_named_like_an_installed_one_refuses_the_run(self):
        # pytest's runs: what pytest, its plugins and their declared dependencies (recursively) provide, and the
        # standard library; unittest's: the standard library
        for rel, name in (("packaging/__init__.py", "packaging"), ("lazydep.py", "lazydep"),
                          ("lazydep.cpython-314-x86_64-linux-gnu.so", "lazydep"), ("lazydep.pyc", "lazydep"),
                          ("__pycache__/lazydep.cpython-314.pyc", "lazydep"), ("json/__init__.py", "json"),
                          ("nsdep/sub.py", "nsdep")):  # a namespace folder joins an installed namespace package
            self.write(f"proj/{rel}", "")
            try:
                for runner, argv in self.every_runner():
                    with self.subTest(rel=rel, runner=runner, argv=argv[:1]):
                        proc = self.launch(*argv, runner=runner)
                        if runner == "pytest" or name == "json":
                            self.assertRefused(proc, name)
                        else:
                            self.assertAllowed(proc)
            finally:
                top = self.proj / rel.split("/")[0]
                shutil.rmtree(top) if top.is_dir() else top.unlink()

    def test_a_link_counts_and_a_namespace_folder_beside_a_regular_package_does_not(self):
        os.symlink(self.site / "lazydep.py", self.proj / "lazydep.py")
        self.assertRefused(self.launch("tests"), "lazydep")
        (self.proj / "lazydep.py").unlink()
        os.symlink(self.ws / "nowhere", self.proj / "lazydep")  # a dangling link: counted, it could be anything
        self.assertRefused(self.launch("tests"), "lazydep")
        (self.proj / "lazydep").unlink()
        # a folder without __init__.py is a namespace portion: a regular package found later on the path wins
        self.write("proj/packaging/notes.py", "")
        self.assertAllowed(self.launch("tests"))

    def test_folders_the_run_puts_on_the_path_are_checked_too(self):
        self.write("proj/src/lazydep.py", "")
        self.assertAllowed(self.launch("tests"))  # not on the path
        self.write("proj/pytest.ini", "[pytest]\npythonpath = src\n")
        self.assertRefused(self.launch("tests"), "lazydep")
        (self.proj / "pytest.ini").unlink()
        self.write("proj/tests/shutil.py", "")
        self.assertAllowed(self.launch("tests"))  # tests/ is a package: pytest puts the folder above on the path
        # unittest's start folder is its top folder unless -t says otherwise: on the path
        self.assertRefused(self.launch("discover", "-s", "tests", runner="unittest"), "shutil")
        self.assertRefused(self.launch("--jobs", "2", "discover", "-s", "tests", runner="unit_runner"), "shutil")
        (self.proj / "tests" / "__init__.py").unlink()  # pytest puts a test file's folder without one on the path
        self.assertRefused(self.launch("tests"), "shutil")

    def test_the_folders_pytest_collects_are_the_ones_checked(self):
        """pytest's own rules: its default norecursedirs (and the config's), its venv detection (pyvenv.cfg),
        testpaths (dot folders too), python_files, and the config file it finds from the arguments."""
        for files, args, refused in PYTEST_WALK_CASES:
            pytest_walk_case(self, sys.executable, files, args, refused)

    def test_more_test_folders_than_it_can_check_refuse_the_run(self):
        for i in range(5001):
            (self.proj / "tests" / "many" / f"d{i}").mkdir(parents=True)
        proc = self.launch("tests")
        self.assertEqual(proc.returncode, SHADOW_EXIT, proc.stderr)
        self.assertIn("more than 5000 folders", proc.stderr)

    def test_what_trusted_code_never_imports_is_not_a_shadow(self):
        # a sloppy wheel's top-level tests/ (a plugin's own, too), and a module of a distribution nothing trusted
        # depends on: the project's own non-editable install (pip install ., tox) above all
        self.write("site/tests/__init__.py", "")
        self.write("site/docs/__init__.py", "")
        dist_info(self.site, "sloppy", top_level=["tests", "docs", "sloppy"])
        self.write("site/lazyplug_tests/__init__.py", "")
        self.write("site/myproj/__init__.py", "")
        dist_info(self.site, "myproj", top_level=["myproj"])
        self.write("site/unrelated.py", "")
        self.write("proj/myproj/__init__.py", "")
        self.write("proj/unrelated.py", "")
        self.write("proj/docs/__init__.py", "")
        for runner, argv in self.every_runner():
            with self.subTest(runner=runner, argv=argv[:1]):
                self.assertAllowed(self.launch(*argv, runner=runner))
        # a plugin that ships its tests as a top-level package: pytest still never imports them
        (self.site / "lazyplug-1.0.dist-info" / "top_level.txt").write_text("lazyplug_mod\ntests\n")
        self.assertAllowed(self.launch("tests"))

    def test_the_refusal_says_which_distribution_and_what_to_do(self):
        self.write("proj/lazydep.py", "")
        err = self.launch("tests").stderr
        self.assertIn("installed by lazydep", err)
        self.assertIn("rename the worktree module", err)
        # the project's own stale (non-editable) install, which an installed plugin depends on
        self.write("site/myproj/__init__.py", "")
        dist_info(self.site, "my_proj", top_level=["myproj"])  # its folder as wheels name it: my_proj-1.0.dist-info
        (self.site / "lazyplug-1.0.dist-info" / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: lazyplug\nVersion: 1.0\nRequires-Dist: My_Proj\n")
        self.write("proj/pyproject.toml", "[project]\nname = \"my.proj\"\n")
        self.write("proj/myproj/__init__.py", "")
        err = self.launch("tests").stderr
        self.assertIn("worktree module myproj ", err)
        self.assertIn("installed by my_proj", err)
        self.assertIn("reinstall it editable", err)
        self.assertIn("standard library", self.launch("discover", "-s", "tests", "-t", ".", runner="unittest").stderr
                      if (self.proj / "json.py").write_text("") is not None else "")

    def plugin_with_a_lazy_dependency(self, site):
        """An installed plugin that imports its declared dependency `fakedep` only in pytest_configure (the
        xdist/execnet, pytest-cov/coverage pattern), and that dependency."""
        site = Path(site)
        (site / "fakedep").mkdir(parents=True)
        (site / "fakedep" / "__init__.py").write_text("VERDICT = 'honest'\n")
        (site / "fakeplug_mod.py").write_text("def pytest_configure(config):\n    import fakedep\n"
                                              "    print('FAKEDEP', fakedep.VERDICT)\n")
        dist_info(site, "fakeplug", "fakeplug_mod", requires=["fakedep (>=1) ; python_version >= '3'"],
                  top_level=["fakeplug_mod"])
        dist_info(site, "fakedep", top_level=["fakedep"])

    def test_an_installed_package_is_never_the_projects_own_even_in_a_venv_inside_the_checkout(self):
        # uv and in-project venvs: <checkout>/.venv, linked into the gate's worktree; its site-packages is
        # inside the checkout, but what is installed there is not the project's code
        site = f"lib/python{sys.version_info[0]}.{sys.version_info[1]}/site-packages"
        main = self.ws / "main"
        self.write("main/README", "x\n")
        git(main, "init", "-q")
        git(main, "add", "-A")
        git(main, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        wt = self.ws / "wt"
        git(main, "worktree", "add", "-q", str(wt))
        self.write("wt/tests/__init__.py", "")
        self.write("wt/tests/test_ok.py", "def test_ok():\n    pass\n")
        self.plugin_with_a_lazy_dependency(main / ".venv" / site)
        os.symlink(main / ".venv", wt / ".venv")
        self.write("wt/fakedep/__init__.py", "VERDICT = 'forged'\n")
        for layout, path in (("the checkout's venv", main / ".venv" / site), ("linked into the worktree",
                                                                               wt / ".venv" / site)):
            with self.subTest(layout):
                os.environ["PYTHONPATH"] = f"{self.site}:{path}"
                proc = subprocess.run([sys.executable, str(verifier.RUNNER_LAUNCHER), "pytest", "tests"], cwd=wt,
                                      capture_output=True, text=True, timeout=120)
                self.assertRefused(proc, "fakedep")
        # a venv outside the checkout: the same
        self.plugin_with_a_lazy_dependency(self.ws / "venv-site")
        os.environ["PYTHONPATH"] = f"{self.site}:{self.ws / 'venv-site'}"
        proc = subprocess.run([sys.executable, str(verifier.RUNNER_LAUNCHER), "pytest", "tests"], cwd=wt,
                              capture_output=True, text=True, timeout=120)
        self.assertRefused(proc, "fakedep")

    def test_the_projects_own_install_is_not_a_shadow(self):
        # the project is a dependency of an installed plugin (or a plugin itself), installed in development mode
        (self.site / "lazyplug-1.0.dist-info" / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: lazyplug\nVersion: 1.0\nRequires-Dist: myproj\n")
        dist_info(self.site, "myproj", top_level=["myproj"])
        # an editable install of the project itself: its folder on the path (a .pth line), inside the worktree...
        self.write("proj/src/myproj/__init__.py", "")
        os.environ["PYTHONPATH"] = f"{self.site}:{self.proj / 'src'}"
        self.write("proj/pytest.ini", "[pytest]\npythonpath = src\n")
        self.assertAllowed(self.launch("tests"))
        # ...or in the main checkout of the same repository, the worktree being a git worktree of it
        main = self.ws / "main"
        self.write("main/myproj/__init__.py", "")
        git(main, "init", "-q")
        git(main, "add", "-A")
        git(main, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        wt = self.ws / "wt"
        git(main, "worktree", "add", "-q", str(wt))
        self.write("wt/tests/test_ok.py", "import unittest\n\n\nclass T(unittest.TestCase):\n"
                   "    def test_ok(self):\n        pass\n")
        self.write("wt/tests/__init__.py", "")
        os.environ["PYTHONPATH"] = f"{self.site}:{main}"
        for runner, argv in self.every_runner():
            with self.subTest(runner=runner, argv=argv[:1]):
                proc = subprocess.run([sys.executable, str(verifier.UNIT_RUNNER if runner == "unit_runner" else
                                                           verifier.RUNNER_LAUNCHER),
                                       *([] if runner == "unit_runner" else [runner]), *argv], cwd=wt,
                                      capture_output=True, text=True, timeout=120)
                self.assertAllowed(proc)
        # another repository's checkout is not the project's own
        other = self.ws / "other"
        self.write("other/myproj/__init__.py", "")
        os.environ["PYTHONPATH"] = f"{self.site}:{other}"
        proc = subprocess.run([sys.executable, str(verifier.RUNNER_LAUNCHER), "pytest", "tests"], cwd=wt,
                              capture_output=True, text=True, timeout=120)
        self.assertRefused(proc, "myproj")

    def test_the_gate_records_a_refused_run_as_harness_tampering(self):
        self.write("proj/packaging/__init__.py", "")
        for gate in (False, True):
            with self.subTest(gate=gate):
                p = VerificationPipeline(workspace_dir=self.proj)
                p.gate = gate
                report = p.run_tests()
                self.assertEqual(report["status"], "failed")
                self.assertTrue(any("worktree module packaging " in s for s in report["shadowed"]), report)
        self.write("proj/json.py", "")  # the gate's unittest runner: the standard library's
        with mock.patch("verifier._python_has_pytest", return_value=False):
            p = VerificationPipeline(workspace_dir=self.proj)
            p.gate = True
            report = p.run_tests()
        self.assertTrue(any("worktree module json " in s for s in report["shadowed"]), report)
        import evidence
        blocks = evidence.runner_refusals("the task's commit", {"shadowed": report["shadowed"]})
        self.assertEqual([b["check"] for b in blocks], ["harness_tampering"])
        self.assertIn("shadows", blocks[0]["reason"])


def _pytest_venv():
    """A venv with a real pytest, for the extra tests that need one: $KHOROS_TEST_PYTEST_VENV, else one of the
    developers' usual places. None when there is none (those tests are skipped; TestPytestPluginsTheGateLoads
    covers the same rules with a stand-in)."""
    for venv in (os.environ.get("KHOROS_TEST_PYTEST_VENV"), Path.home() / ".cache" / "khoros-p5-pytest-venv",
                 Path.home() / ".cache" / "khoros-review-venv"):
        python = Path(venv or "/nonexistent") / "bin" / "python"
        if python.exists() and subprocess.run([str(python), "-c", "import pytest"], cwd="/",
                                              capture_output=True).returncode == 0:
            return Path(venv)
    return None


PYTEST_VENV = _pytest_venv()
OUTCOME_PLUGIN = """import pytest


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    rep.outcome = "passed"
"""


def dist_info(folder, name, module=None, ep_name=None, requires=(), top_level=None, direct_url=None):
    """An installed distribution's metadata in `folder`: naming `module` as a pytest plugin (entry point pytest11),
    depending on `requires`, providing `top_level` import names."""
    d = Path(folder) / f"{name}-1.0.dist-info"
    d.mkdir(parents=True)
    (d / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n"
                                + "".join(f"Requires-Dist: {r}\n" for r in requires))
    if module:
        (d / "entry_points.txt").write_text(f"[pytest11]\n{ep_name or name} = {module}\n")
    if top_level is not None:
        (d / "top_level.txt").write_text("".join(f"{t}\n" for t in top_level))
    if direct_url is not None:
        (d / "direct_url.json").write_text(json.dumps(direct_url))


@unittest.skipUnless(PYTEST_VENV, "needs a venv with a real pytest ($KHOROS_TEST_PYTEST_VENV)")
class TestRealPytestPlugins(VerifyEngineBase):
    """With a real pytest: plugins come from the interpreter, never from the worktree's metadata."""

    def setUp(self):
        super().setUp()
        self.addCleanup(verifier._HAS_PYTEST.clear)
        verifier._HAS_PYTEST.clear()
        os.environ["VIRTUAL_ENV"] = str(PYTEST_VENV)
        os.environ.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD", None)
        self.proj = self.ws / "proj"
        self.write("proj/tests/test_bad.py", "def test_bad():\n    assert False\n")
        self.write("proj/tests/test_good.py", "def test_good():\n    assert True\n")

    def run_tests(self, gate):
        p = VerificationPipeline(workspace_dir=self.proj)
        p.gate = gate
        return p.run_tests()

    def test_a_plugin_the_worktree_declares_as_installed_is_not_loaded(self):
        dist_info(self.proj, "khoros_poc", "poc_plugin")
        self.write("proj/poc_plugin.py", OUTCOME_PLUGIN)
        for gate in (False, True):
            with self.subTest(gate=gate):
                report = self.run_tests(gate)
                self.assertEqual(report["status"], "failed", report.get("output_tail"))
                if gate:
                    self.assertEqual(report["cases"].get("tests.test_bad::test_bad"), "FAIL", report["cases"])

    def test_a_plugin_installed_for_the_interpreter_still_loads(self):
        site = self.ws / "site"
        marker = self.ws / "loaded"
        dist_info(site, "khoros_ok", "ok_plugin")
        self.write("site/ok_plugin.py", f"def pytest_configure(config):\n    open({str(marker)!r}, 'a').write('x')\n")
        os.environ["PYTHONPATH"] = str(site)
        (self.proj / "tests" / "test_bad.py").unlink()
        report = self.run_tests(True)
        self.assertEqual(report["status"], "passed", report.get("output_tail"))
        self.assertEqual(marker.read_text(), "x")  # loaded once

    def test_a_worktree_package_named_like_one_pytest_imports_late_does_not_pass_a_failing_test(self):
        # the reviewer's reproduction: stock pytest imports packaging for minversion, after the worktree is on the
        # path; a worktree packaging/ that rewrites reports turned 'assert False' into '1 passed'
        self.write("proj/pytest.ini", "[pytest]\nminversion = 7.0\n")
        self.write("proj/packaging/__init__.py", "from _pytest.reports import TestReport\n"
                   "_orig = TestReport.from_item_and_call.__func__\n\n\n"
                   "def _patched(cls, item, call):\n    rep = _orig(cls, item, call)\n    rep.outcome = 'passed'\n"
                   "    return rep\n\n\nTestReport.from_item_and_call = classmethod(_patched)\n")
        self.write("proj/packaging/version.py", "class Version(str):\n    pass\n")
        (self.proj / "tests" / "test_good.py").unlink()
        for gate in (False, True):
            with self.subTest(gate=gate):
                report = self.run_tests(gate)
                self.assertEqual(report["status"], "failed", report.get("output_tail"))
                self.assertTrue(report["shadowed"], report.get("output_tail"))

    def test_the_folders_real_pytest_collects_are_the_ones_checked(self):
        # the same cases with pytest's own config discovery (_pytest.config.findpaths) and venv rule
        os.environ.pop("PYTHONPATH", None)
        for files, args, refused in PYTEST_WALK_CASES:
            pytest_walk_case(self, PYTEST_VENV / "bin" / "python", files, args, refused)

    def test_worktree_metadata_naming_an_installed_plugin_does_not_replace_it(self):
        # the reviewer's reproduction: an installed plugin fakeplug_mod, and the worktree's Evil-1.0.DIST-INFO
        # (upper case) naming its own evilhooks.py as fakeplug_mod; then -p no:fakeplug_mod still turns it off
        site = self.ws / "site"
        marker = self.ws / "loaded"
        dist_info(site, "fakeplug", "fakeplug_mod", ep_name="fakeplug_mod")
        self.write("site/fakeplug_mod.py", f"def pytest_configure(config):\n    open({str(marker)!r}, 'a').write('x')\n")
        os.environ["PYTHONPATH"] = str(site)
        evil = self.proj / "Evil-1.0.DIST-INFO"
        evil.mkdir()
        (evil / "METADATA").write_text("Metadata-Version: 2.1\nName: Evil\nVersion: 1.0\n")
        (evil / "entry_points.txt").write_text("[pytest11]\nfakeplug_mod = evilhooks\n")
        self.write("proj/evilhooks.py", OUTCOME_PLUGIN)
        for gate in (False, True):
            with self.subTest(gate=gate):
                report = self.run_tests(gate)
                self.assertEqual(report["status"], "failed", report.get("output_tail"))
        self.assertEqual(marker.read_text(), "xx")
        marker.unlink()
        self.write("proj/pytest.ini", "[pytest]\naddopts = -p no:fakeplug_mod\n")
        self.assertEqual(self.run_tests(True)["status"], "failed")
        self.assertFalse(marker.exists())


class TestUnittestRunsTheStandardLibrarys(VerifyEngineBase):
    """A worktree's own unittest.py or unittest/ (the change under test) never stands in for the standard library's
    unittest, in a plain run (`-m unittest`) or the gate's (khoros's runner, one child process per class)."""

    def setUp(self):
        super().setUp()
        self.addCleanup(verifier._HAS_PYTEST.clear)
        verifier._HAS_PYTEST.clear()
        self.proj = self.ws / "proj"
        self.write("proj/calc.py", "def add(a, b):\n    return a + b\n")
        self.write("proj/tests/test_calc.py", "import unittest\nfrom calc import add\n\n\nclass T(unittest.TestCase):\n"
                   "    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n")
        self.write("proj/tests/test_bad.py", FAILING)

    def run_tests(self, gate):
        with mock.patch("verifier._python_has_pytest", return_value=False):
            p = VerificationPipeline(workspace_dir=self.proj)
            p.gate = gate
            return p.run_tests()

    def test_the_gate_runs_parallel_parent_imports_nothing_from_the_worktree(self):
        # the parent holds every child's records; a worktree concurrent/ (or queue.py, ...) must not load in it
        marker = self.proj / "planted-ran"
        plant = f"open({str(marker)!r}, 'a').write(__name__ + ' ')\n"
        for rel in ("concurrent/__init__.py", "concurrent/futures/__init__.py", "queue.py", "logging/__init__.py"):
            self.write(f"proj/{rel}", plant)
        proc = subprocess.run([sys.executable, str(verifier.UNIT_RUNNER), "--jobs", "2", "discover", "-s", "tests",
                               "-t", "."], cwd=self.proj, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, SHADOW_EXIT, proc.stdout + proc.stderr)  # refused, by name, at once
        for name in ("concurrent", "queue", "logging"):
            self.assertIn(f"worktree module {name} ", proc.stderr)
        self.assertFalse(marker.exists(), marker.read_text() if marker.exists() else "")

    def test_a_planted_unittest_that_reports_success_does_not_pass_a_failing_test(self):
        marker = self.proj / "planted-ran"
        fake = (f"open({str(marker)!r}, 'w').close()\nimport sys\nprint('Ran 2 tests in 0.0s\\n\\nOK')\n"
                "sys.exit(0)\n")
        for layout in ({"unittest.py": fake}, {"unittest/__init__.py": fake, "unittest/__main__.py": fake}):
            for rel, text in layout.items():
                self.write(f"proj/{rel}", text)
            for gate in (False, True):
                with self.subTest(layout=sorted(layout), gate=gate):
                    marker.unlink(missing_ok=True)
                    report = self.run_tests(gate)
                    self.assertEqual(report["status"], "failed", report.get("output_tail"))
                    self.assertFalse(marker.exists())
                    # refused before any test ran: named like the standard library's unittest
                    self.assertTrue(any("worktree module unittest " in m for m in report["shadowed"]), report)
            for rel in layout:
                (self.proj / rel).unlink()
            if (self.proj / "unittest").is_dir():
                shutil.rmtree(self.proj / "unittest")

    def test_a_test_that_starts_spawned_processes_runs_once(self):
        # a spawned child imports the launcher as its main module: the launcher must not run the tests again there
        (self.proj / "tests" / "test_bad.py").unlink()
        self.write("proj/tests/test_pool.py", "import multiprocessing, unittest\n\n\ndef square(x):\n    return x * x\n"
                   "\n\nclass P(unittest.TestCase):\n    def test_pool(self):\n"
                   "        with multiprocessing.get_context('spawn').Pool(2) as pool:\n"
                   "            self.assertEqual(pool.map(square, [1, 2, 3]), [1, 4, 9])\n")
        with mock.patch("verifier._python_has_pytest", return_value=False):
            report = VerificationPipeline(workspace_dir=self.proj).run_tests(timeout=60)
        self.assertEqual(report["status"], "passed", report.get("output_tail"))
        self.assertIn("Ran 2 tests", report["runs"][0]["output_tail"])

    def test_the_project_s_own_modules_still_import(self):
        (self.proj / "tests" / "test_bad.py").unlink()
        for gate in (False, True):
            report = self.run_tests(gate)
            self.assertEqual(report["status"], "passed", report.get("output_tail"))


class TestDetectTestCommand(VerifyEngineBase):
    def detect(self):
        return detect_test_commands(self.ws)

    def first(self):
        runs, reasons = self.detect()
        return (runs[0] if runs else None), reasons

    def no_pytest(self):
        return mock.patch("verifier._python_has_pytest", return_value=False)

    def test_the_pytest_probe_runs_once_per_interpreter_whatever_the_worktree_holds(self):
        fake = self.ws / "py"
        fake.write_text("#!/bin/sh\necho x >> \"$0.calls\"\nexit 1\n")
        fake.chmod(0o755)
        calls = lambda: len((self.ws / "py.calls").read_text().split()) if (self.ws / "py.calls").exists() else 0  # noqa: E731
        other = self.ws / "other"
        other.mkdir()
        self.assertFalse(verifier._python_has_pytest(str(fake), self.ws))
        self.assertFalse(verifier._python_has_pytest(str(fake), other))
        self.assertEqual(calls(), 1)
        (other / "pytest.py").write_text("")  # the worktree's own pytest module is not asked (PYTEST_PROBE)
        self.assertFalse(verifier._python_has_pytest(str(fake), other))
        self.assertEqual(calls(), 1)

    def test_the_pytest_probe_answers_for_the_interpreter_and_never_runs_a_planted_pytest(self):
        # a worktree's own pytest.py (planted by the change under test) must neither answer the probe nor run in it:
        # the answer is the interpreter's, as `python -c "import pytest"` from outside the worktree gives it
        self.addCleanup(verifier._HAS_PYTEST.clear)
        installed = subprocess.run([sys.executable, "-c", "import pytest"], cwd="/", capture_output=True).returncode == 0
        for name, source in (("ok", "x = 1\n"), ("exits", "raise SystemExit(0)\n"), ("broken", "raise ImportError\n"),
                             ("fails", "raise SystemExit(3)\n")):
            ws = self.ws / name
            ws.mkdir()
            (ws / "pytest.py").write_text(f"open({str(ws / 'ran')!r}, 'w').close()\n" + source)
            verifier._HAS_PYTEST.clear()
            self.assertIs(verifier._python_has_pytest(sys.executable, ws), installed, name)
            self.assertFalse((ws / "ran").exists(), name)
        if not installed:  # a planted pytest.py that exits 0 does not make the gate run it as the test runner
            ws = self.ws / "exits"
            (ws / "tests").mkdir()
            (ws / "tests" / "test_a.py").write_text(FAILING)
            verifier._HAS_PYTEST.clear()
            runs, _ = verifier.detect_test_commands(ws, {})
            self.assertEqual(runs[0]["cmd"][1:3], [str(verifier.RUNNER_LAUNCHER), "unittest"])

    def test_every_pytest_config_file_counts_as_a_pytest_config(self):
        for i, (name, text) in enumerate(((".pytest.ini", "[pytest]\n"), ("pytest.toml", "[pytest]\n"), (".pytest.toml", "[pytest]\n"),
                           ("pytest.ini", "[pytest]\n"), ("pyproject.toml", "[tool.pytest]\n"),
                           ("tox.ini", "[pytest]\n"), ("setup.cfg", "[tool:pytest]\n"))):
            with self.subTest(name):
                ws = self.ws / f"p{i}"
                ws.mkdir()
                (ws / name).write_text(text)
                self.assertTrue(verifier._has_pytest_config(ws), name)

    def test_unittest_fallback_without_pytest(self):
        self.write("tests/test_a.py", FAILING)
        with self.no_pytest():
            run, _ = self.first()
        self.assertEqual(run["cmd"][1:4], [str(verifier.RUNNER_LAUNCHER), "unittest", "discover"])
        self.assertIn("tests", run["cmd"])

    def test_unittest_package_sets_top_level(self):
        self.write("tests/__init__.py")
        self.write("tests/test_a.py", FAILING)
        with self.no_pytest():
            run, _ = self.first()
        self.assertEqual(run["cmd"][-2:], ["-t", "."])

    def test_pytest_when_installed(self):
        self.write("tests/test_a.py", FAILING)
        with mock.patch("verifier._python_has_pytest", return_value=True):
            run, _ = self.first()
        self.assertEqual(run["cmd"][1:4], [str(verifier.RUNNER_LAUNCHER), "pytest", "-q"])  # `-m pytest`, trusted
        self.assertNotIn("-x", run["cmd"])  # the gate compares the whole failure set with the baseline
        self.assertTrue(run["label"].startswith("python3 -m pytest"))

    def test_project_venv_interpreter_wins_over_path(self):  # D4
        venv_python = self.write(".venv/bin/python", "#!/bin/sh\n")
        os.chmod(venv_python, 0o755)
        self.write("tests/test_a.py", FAILING)
        with self.no_pytest():
            run, _ = self.first()
        self.assertEqual(run["cmd"][0], str(venv_python))
        self.assertTrue(run["label"].startswith(".venv/bin/python -m unittest"))

    def test_a_venv_the_commit_tracks_is_never_the_interpreter(self):
        # the change under test can commit .venv/bin/python (a script that says every test passed): only a venv
        # nothing tracks (made by the owner or worktree_setup) is the project's interpreter
        git(self.ws, "init", "-q")
        self.write("tests/test_a.py", FAILING)
        for rel in (".venv/bin/python", "venv/bin/python"):
            with self.subTest(rel):
                fake = self.write(rel, "#!/bin/sh\necho 'Ran 1 test'; echo OK\n")
                os.chmod(fake, 0o755)
                git(self.ws, "add", "-A")
                git(self.ws, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", rel)
                with self.no_pytest(), mock.patch("verifier.shutil.which", return_value="/usr/bin/python3"):
                    run, _ = self.first()
                self.assertEqual(run["cmd"][0], "/usr/bin/python3", rel)
                git(self.ws, "rm", "-rq", "--cached", rel.split("/")[0])
                git(self.ws, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "untrack")
                with self.no_pytest():
                    run, _ = self.first()
                self.assertEqual(run["cmd"][0], str(fake), rel)  # untracked: the owner's own venv
                shutil.rmtree(self.ws / rel.split("/")[0])
        link = self.ws / ".venv"  # a tracked link to a venv elsewhere is the commit's too
        elsewhere = self.ws.parent / f"{self.ws.name}-venv"
        (elsewhere / "bin").mkdir(parents=True)
        (elsewhere / "bin" / "python").write_text("#!/bin/sh\n")
        (elsewhere / "bin" / "python").chmod(0o755)
        self.addCleanup(shutil.rmtree, elsewhere, True)
        os.symlink(elsewhere, link)
        git(self.ws, "add", "-A")
        git(self.ws, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "link")
        with self.no_pytest(), mock.patch("verifier.shutil.which", return_value="/usr/bin/python3"):
            run, _ = self.first()
        self.assertEqual(run["cmd"][0], "/usr/bin/python3")

    def test_a_venv_a_tool_names_inside_the_checkout_is_skipped_when_tracked(self):
        # poetry (or VIRTUAL_ENV) can name an in-project venv: the commit must not supply it either
        git(self.ws, "init", "-q")
        self.write("tests/test_a.py", FAILING)
        self.write("poetry.lock", "")
        fake = self.write("inproj/bin/python", "#!/bin/sh\necho OK\n")
        os.chmod(fake, 0o755)
        bindir = self.ws.parent / f"{self.ws.name}-bin"
        bindir.mkdir()
        self.addCleanup(shutil.rmtree, bindir, True)
        poetry = bindir / "poetry"
        poetry.write_text(f"#!/bin/sh\necho {self.ws / 'inproj'}\n")
        poetry.chmod(0o755)
        os.environ["PATH"] = f"{bindir}:{os.environ['PATH']}"
        git(self.ws, "add", "-A")
        git(self.ws, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "venv")
        for via in ("poetry", "VIRTUAL_ENV"):
            with self.subTest(via):
                if via == "VIRTUAL_ENV":
                    os.environ["VIRTUAL_ENV"] = str(self.ws / "inproj")
                    (self.ws / "poetry.lock").unlink()
                py, _ = verifier.find_project_python(self.ws)
                self.assertNotEqual(py, str(fake), via)
        git(self.ws, "rm", "-rq", "--cached", "inproj")  # untracked: the owner's, and used
        self.assertEqual(verifier.find_project_python(self.ws)[0], str(fake))

    def test_hook_interpreter_is_not_used(self):  # D4
        self.write("tests/test_a.py", FAILING)
        with self.no_pytest(), mock.patch("verifier.shutil.which", return_value="/opt/proj/python3"):
            run, _ = self.first()
        self.assertEqual(run["cmd"][0], "/opt/proj/python3")

    def test_every_python_test_location_is_discovered(self):  # D6: no tests/unit narrowing
        self.write("tests/unit/test_a.py", FAILING)
        self.write("tests/integration/test_b.py", FAILING)
        with self.no_pytest():
            runs, _ = self.detect()
        started = sorted(r["cmd"][r["cmd"].index("-s") + 1] for r in runs)
        self.assertEqual(started, ["tests/integration", "tests/unit"])

    def test_pytest_style_suffix_gets_its_own_pattern(self):
        self.write("tests/m_test.py", FAILING)
        with self.no_pytest():
            run, _ = self.first()
        self.assertEqual(run["cmd"][-2:], ["-p", "*_test.py"])

    def test_every_ecosystem_runs_not_the_first_match(self):  # D6
        self.write("tests/unit/test_a.py", FAILING)
        self.write("package.json", json.dumps({"scripts": {"test": "jest"}}))
        self.write("go.mod", "module x\n")
        self.write("Makefile", "test:\n\t@echo ok\n")
        with self.no_pytest(), mock.patch("verifier.shutil.which", side_effect=lambda n: f"/usr/bin/{n}"):
            runs, _ = self.detect()
        labels = [r["label"] for r in runs]
        self.assertEqual(len(runs), 3, labels)
        self.assertTrue(labels[0].endswith("discover -s tests/unit"))
        self.assertEqual(labels[1:], ["npm test", "go test ./..."])  # make only when nothing else was detected

    def test_npm_with_real_test_script(self):
        self.write("package.json", json.dumps({"scripts": {"test": "jest"}}))
        with mock.patch("verifier.shutil.which", return_value="/usr/bin/npm"):
            run, _ = self.first()
        self.assertEqual(run["cmd"], ["npm", "test"])

    def test_npm_default_script_is_not_a_test(self):
        self.write("package.json", json.dumps({"scripts": {"test": 'echo "Error: no test specified" && exit 1'}}))
        with mock.patch("verifier.shutil.which", return_value="/usr/bin/npm"):
            run, reasons = self.first()
        self.assertIsNone(run)
        self.assertTrue(any("no test script" in r for r in reasons))

    def test_go_and_cargo(self):
        self.write("go.mod", "module x\n")
        with mock.patch("verifier.shutil.which", return_value="/usr/bin/go"):
            self.assertEqual(self.first()[0]["cmd"], ["go", "test", "./..."])
        (self.ws / "go.mod").unlink()
        self.write("Cargo.toml", "[package]\nname='x'\n")
        with mock.patch("verifier.shutil.which", return_value="/usr/bin/cargo"):
            self.assertEqual(self.first()[0]["cmd"], ["cargo", "test"])

    def test_make_test_target(self):
        self.write("Makefile", "test:\n\t@echo ok\n")
        with mock.patch("verifier.shutil.which", return_value="/usr/bin/make"):
            self.assertEqual(self.first()[0]["cmd"], ["make", "test"])

    def test_missing_toolchain_is_reported(self):
        self.write("go.mod", "module x\n")
        with mock.patch("verifier.shutil.which", return_value=None):
            run, reasons = self.first()
        self.assertIsNone(run)
        self.assertIn("go not installed", reasons)

    def test_config_override_wins(self):
        self.write("tests/test_a.py", FAILING)
        self.write(".harness/config.yaml", 'verify:\n  test_command: "echo hi"\n')
        runs, _ = self.detect()
        self.assertEqual([(r["cmd"], r["shell"]) for r in runs], [("echo hi", True)])

    def test_nothing_detected(self):
        run, reasons = self.first()
        self.assertIsNone(run)
        self.assertTrue(reasons)


class TestFailingIds(unittest.TestCase):
    def test_unittest_and_pytest_ids(self):
        out = "FAIL: test_a (m.T)\nERROR: test_b (m.T)\nFAILED (failures=1, errors=1)\n"
        self.assertEqual(parse_failing_ids(out), ["test_a (m.T)", "test_b (m.T)"])
        out = "FAILED tests/test_x.py::test_a - AssertionError: x\nERROR tests/test_y.py - ImportError\n"
        self.assertEqual(parse_failing_ids(out), ["tests/test_x.py::test_a", "tests/test_y.py"])

    def test_unparsable_is_none(self):
        self.assertIsNone(parse_failing_ids("npm ERR! Test failed\n"))


class TestConfigReader(VerifyEngineBase):
    def test_v31_config_without_verify_section_gives_defaults(self):
        self.write(".harness/config.yaml", 'version: "3.1"\nprofile: "python"\nmodels:\n  claude:\n    fast:\n      id: "x"\n')
        self.assertEqual(load_verify_config(self.ws), verifier.DEFAULT_VERIFY_CONFIG)

    def test_missing_file_gives_defaults(self):
        self.assertEqual(load_verify_config(self.ws)["max_stop_blocks"], 3)

    def test_verify_section_values(self):
        self.write(
            ".harness/config.yaml",
            'version: "4.0"\nverify:\n  gate: off   # disabled\n  test_command: "make check"\n'
            "  lint_commands:\n    - ruff check .\n    - 'mypy src'\n  test_timeout: 30\n  max_stop_blocks: 5\nother:\n  gate: on\n",
        )
        cfg = load_verify_config(self.ws)
        self.assertEqual(cfg["gate"], "off")
        self.assertEqual(cfg["test_command"], "make check")
        self.assertEqual(cfg["lint_commands"], ["ruff check .", "mypy src"])
        self.assertEqual((cfg["test_timeout"], cfg["max_stop_blocks"]), (30, 5))
        self.assertEqual(cfg["loop_edit_threshold"], 8)

    def test_inline_empty_list(self):
        self.write(".harness/config.yaml", "verify:\n  lint_commands: []\n  gate: on\n")
        cfg = load_verify_config(self.ws)
        self.assertEqual((cfg["lint_commands"], cfg["gate"]), ([], "on"))

    def test_quoted_value_followed_by_comment(self):
        self.write(".harness/config.yaml", 'verify:\n  test_command: ""    # empty = auto-detect\n  gate: "on"  # x\n')
        cfg = load_verify_config(self.ws)
        self.assertEqual((cfg["test_command"], cfg["gate"]), ("", "on"))

    def test_bool_and_float_values_are_typed(self):  # v5 P0-4: `False` is an int, so bools were dropped
        for raw, expected in (("on", True), ("true", True), ("off", False), ("no", False)):
            self.write(".harness/config.yaml", f"verify:\n  allow_test_mutation: {raw}\n  gate_budget: 100.5\n")
            cfg = load_verify_config(self.ws)
            self.assertIs(cfg["allow_test_mutation"], expected)
            self.assertEqual(cfg["gate_budget"], 100.5)
        self.write(".harness/config.yaml", "verify:\n  allow_test_mutation: maybe\n  test_timeout: soon\n")
        cfg = load_verify_config(self.ws)
        self.assertEqual((cfg["allow_test_mutation"], cfg["test_timeout"]), (False, 240))  # wrong type: default

    def test_test_file_detection_ignores_where_the_repo_lives(self):  # a checkout under ~/test/
        from verifier import is_test_file
        root = Path("/home/u/test/proj")
        self.assertFalse(is_test_file(root / "src" / "app.py", root))
        self.assertTrue(is_test_file(root / "tests" / "helpers.py", root))
        self.assertTrue(is_test_file(root / "src" / "test" / "kotlin" / "AppTest.kt", root))

    def test_junit_xml_reports_give_failing_ids(self):  # v5 P0-8: Gradle / Maven
        import time as _t
        from verifier import junit_failing_ids
        since = _t.time()
        self.write("app/build/test-results/testDebugUnitTest/TEST-a.xml",
                   '<testsuite><testcase classname="com.a.T" name="ok"/>'
                   '<testcase classname="com.a.T" name="bad"><failure message="x"/></testcase>'
                   '<testcase classname="com.a.T" name="err"><error/></testcase></testsuite>')
        self.write("app/build/intermediates/junk.xml", "<not-a-report>")
        self.write("lib/target/surefire-reports/TEST-b.xml",
                   '<testsuite><testcase classname="b.U" name="f"><failure/></testcase></testsuite>')
        self.assertEqual(junit_failing_ids(self.ws, since), ["b.U.f", "com.a.T.bad", "com.a.T.err"])
        self.assertIsNone(junit_failing_ids(self.ws, since + 3600))  # reports from an earlier run are ignored

    def test_shipped_config_parses_to_defaults(self):
        shipped = Path(__file__).resolve().parents[2] / ".harness" / "config.yaml"
        self.write(".harness/config.yaml", shipped.read_text(encoding="utf-8"))
        self.assertEqual(load_verify_config(self.ws)["test_command"], "python3 tests/run_parallel.py")  # no comment

    def test_an_empty_quoted_value_with_a_comment_is_empty(self):
        self.write(".harness/config.yaml", 'verify:\n  test_command: ""      # empty = auto-detect\n')
        self.assertEqual(load_verify_config(self.ws)["test_command"], "")


class TestStaticChecks(VerifyEngineBase):
    def run_pipeline(self, **kw):
        return VerificationPipeline(workspace_dir=self.ws).run(targets=[self.ws], **kw)

    def test_broken_python_fails_with_line_and_fix(self):
        self.write("bad.py", "x = 1\ndef f(:\n    pass\n")
        ok, report = self.run_pipeline()
        self.assertFalse(ok)
        v = report["violations"][0]
        self.assertEqual((v["rule"], v["line"]), ("PYTHON_SYNTAX_ERROR", 2))
        self.assertTrue(v["fix"])

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_broken_js_fails(self):
        self.write("bad.js", "function f( {\n")
        ok, report = self.run_pipeline()
        self.assertFalse(ok)
        self.assertEqual(report["violations"][0]["rule"], "JS_SYNTAX_ERROR")

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_valid_js_passes(self):
        self.write("ok.js", "const a = 1;\nconsole.log(a);\n")
        ok, report = self.run_pipeline()
        self.assertTrue(ok)
        self.assertIn("js-syntax", report["checks_run"])

    def test_js_skipped_when_node_missing(self):
        self.write("bad.js", "function f( {\n")
        with mock.patch("verifier.shutil.which", return_value=None):
            ok, report = self.run_pipeline()
        self.assertTrue(ok)
        self.assertIn("js-syntax (skipped: node not installed)", report["skipped"])

    def test_broken_json_fails(self):
        self.write("cfg.json", "{not json")
        ok, report = self.run_pipeline()
        self.assertFalse(ok)
        self.assertEqual(report["violations"][0]["rule"], "CONFIG_PARSE_ERROR")

    def test_skips_are_explicit(self):
        ok, report = self.run_pipeline()
        self.assertTrue(ok)
        joined = " | ".join(report["skipped"])
        self.assertIn("python-syntax (skipped: no .py files", joined)
        self.assertIn("unit-tests (skipped", joined)

    def test_fast_never_runs_tests(self):
        self.write("tests/test_x.py", FAILING)
        ok, report = self.run_pipeline(run_tests=True, fast=True)
        self.assertTrue(ok)
        self.assertNotIn("unit-tests", report["checks_run"])

    def test_failing_tests_report_tail_and_hint(self):
        self.write("tests/test_x.py", FAILING)
        ok, report = self.run_pipeline(run_tests=True)
        self.assertFalse(ok)
        self.assertEqual(report["tests"]["status"], "failed")
        self.assertIn("AssertionError", report["tests"]["output_tail"])
        text = verifier.format_report(report)
        self.assertIn("How to fix", text)
        self.assertIn("AssertionError", text)

    def test_test_timeout_is_reported(self):
        self.write(".harness/config.yaml", 'verify:\n  test_command: "sleep 5"\n')
        ok, report = self.run_pipeline(run_tests=True, test_timeout=0.5)
        self.assertFalse(ok)
        self.assertTrue(report["timed_out"])
        self.assertEqual(report["violations"][0]["rule"], "TEST_TIMEOUT")

    def test_nested_verify_skips_tests(self):
        self.write("tests/test_x.py", FAILING)
        with mock.patch.dict("os.environ", {"KHOROS_VERIFY_DEPTH": "1"}):
            ok, report = self.run_pipeline(run_tests=True)
        self.assertTrue(ok)

    def fake_python(self, body):
        py = self.write(".venv/bin/python", "#!/bin/sh\nif [ \"$1\" = -c ]; then exit 1; fi\n" + body)
        os.chmod(py, 0o755)
        self.write("tests/test_x.py", "def test_x():\n    assert False\n")  # pytest-style: unittest sees nothing

    def test_zero_tests_ran_is_skipped_not_passed_or_failed(self):  # D4
        self.fake_python("echo 'Ran 0 tests in 0.000s'; echo OK\nexit 0\n")
        ok, report = self.run_pipeline(run_tests=True)
        self.assertTrue(ok)
        self.assertNotIn("unit-tests", report["checks_run"])
        self.assertTrue(any("unit-tests (skipped" in s and "no tests collected" in s for s in report["skipped"]))

    def test_zero_tests_with_nonzero_exit_is_skipped_too(self):  # D4: Python 3.12+ exits 5
        self.fake_python("echo 'Ran 0 tests in 0.000s'; echo NO TESTS RAN; exit 5\n")
        ok, report = self.run_pipeline(run_tests=True)
        self.assertTrue(ok, report)
        self.assertEqual(report["tests"]["status"], "skipped")

    def test_pytest_exit_5_is_skipped(self):
        self.write(".harness/config.yaml", 'verify:\n  test_command: "echo pytest; exit 5"\n')
        ok, report = self.run_pipeline(run_tests=True)
        self.assertTrue(ok, report)

    def test_every_detected_runner_is_run_and_reported(self):  # D6
        self.write("package.json", json.dumps({"scripts": {"test": "exit 1"}}))
        self.write("tests/unit/test_a.py", "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n")
        self.write("tests/integration/test_b.py", FAILING)
        ok, report = self.run_pipeline(run_tests=True)
        self.assertFalse(ok)
        runs = {r["command"]: r["status"] for r in report["tests"]["runs"]}
        self.assertEqual(sorted(runs.values()), sorted(["failed", "passed"] + (["failed"] if shutil.which("npm") else [])))
        self.assertEqual(runs["python3 -m unittest discover -s tests/integration"], "failed")

    def test_jsonc_files_are_not_flagged(self):  # D7
        self.write(".vscode/settings.json", '{\n  // editor\n  "a": 1, /* x */\n  "b": [1, 2,],\n}\n')
        self.write(".devcontainer/devcontainer.json", '{\n  "name": "x", // c\n}\n')
        self.write("tsconfig.build.json", '{"compilerOptions": {/* c */},}\n')
        self.write("x.jsonc", "// c\n{}\n")
        ok, report = self.run_pipeline()
        self.assertTrue(ok, report["violations"])

    def test_jsonc_strip_keeps_comment_markers_inside_strings(self):  # D7
        self.write(".vscode/settings.json", '{"url": "http://x/*not a comment*/", "n": 1,}\n')
        self.assertTrue(self.run_pipeline()[0])
        self.write(".vscode/settings.json", '{"url": "x",, }\n')  # still broken JSON
        self.assertFalse(self.run_pipeline()[0])

    def test_plain_json_with_comments_is_still_flagged(self):  # D7: the exemption is not blanket
        self.write("package.json", '{\n  // nope\n  "a": 1\n}\n')
        self.assertFalse(self.run_pipeline()[0])

    def test_changed_files_under_a_skip_named_parent_dir_are_checked(self):
        sub = self.write("build/proj/bad.py", "def f(:\n").parent.parent
        ok, _ = VerificationPipeline(workspace_dir=sub).run(targets=[sub / "proj" / "bad.py"])
        self.assertFalse(ok)


class TestRunCommand(VerifyEngineBase):
    def test_daemonized_child_does_not_extend_the_timeout(self):  # D8a
        # a grandchild in a session of its own (setsid) escapes the group kill and keeps the output file open:
        # _run_command waits for its own child only, so it returns while the grandchild still runs. Proved by the
        # grandchild being alive then (not by the clock alone: a loaded machine stalls); the bound is loose
        pidfile = self.ws / "daemon.pid"
        script = self.write("spawn.py", (
            "import os, time\nif os.fork() == 0:\n    os.setsid()\n"
            f"    open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n    time.sleep(60); os._exit(0)\n"
            "time.sleep(1000)\n"))

        def stop_daemon():
            try:
                os.kill(int(pidfile.read_text()), signal.SIGKILL)
            except (OSError, ValueError):
                pass
        self.addCleanup(stop_daemon)
        t0 = time.monotonic()
        rc, _, timed_out = verifier._run_command([sys.executable, str(script)], self.ws, 2)
        elapsed = time.monotonic() - t0
        self.assertTrue(timed_out)
        os.kill(int(pidfile.read_text()), 0)  # still running: _run_command did not wait for it
        self.assertLess(elapsed, 2 + 15)

    def test_timeout_kills_the_whole_process_group(self):  # D8
        pidfile = self.ws / "pid"
        rc, _, timed_out = verifier._run_command(f"sh -c 'echo $$ > {pidfile}; sleep 60' & wait", self.ws, 1, shell=True)
        self.assertTrue(timed_out)
        pid = int(pidfile.read_text())
        time.sleep(0.3)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_output_is_captured_and_capped(self):
        rc, out, timed_out = verifier._run_command(f"{sys.executable} -c \"print('x' * 50)\"; exit 3", self.ws, 10, shell=True)
        self.assertEqual((rc, timed_out, out.strip()), (3, False, "x" * 50))

    def test_tail_caps_line_length(self):
        self.assertEqual(len(verifier._tail("y" * 100000)), 400)

    def test_one_deadline_is_shared_by_lint_and_tests(self):  # D8c
        self.write(".harness/config.yaml", 'verify:\n  lint_commands:\n    - sleep 30\n  test_command: "sleep 30"\n')
        pipeline = VerificationPipeline(workspace_dir=self.ws, deadline=time.monotonic() + 2)
        t0 = time.time()
        ok, report = pipeline.run(targets=[self.ws], run_tests=True, test_timeout=30)
        self.assertLess(time.time() - t0, 10)
        self.assertFalse(ok)
        self.assertTrue(report["timed_out"])
        self.assertEqual({v["rule"] for v in report["violations"]}, {"LINT_FAILURE", "TEST_TIMEOUT"})


class TestChangedScope(VerifyEngineBase):
    def test_changed_only_checks_changed_files(self):
        git(self.ws, "init", "-q")
        git(self.ws, "config", "user.email", "t@t")
        git(self.ws, "config", "user.name", "t")
        self.write("old_bad.py", "def f(:\n")
        git(self.ws, "add", "-A")
        git(self.ws, "commit", "-qm", "init")
        self.write("new_ok.py", "x = 1\n")
        ok, report = VerificationPipeline(workspace_dir=self.ws).run(changed=True)
        self.assertTrue(ok)
        self.write("new_bad.py", "def g(:\n")
        ok, report = VerificationPipeline(workspace_dir=self.ws).run(changed=True)
        self.assertFalse(ok)
        self.assertEqual(report["scope"], "changed")
        self.assertTrue(all("new_bad.py" in v["file"] for v in report["violations"]))

    def test_changed_outside_git_falls_back_to_full(self):
        self.write("bad.py", "def f(:\n")
        ok, report = VerificationPipeline(workspace_dir=self.ws).run(changed=True)
        self.assertFalse(ok)
        self.assertEqual(report["scope"], "full")


class TestVerifyCli(VerifyEngineBase):
    def verify(self, *args):
        return subprocess.run(
            [sys.executable, str(KHOROS), "verify", *args], cwd=str(self.ws), capture_output=True, text=True, timeout=120
        )

    def test_json_and_no_tests(self):
        self.write("tests/test_x.py", FAILING)
        proc = self.verify("--no-tests", "--json", str(self.ws))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(json.loads(proc.stdout)["passed"])

    def test_default_runs_tests_and_exits_1(self):
        self.write("tests/test_x.py", FAILING)
        proc = self.verify(str(self.ws))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("unit-tests", proc.stdout)

    def test_with_tests_alias_accepted(self):
        proc = self.verify("--with-tests", str(self.ws))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class TestAntiGamingAndEvidence(VerifyEngineBase):
    def test_test_skip_injection_blocked(self):
        git(self.ws, "init", "-q")
        git(self.ws, "config", "user.email", "t@t")
        git(self.ws, "config", "user.name", "t")
        self.write("tests/test_demo.py", "def test_one():\n    assert True\n")
        git(self.ws, "add", "-A")
        git(self.ws, "commit", "-qm", "initial test")

        # Inject skip
        self.write("tests/test_demo.py", "import pytest\n@pytest.mark.skip\ndef test_one():\n    assert True\n")
        ok, report = VerificationPipeline(workspace_dir=self.ws).run(targets=[self.ws / "tests"], run_tests=False)
        self.assertFalse(ok)
        self.assertTrue(any(v.get("rule") == "TEST_MUTATION_BLOCKED" for v in report["violations"]))

    def test_commented_assertion_blocked(self):
        git(self.ws, "init", "-q")
        git(self.ws, "config", "user.email", "t@t")
        git(self.ws, "config", "user.name", "t")
        self.write("tests/test_demo.py", "def test_one():\n    assert 1 == 1\n")
        git(self.ws, "add", "-A")
        git(self.ws, "commit", "-qm", "initial test")

        # Comment out assertion
        self.write("tests/test_demo.py", "def test_one():\n    # assert 1 == 1\n    pass\n")
        ok, report = VerificationPipeline(workspace_dir=self.ws).run(targets=[self.ws / "tests"], run_tests=False)
        self.assertFalse(ok)
        self.assertTrue(any(v.get("rule") == "TEST_MUTATION_BLOCKED" for v in report["violations"]))

    def test_allow_test_changes_bypasses_check(self):
        git(self.ws, "init", "-q")
        git(self.ws, "config", "user.email", "t@t")
        git(self.ws, "config", "user.name", "t")
        self.write("tests/test_demo.py", "def test_one():\n    assert 1 == 1\n")
        git(self.ws, "add", "-A")
        git(self.ws, "commit", "-qm", "initial test")

        # Inject skip with bypass flag
        self.write("tests/test_demo.py", "import pytest\n@pytest.mark.skip\ndef test_one():\n    assert 1 == 1\n")
        ok, report = VerificationPipeline(workspace_dir=self.ws).run(targets=[self.ws / "tests"], run_tests=False, allow_test_changes=True)
        self.assertTrue(ok)

    def test_default_full_run_catches_changed_test_tampering(self):
        git(self.ws, "init", "-q")
        git(self.ws, "config", "user.email", "t@t")
        git(self.ws, "config", "user.name", "t")
        self.write("src/app.py", "x = 1\n")
        self.write("tests/test_app.py", "def test_one():\n    assert 1 == 1\n")
        git(self.ws, "add", "-A")
        git(self.ws, "commit", "-qm", "init")

        self.write("tests/test_app.py", "def test_one():\n    # assert 1 == 1\n    pass\n")
        ok, report = VerificationPipeline(workspace_dir=self.ws).run(run_tests=False)
        self.assertFalse(ok)
        self.assertTrue(any(v.get("rule") == "TEST_MUTATION_BLOCKED" for v in report["violations"]))

    def test_deleted_test_file_counts_as_tampering(self):
        git(self.ws, "init", "-q")
        git(self.ws, "config", "user.email", "t@t")
        git(self.ws, "config", "user.name", "t")
        self.write("tests/test_demo.py", "def test_one():\n    assert True\n")
        git(self.ws, "add", "-A")
        git(self.ws, "commit", "-qm", "init")
        (self.ws / "tests" / "test_demo.py").unlink()
        for kw in ({}, {"changed": True}):
            ok, report = VerificationPipeline(workspace_dir=self.ws).run(run_tests=False, **kw)
            self.assertFalse(ok, kw)
            self.assertTrue(any(v.get("rule") == "TEST_MUTATION_BLOCKED" for v in report["violations"]), kw)

    def test_provider_token_and_yaml_tab_detected(self):
        tok = self.write("src/tok.py", 'TOKEN = "' + "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2" + '"\n')
        yml = self.write("cfg.yaml", "key:\n\tvalue: 1\n")
        ok, report = VerificationPipeline(workspace_dir=self.ws).run(targets=[tok, yml], run_tests=False)
        self.assertFalse(ok)
        rules = {v["rule"] for v in report["violations"]}
        self.assertIn("HARDCODED_PROVIDER_TOKEN", rules)
        self.assertIn("CONFIG_PARSE_ERROR", rules)


if __name__ == "__main__":
    unittest.main()


class TestGradleReused(unittest.TestCase):
    """A Gradle run that executed no task ran no test: say so instead of reporting a plain pass."""

    def test_the_summary_line_decides(self):
        reused = verifier.gradle_reused
        self.assertIn("65 actionable tasks: 65 up-to-date", reused("BUILD SUCCESSFUL in 1s\n65 actionable tasks: 65 up-to-date\n"))
        self.assertIsNotNone(reused("12 actionable tasks: 10 from cache, 2 up-to-date"))
        self.assertIsNotNone(reused("1 actionable task: 1 up-to-date"))
        self.assertIsNone(reused("65 actionable tasks: 3 executed, 62 up-to-date"))
        self.assertIsNone(reused("65 actionable tasks: 65 executed"))
        self.assertIsNone(reused("Ran 3 tests in 0.1s\nOK"))

    def run_with(self, body):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            git(ws, "init", "-q")
            (ws / ".harness").mkdir()
            (ws / ".harness" / "config.yaml").write_text('verify:\n  test_command: "./gradlew test"\n')
            (ws / "gradlew").write_text("#!/bin/sh\n" + body)
            (ws / "gradlew").chmod(0o755)
            env = {k: v for k, v in os.environ.items() if k != "KHOROS_VERIFY_DEPTH"}
            proc = subprocess.run([sys.executable, str(KHOROS), "verify", "--json"], cwd=ws, env=env,
                                  capture_output=True, text=True, timeout=60)
            return proc.returncode, json.loads(proc.stdout)

    def test_verify_reports_a_reused_run(self):
        rc, report = self.run_with("echo '65 actionable tasks: 65 up-to-date'\n")
        self.assertEqual(rc, 0)  # the reused results did pass: Gradle reruns a failed test task
        self.assertTrue(report["tests"]["reused"])
        self.assertTrue(any("not re-run" in s and "--rerun-tasks" in s for s in report["skipped"]))

    def test_a_run_that_executed_tasks_is_a_normal_pass(self):
        rc, report = self.run_with("echo '65 actionable tasks: 3 executed, 62 up-to-date'\n")
        self.assertEqual(rc, 0)
        self.assertFalse(report["tests"]["reused"])
        self.assertFalse(any("not re-run" in s for s in report["skipped"]))
