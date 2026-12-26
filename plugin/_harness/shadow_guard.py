"""
A test run's refusal of worktree modules that stand in for modules from elsewhere (stdlib only, no khoros imports:
the launchers load it before the worktree is on sys.path).

khoros's launchers (runner_launcher.py, unit_runner.py) import the test runner with the worktree off sys.path, then
put the worktree first, as `python -m <runner>` does. Code they trust can still import a module late: stock pytest
imports `packaging` for `minversion` and `required_plugins`, an installed plugin its dependency in pytest_configure
(execnet, coverage), the standard library its own modules on demand. A worktree module or package of the same name,
in a folder the run puts on sys.path, would be imported instead and could choose the verdict. So before the worktree
goes on the path, the launcher compares:

  - the top-level names trusted code may import late: the standard library (sys.stdlib_module_names, the built-in
    modules), and for pytest the runner's own (pytest, _pytest) and what pytest and the plugins it loaded install
    and declare as dependencies (Requires-Dist, recursively): the import closure. Only names there count, so a
    sloppy wheel's tests/ or the project's own non-editable install (pip install ., tox) is no shadow unless a
    plugin depends on it. Where each lives: a listing of every folder on the interpreter's sys.path, and
    setuptools' editable finders;
  - the importable top-level entries of every folder the run will put on the path (the worktree, unittest's top
    folder, pytest's `pythonpath` and the folders of its test files that are not packages): X.py, X.pyc,
    X.<abi>.so/.pyd, __pycache__/X.<tag>.pyc, X/ with an __init__, a link of any kind. A folder without __init__ is a
    namespace portion: a regular module or package found later on the path wins over it, so it counts only against
    an installed namespace package, which it would join first.

A collision refuses the run: one "khoros: harness tampering: worktree module X shadows ..." line per name on stderr,
exit status EXIT, before any test runs; khoros records it as harness tampering. Not a collision: a name whose other
copy is the project's own (a folder inside the worktree, or inside the checkout the worktree belongs to: an editable
install's .pth line to its source; never a site-packages or dist-packages folder, wherever it is: a venv inside the
checkout holds installed packages, not the project's code), and names trusted code never imports (ALLOWED:
tests, docs, ...). The message names the distribution that installs the module and the remedy: rename the worktree
module, or, for the project's own stale install, reinstall it editable.

Cost (median of 15, this repository): about 5 ms with system Python 3.14 and one plugin, about 16 ms with a venv
holding pytest 9.2 (most of it reading the closure's metadata: RECORD files where wheels have no top_level.txt);
git is asked for the project's checkout only on a collision.
"""

import os
import sys

EXIT = 86
MARK = "khoros: harness tampering: "
# never imported by trusted code: the standard library's own tests and jokes, and the top-level folders sloppy wheels
# install (a project's tests/ beside them is no shadow)
ALLOWED = frozenset({"test", "tests", "docs", "doc", "examples", "scripts", "benchmarks", "this", "antigravity",
                     "__main__", "__pycache__"})
_SUFFIXES = (".py", ".pyc", ".pyw", ".so", ".pyd")


def _module_name(filename):
    """X.py, X.pyc, X.cpython-314-x86_64-linux-gnu.so -> X; anything else -> None."""
    low = filename.lower()
    if not low.endswith(_SUFFIXES):
        return None
    name = filename.split(".", 1)[0]
    return name if name.isidentifier() else None


def _has_init(folder):
    try:
        return any(n.split(".", 1)[0] == "__init__" and n.lower().endswith(_SUFFIXES) for n in os.listdir(folder))
    except OSError:
        return False


def importable(folder):
    """{name: kind} of what `import <name>` could find in `folder`: "module", "package", "namespace" or "link"."""
    out = {}
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return out
    for e in entries:
        name = e.name
        if name == "__pycache__":
            try:
                for pyc in os.listdir(e.path):
                    n = _module_name(pyc)
                    if n:
                        out.setdefault(n, "module")
            except OSError:
                pass
            continue
        try:
            is_dir = e.is_dir()
            is_link = e.is_symlink()
        except OSError:
            continue
        if is_dir:
            if name.isidentifier():
                out[name] = "link" if is_link else ("package" if _has_init(e.path) else out.get(name, "namespace"))
        elif is_link and name.isidentifier() and not os.path.exists(e.path):
            out[name] = "link"  # dangling: it could point anywhere by the time it is imported
        else:
            n = _module_name(name)
            if n:
                out[n] = "link" if is_link else "module"
    return out


def _inside(path, roots):
    real = os.path.realpath(path)
    return any(real == r or real.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


def _site_dir(path):
    """Is `path` (or what it resolves to) a site-packages or dist-packages folder, or inside one? What is installed
    there is never the project's own source, even in a venv inside the checkout (uv, in-project venvs)."""
    marks = {"site-packages", "dist-packages"}
    return any(marks & set(p.replace("\\", "/").split("/")) for p in (os.path.abspath(path), os.path.realpath(path)))


def _project_roots(root):
    """The worktree and the checkout it belongs to (git's common folder's parent), resolved."""
    roots = [os.path.realpath(root)]
    try:
        import subprocess

        common = subprocess.run(["git", "-C", root, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                capture_output=True, text=True, timeout=10).stdout.strip()
        if common and os.path.basename(common.rstrip("/")) == ".git":
            roots.append(os.path.realpath(os.path.dirname(common.rstrip("/"))))
    except Exception:  # noqa: BLE001 - no git: the worktree alone
        pass
    return roots


def _norm(name):
    """A distribution name as PEP 503 compares them (runs of -_. as one "_", as importlib.metadata writes it)."""
    out, sep = [], False
    for ch in str(name).strip().lower():
        if ch in "-_.":
            sep = True
            continue
        if sep and out:
            out.append("_")
        sep = False
        out.append(ch)
    return "".join(out)


def _requirement_name(req):
    """'pluggy (>=1.5) ; python_version >= "3"' -> 'pluggy'."""
    name = []
    for ch in str(req).strip():
        if ch.isalnum() or ch in "-_.":
            name.append(ch)
        else:
            break
    return "".join(name)


def _dist_import_names(dist):
    """The top-level import names a distribution installs: top_level.txt, else its RECORD."""
    try:
        text = dist.read_text("top_level.txt")
    except Exception:  # noqa: BLE001
        text = None
    if text:
        return {n.strip().split("/")[0] for n in text.splitlines() if n.strip().split("/")[0].isidentifier()}
    names = set()
    try:
        files = dist.files or []
    except Exception:  # noqa: BLE001
        files = []
    for f in files:
        parts = getattr(f, "parts", None) or str(f).replace("\\", "/").split("/")
        first = parts[0]
        if first in ("..", "__pycache__") or first.endswith((".dist-info", ".egg-info", ".data")):
            continue
        name = first if len(parts) > 1 else _module_name(first)
        if name and name.isidentifier():
            names.add(name)
    return names


def closure(dists):
    """{import name: distribution} of the named distributions and what they declare (Requires-Dist, recursively,
    whatever the markers say: only installed ones are found): what trusted code (the runner, its plugins) may
    import late. From the interpreter's metadata (sys.path holds no worktree when this runs)."""
    if not dists:
        return {}
    try:
        from importlib.metadata import distributions
    except ImportError:
        return {}
    index = {}
    for d in distributions():
        try:
            key = _norm(getattr(d, "_normalized_name", None) or d.metadata["Name"] or "")
        except Exception:  # noqa: BLE001 - unreadable metadata: not a dependency anyone can use
            continue
        if key:
            index.setdefault(key, d)
    out, todo, seen = {}, [_norm(n) for n in dists], set()
    while todo:
        key = todo.pop()
        if key in seen or key not in index:
            continue
        seen.add(key)
        d = index[key]
        try:
            label = d.metadata["Name"] or key
        except Exception:  # noqa: BLE001
            label = key
        for name in _dist_import_names(d):
            out.setdefault(name, label)
        try:
            todo += [_norm(_requirement_name(r)) for r in (d.requires or []) if _requirement_name(r)]
        except Exception:  # noqa: BLE001
            pass
    return out


def _editable_mappings(trusted_paths):
    """{import name: [source folders]} of setuptools' editable finders (__editable___*_finder.py) on the path."""
    import ast

    out = {}
    for p in trusted_paths:
        try:
            names = [n for n in os.listdir(p) if n.startswith("__editable__") and n.endswith("_finder.py")]
        except OSError:
            continue
        for n in names:
            try:
                text = open(os.path.join(p, n), encoding="utf-8").read()
            except (OSError, UnicodeDecodeError):
                continue
            i = text.find("MAPPING")
            j = text.find("{", i) if i >= 0 else -1
            k = text.find("}", j) if j >= 0 else -1
            try:
                mapping = ast.literal_eval(text[j:k + 1]) if k > j >= 0 else {}
            except (ValueError, SyntaxError):
                mapping = {}
            for name, path in (mapping.items() if isinstance(mapping, dict) else ()):
                out.setdefault(str(name), []).append(str(path))
    return out


def _project_name(root):
    """The project's distribution name from its pyproject.toml or setup.cfg (for the message only)."""
    import configparser

    try:
        import tomllib

        with open(os.path.join(root, "pyproject.toml"), "rb") as f:
            name = (tomllib.load(f).get("project") or {}).get("name")
        if name:
            return _norm(name)
    except Exception:  # noqa: BLE001
        pass
    parser = configparser.RawConfigParser()
    try:
        parser.read(os.path.join(root, "setup.cfg"), encoding="utf-8")
        return _norm(parser.get("metadata", "name", fallback=""))
    except (configparser.Error, OSError, UnicodeDecodeError):
        return ""


def collisions(trusted_paths, run_dirs, root, dists=(), names=()):
    """-> one message per worktree name that would stand in for a module trusted code may import late: the
    standard library, `names` (the runner's own) and what the distributions `dists` (the runner, its plugins)
    install and depend on, recursively. `trusted_paths`: the interpreter's sys.path without the worktree;
    `run_dirs`: the folders the run puts on the path."""
    stdlib = set(sys.builtin_module_names) | set(getattr(sys, "stdlib_module_names", ()))
    trusted = closure(dists)
    for n in names:
        trusted.setdefault(n, None)
    elsewhere = {}  # name -> [(folder, kind)]
    for p in trusted_paths:
        if not p or not os.path.isdir(p):
            continue
        for name, kind in importable(p).items():
            if name in trusted or name in stdlib:
                elsewhere.setdefault(name, []).append((p, kind))
    found = {}  # name -> (run folder, kind)
    for d in run_dirs:
        for name, kind in importable(d).items():
            if name in ALLOWED or (name not in trusted and name not in stdlib):
                continue
            if kind == "namespace" and (name in stdlib or any(k != "namespace" for _, k in elsewhere.get(name, ()))):
                continue  # a regular module or package elsewhere wins over a namespace portion
            found.setdefault(name, (d, kind))
    if not found:
        return []
    roots = _project_roots(root)
    editable = None
    project = None
    out = []
    for name, (d, kind) in sorted(found.items()):
        others = [p for p, _ in elsewhere.get(name, ())]
        if name not in stdlib:
            if editable is None:
                editable = _editable_mappings(trusted_paths)
            places = others + editable.get(name, [])
            if places and all(_inside(p, roots) and not _site_dir(p) for p in places):
                continue  # the project's own source, installed in development mode (a .pth line, an editable finder)
        rel = os.path.relpath(os.path.join(d, name), root)
        dist = trusted.get(name)
        if name in stdlib:
            source, remedy = "the standard library", "rename the worktree module"
        else:
            source = f"{others[0] if others else 'an installed package'}, installed by {dist or 'the test runner'}"
            if project is None:
                project = _project_name(root)
            if dist and project and _norm(dist) == project:
                remedy = ("it is the project's own non-editable install, which trusted code depends on: reinstall it "
                          "editable (pip install -e .) or remove it")
            else:
                remedy = "rename the worktree module"
        out.append(f"worktree module {name} ({rel}, {kind}) shadows {name} from {source}, which the test runner "
                   f"may import after the worktree is on the path: {remedy}")
    return out


def refuse(messages):
    """Say why the run is refused and exit EXIT."""
    for m in messages:
        sys.stderr.write(MARK + m + "\n")
    sys.stderr.flush()
    raise SystemExit(EXIT)


def check(trusted_paths, run_dirs, root, dists=(), names=()):
    """Refuse the run (exit EXIT) on a collision; else return."""
    found = collisions(trusted_paths, run_dirs, root, dists, names)
    if found:
        refuse(found)


# --------------------------------------------------------------------------- the folders a run puts on the path

def unittest_dirs(args, cwd):
    """`[discover] [-s START] [-t TOP] ...` -> the top folder unittest inserts on the path (TOP, else START)."""
    start = top = None
    for i, a in enumerate(args):
        nxt = args[i + 1] if i + 1 < len(args) else None
        if a in ("-s", "--start-directory"):
            start = nxt
        elif a in ("-t", "--top-level-directory"):
            top = nxt
        elif a.startswith("--start-directory="):
            start = a.split("=", 1)[1]
        elif a.startswith("--top-level-directory="):
            top = a.split("=", 1)[1]
    if args[:1] == ["discover"] and start is None and top is None and len(args) > 1 and not args[1].startswith("-"):
        start = args[1]  # discover START [PATTERN [TOP]]
        top = args[3] if len(args) > 3 and not args[3].startswith("-") else None
    folder = top or start
    return [os.path.abspath(os.path.join(cwd, folder))] if folder else []


WALK_LIMIT = 5000  # folders: past that, the run is refused rather than half checked
NORECURSE_DEFAULT = ("*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules", "venv", "{arch}")  # pytest's
PYTHON_FILES_DEFAULT = ("test_*.py", "*_test.py")
_CONFIG_FILES = (("pytest.ini", "ini", "pytest", True), (".pytest.ini", "ini", "pytest", True),
                 ("pytest.toml", "toml", "pytest", True), (".pytest.toml", "toml", "pytest", True),
                 ("pyproject.toml", "pyproject", None, False), ("tox.ini", "ini", "pytest", False),
                 ("setup.cfg", "ini", "tool:pytest", False))  # pytest's order; True: the file is config whatever


def _load_config(path, kind, section, always):
    """-> pytest's settings in one config file, or None when it holds none (and is not a pytest-only file)."""
    if kind == "ini":
        import configparser

        parser = configparser.RawConfigParser()
        try:
            parser.read(path, encoding="utf-8")
        except (configparser.Error, OSError, UnicodeDecodeError):
            return {} if always else None
        if not parser.has_section(section):
            return {} if always else None
        return dict(parser.items(section))
    try:
        import tomllib
    except ImportError:  # Python < 3.11: pytest reads TOML with tomli; khoros cannot here
        return {} if always else None
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, ValueError):
        return {} if always else None
    if kind == "pyproject":
        tool = data.get("tool", {}).get("pytest")
        if not isinstance(tool, dict):
            return None
        return tool["ini_options"] if isinstance(tool.get("ini_options"), dict) else tool
    table = data.get("pytest")
    return table if isinstance(table, dict) else {}


def _own_setup(positional, cwd):
    """pytest's rootdir, config folder and settings found from the arguments, as _pytest.config.findpaths does (for
    a pytest whose own cannot be called): the arguments' common folder and its parents, each config file in turn."""
    dirs = []
    for a in positional:
        p = os.path.abspath(os.path.join(cwd, a.split("::", 1)[0]))
        if os.path.exists(p):
            dirs.append(p if os.path.isdir(p) else os.path.dirname(p))
    ancestor = os.path.commonpath(dirs) if dirs else cwd
    base = ancestor
    while True:
        for name, kind, section, always in _CONFIG_FILES:
            path = os.path.join(base, name)
            if os.path.isfile(path):
                cfg = _load_config(path, kind, section, always)
                if cfg is not None:
                    return base, base, cfg
        parent = os.path.dirname(base)
        if parent == base:
            return ancestor, None, {}
        base = parent


def _setup(positional, cwd):
    """-> (rootdir, the config file's folder or None, settings), from pytest itself when it can say."""
    try:
        from pathlib import Path

        from _pytest.config.findpaths import determine_setup

        found = determine_setup(inifile=None, override_ini=None, args=list(positional), rootdir_cmd_arg=None,
                                invocation_dir=Path(cwd))
        rootdir, inipath, inicfg = found[0], found[1], found[2]
        cfg = {str(k): getattr(v, "value", v) for k, v in dict(inicfg or {}).items()}
        return str(rootdir), (str(Path(inipath).parent) if inipath else None), cfg
    except Exception:  # noqa: BLE001 - no pytest, or another version's signature: khoros's reading of the rules
        return _own_setup(positional, cwd)


def _values(value):
    """An ini setting as pytest's "args"/"paths" types read it: a TOML list, or a string split as a shell would."""
    import shlex

    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    try:
        return shlex.split(str(value or ""))
    except ValueError:
        return str(value or "").split()


def _norecurse(name, path, patterns):
    from fnmatch import fnmatch

    return any(fnmatch(path if ("/" in pat or os.sep in pat) else name, pat) for pat in patterns)


def _in_venv(path):
    try:
        from _pytest.main import _in_venv as pytest_in_venv
        from pathlib import Path

        return bool(pytest_in_venv(Path(path)))
    except Exception:  # noqa: BLE001 - pytest's rule (pytest 8+): pyvenv.cfg, or a conda environment
        return os.path.isfile(os.path.join(path, "pyvenv.cfg")) or \
            os.path.isfile(os.path.join(path, "conda-meta", "history"))


def _basedir(folder):
    """The folder pytest's prepend import mode puts on sys.path for a module in `folder`: the first one up that is
    not a package."""
    base = folder
    while os.path.isfile(os.path.join(base, "__init__.py")) and os.path.dirname(base) != base:
        base = os.path.dirname(base)
    return base


def pytest_dirs(args, cwd):
    """The folders a pytest run in `cwd` with `args` puts on sys.path that are known before it starts: `pythonpath`
    from the config file pytest finds from the arguments (relative to that file), and the first non-package folder
    above each test file (python_files) and conftest.py it would collect, following its rules: the given folders
    (or testpaths, dot folders too), not recursing into norecursedirs (pytest's default unless the config sets it),
    __pycache__ or a venv. More than WALK_LIMIT folders: the run is refused."""
    from fnmatch import fnmatch
    import glob

    positional = [a for a in args if a and not a.startswith("-")]
    rootdir, inidir, cfg = _setup(positional, cwd)
    out = [os.path.abspath(os.path.join(inidir or rootdir, p)) for p in _values(cfg.get("pythonpath"))]
    norecurse = _values(cfg["norecursedirs"]) if "norecursedirs" in cfg else list(NORECURSE_DEFAULT)
    patterns = _values(cfg["python_files"]) if "python_files" in cfg else list(PYTHON_FILES_DEFAULT)
    targets = [os.path.abspath(os.path.join(cwd, a.split("::", 1)[0])) for a in positional]
    if not targets:
        testpaths = _values(cfg.get("testpaths"))
        if testpaths and os.path.realpath(cwd) == os.path.realpath(rootdir):
            targets = [m for t in testpaths for m in sorted(glob.glob(os.path.join(rootdir, t), recursive=True))]
        targets = targets or [os.path.abspath(cwd)]

    def add(folder):
        base = _basedir(folder)
        if base not in out:
            out.append(base)

    seen = 0
    for target in targets:
        top = target if os.path.isdir(target) else os.path.dirname(target)
        if not os.path.isdir(top):
            continue
        up = top  # conftest.py files from the rootdir down to the target are loaded too
        while _inside(up, [os.path.realpath(rootdir)]) and up != os.path.dirname(up):
            if os.path.isfile(os.path.join(up, "conftest.py")):
                add(up)
            if os.path.abspath(up) == os.path.abspath(rootdir):
                break
            up = os.path.dirname(up)
        if not os.path.isdir(target):
            add(top)
            continue
        for folder, dirs, files in os.walk(top):
            seen += 1
            if seen > WALK_LIMIT:
                refuse([f"the test folders hold more than {WALK_LIMIT} folders, more than khoros checks before a "
                        "run for modules that would stand in for ones the test runner imports: narrow them with "
                        "testpaths or norecursedirs in the pytest config, or pass the folders to test"])
            dirs[:] = [d for d in dirs if d != "__pycache__" and not _norecurse(d, os.path.join(folder, d), norecurse)
                       and not _in_venv(os.path.join(folder, d))]
            if any(f == "conftest.py" or any(fnmatch(f, pat) for pat in patterns) for f in files):
                add(folder)
    return out
