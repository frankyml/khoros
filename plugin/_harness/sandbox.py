"""
The run engine's OS sandbox (RFC v6 §3.4), with bubblewrap: workers and the gate's test runs cannot write khoros's
state, the board, the config or the main checkout, whatever they run.

- An implementer (a worker) sees the file system read-only, but for the owner's home and the main checkout, which
  are empty read-only folders: shown again in them (read-only) are the main checkout's git folder (its objects are
  the task repository's alternate) and .harness/ (the board, for `khoros task show`), khoros's code, the Claude Code
  binary, its plugins and settings, and `engine.sandbox_readable` (toolchains under the home: a JDK, an SDK;
  `hidden_path_dirs` names the PATH folders it lacks). It writes only its task repository (engine.TaskRepo: the
  worktree and the git folder `gits/<id>` with its own objects and refs; that folder's config, info/ and alternates
  stay the engine's, read-only), a scratch folder of its own (a copy of Claude Code's config, and the state folder
  its own khoros commands write to) and, as throwaway copy-on-write views (Overlays), `engine.sandbox_writable`
  (build caches): the real folders are never written. The shared repository, its object
  store included, is read-only: the engine fetches the worker's branch from the task repository.
  Hidden (an empty read-only folder): khoros's state folder (but those), the real ~/.claude and ~/.claude.json,
  credential folders, and /run (/run/docker.sock is root on the machine for a member of the docker group; the
  system and session buses and the systemd user manager are ways out of any sandbox), but the file a linked
  /etc/resolv.conf points to.
  It gets a private /tmp, /dev and /proc and its own pid namespace: it cannot see or signal the engine or read its
  environment. Its environment is built by the engine (`worker_env`), not inherited.
- A gate test run sees the same home and checkout, writable only in the worktree it runs in, a fresh temp folder and
  its own views of `engine.sandbox_writable`: it never sees what a worker or another run wrote there.
- A read-only role (review, adjudication, define, advise, prototype) sees far less: the system's programs and
  libraries, a few files of /etc, an empty home, its own folder and scratch folder (Spec minimal).
- What the sandbox cannot show by itself is recorded: each attempt's spec goes beside its log, denials that reach
  the worker's tool results are counted from the stream (`denials`), and protected paths are compared before and
  after the phase (`snapshot`, `changes`), which also catches writes when the sandbox is off.
"""

import contextlib
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

# under $HOME: credentials and the owner's own agent config; hidden from workers and test runs
HIDDEN_HOME = (".ssh", ".gnupg", ".aws", ".azure", ".config/gcloud", ".config/gh", ".kube", ".docker", ".netrc",
               ".git-credentials", ".password-store", ".local/share/keyrings", ".pki", ".mozilla",
               ".config/google-chrome", ".config/chromium", ".claude", ".claude.json", ".gemini")
# shared scratch space, refused by name on any host (world-writable folders are refused by mode, _world_writable)
SHARED_SCRATCH = [Path("/tmp"), Path("/var/tmp"), Path("/dev/shm"), Path("/run/lock"), Path("/dev/mqueue")]
BASE_ENV = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TERM", "TZ", "LC_*")
WORKER_ENV = ("ANTHROPIC_*", "CLAUDE_CODE_OAUTH_TOKEN")  # API access by key or long-lived token, not the login
# the state folder's own bookkeeping, written by the engine or the owner during a phase: not protected content
STATE_SKIP = ("tasks", "gits", "worktrees", "runs", "build-slots", "replay", "events.jsonl", "engine.pid", "engine.lock",
              "dashboard.html", "dashboard-data.js", "limits.json", "blame-cache.json", "seen.json", "overlays")
DENIAL = re.compile(r"read-only file system|\berofs\b|permission denied|\beacces\b|operation not permitted|"
                    r"readonly database|does not write the board", re.IGNORECASE)
# what a read-only role (reviewer, adjudicator, define, advise, prototype) sees of the system: programs and libraries,
# and the few files under /etc that name resolution, TLS and user lookup read. Not the owner's home, not the project.
SYSTEM_DIRS = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/opt")
SYSTEM_ETC = ("resolv.conf", "hosts", "nsswitch.conf", "host.conf", "gai.conf", "passwd", "group", "localtime",
              "ld.so.cache", "ld.so.conf", "ld.so.conf.d", "ssl", "ca-certificates", "pki", "crypto-policies",
              "alternatives", "os-release", "mime.types")
CLAUDE_JSON_KEYS = ("hasCompletedOnboarding", "oauthAccount", "userID", "machineID", "installMethod",
                    "firstStartTime", "lastOnboardingVersion", "migrationVersion")

RUN = [Path("/run"), Path("/var/run")]  # the machine's control sockets (docker, containerd, podman, libvirt, D-Bus)
# under $HOME: where build daemons write how to reach them (the port and token of Kotlin's, Maven's (mvnd) and Bazel's,
# sbt's socket); Gradle's are in the daemon/ of each Gradle home (daemon_places)
DAEMONS_HOME = (".local/share/kotlin/daemon", ".kotlin/daemon", ".m2/mvnd/registry", ".cache/bazel/_bazel_*/*/server",
                ".sbt/*/server")

_PROBE: Dict[str, str] = {}


def probe() -> str:
    """"" when bubblewrap runs here, else why not (missing, or user namespaces disabled)."""
    if "why" in _PROBE:
        return _PROBE["why"]
    exe = shutil.which("bwrap")
    if not exe:
        why = "bubblewrap (bwrap) is not installed"
    else:
        try:
            p = subprocess.run([exe, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-pid",
                                "true"], capture_output=True, text=True, timeout=20)
            why = "" if p.returncode == 0 else f"bwrap does not run here: {(p.stderr or '').strip()[-200:]}"
        except (OSError, subprocess.SubprocessError) as e:
            why = f"bwrap does not run here: {e}"
    _PROBE["why"] = why
    return why


def mode(engine_cfg: Dict[str, Any]) -> Tuple[str, str]:
    """-> ("bwrap", ""), ("off", the warning to show on every start) or ("", why the run is refused)."""
    if str(engine_cfg.get("sandbox") or "bwrap").strip().lower() == "off":
        return "off", ("engine.sandbox is off: workers and gate test runs are NOT sandboxed; they can write the "
                       "board, the config, khoros's state and your files as you")
    why = probe()
    if why:
        return "", (f"{why}: the run engine does not start without its OS sandbox. Install bubblewrap, or set "
                    "`engine.sandbox: off` in the committed .harness/config.yaml (workers then write as you)")
    return "bwrap", ""


def _expand(paths: List[Any]) -> List[Path]:
    return [Path(os.path.expanduser(str(p))).resolve() for p in paths if str(p).strip()]


def _links(paths: List[Any]) -> List[Tuple[Path, Path]]:
    """(target, the path as configured) of each entry that is or goes through a link (~/tools/current -> jdk-17):
    shown at its own path as well, since JAVA_HOME and PATH name the link."""
    out = []
    for p in paths:
        if str(p).strip():
            named = Path(os.path.abspath(os.path.expanduser(str(p))))
            if named.resolve() != named:
                out.append((named.resolve(), named))
    return out


def _matches(name: str, patterns) -> bool:
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


def clean_env(source: Dict[str, str], keep: List[str], set_: Dict[str, str]) -> Dict[str, str]:
    """An environment built from names, not inherited: BASE_ENV and `keep` (names or globs) from `source`, then
    `set_`. CLAUDECODE, KHOROS_*, tokens and sockets of the engine's environment stay out unless named."""
    names = [*BASE_ENV, *keep]
    env = {k: v for k, v in source.items() if _matches(k, names) and not k.startswith("KHOROS_")}
    env.update(set_)
    return env


def private_daemons(env: Dict[str, str]) -> None:
    """Gradle finds its background daemon through a registry in its home. The owner's registry is hidden
    (_hide_daemons: that is what keeps a build in the sandbox); this one goes to the sandbox's private /tmp, also
    where the Gradle home is read-only: builds in one sandbox share a daemon, two sandboxes never do. A system
    property in GRADLE_OPTS wins over the project's gradle.properties."""
    env["GRADLE_OPTS"] = f"{env.get('GRADLE_OPTS', '')} -Dorg.gradle.daemon.registry.base=/tmp/khoros-gradle".strip()


def worker_env(source: Dict[str, str], pass_env: List[str], set_: Dict[str, str]) -> Dict[str, str]:
    env = clean_env(source, [*WORKER_ENV, *pass_env], set_)
    # no automatic gc or maintenance after a commit: it would pack refs into the read-only common folder
    env.update(GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0="gc.auto", GIT_CONFIG_VALUE_0="0",
               GIT_CONFIG_KEY_1="maintenance.auto", GIT_CONFIG_VALUE_1="false", DISABLE_AUTOUPDATER="1")
    return env


def remove_tree(top: Path) -> bool:
    """Delete a folder a sandbox wrote, whatever the modes in it (overlayfs keeps a mode-000 folder in its work
    folder, Go's module cache is read-only), never following a link. -> is it gone?"""
    for d, names, _ in os.walk(top):  # a folder's mode is changed before the walk enters it
        for name in names:
            p = os.path.join(d, name)
            try:
                mode = os.lstat(p).st_mode
                if stat.S_ISDIR(mode) and mode & 0o700 != 0o700:
                    os.chmod(p, 0o700)
            except OSError:
                pass
    shutil.rmtree(top, ignore_errors=True)
    return not os.path.lexists(top)


class Overlays:
    """The writable places of one sandbox that are not its own (engine.sandbox_writable: ~/.gradle, ~/.cache/uv):
    throwaway copy-on-write views, so that nothing a worker or a test run writes there reaches the real folder,
    another sandbox or the owner's builds. The real folder is the lower layer; what is written goes to a folder on
    disk (`<state>/overlays/<random>`: a Gradle cache in a tmpfs would fill the memory), deleted with the sandbox
    (discard). A lock on that folder, held as long as this process lives, tells one in use from one a dead engine
    left (sweep_overlays)."""

    def __init__(self, state: Path):
        base = Path(state) / "overlays"
        base.mkdir(parents=True, exist_ok=True)
        with _locked(base, fcntl.LOCK_SH):  # no sweep between the folder and its lock
            self.dir = Path(tempfile.mkdtemp(dir=str(base)))
            self.lock = os.open(str(self.dir), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            fcntl.flock(self.lock, fcntl.LOCK_EX)
        self.layers: List[Tuple[Path, Path]] = []  # (its folder: lower, upper, work, merged; the real folder)

    def folder(self, real: Path) -> Path:
        d = self.dir / str(len(self.layers))
        for name in ("lower", "upper", "work", "merged"):
            (d / name).mkdir(parents=True)
        self.layers.append((d, real))
        return d

    def copy(self, fd: int, real: Path) -> Path:
        """A listed file (not a folder): a private copy of what the descriptor names."""
        d = self.dir / f"file-{len(os.listdir(self.dir))}"
        d.mkdir()
        shutil.copyfile(f"/proc/self/fd/{fd}", d / real.name)
        shutil.copymode(f"/proc/self/fd/{fd}", d / real.name)
        return d / real.name

    def discard(self) -> None:
        if self.lock < 0:
            return
        remove_tree(self.dir)  # what stays (a process still ending in it) goes with the next sweep
        os.close(self.lock)
        self.lock = -1


@contextlib.contextmanager
def _locked(folder: Path, how: int):
    fd = os.open(str(folder), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, how)
        yield
    finally:
        os.close(fd)


def sweep_overlays(state: Path) -> int:
    """Delete the overlays whose process is gone (an engine or a `khoros land` that died). -> how many."""
    base, dead = Path(state) / "overlays", []
    if not base.is_dir():
        return 0
    with _locked(base, fcntl.LOCK_EX):
        for d in base.iterdir():
            try:
                fd = os.open(str(d), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            except OSError:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                dead.append((d, fd))
            except OSError:  # in use
                os.close(fd)
    for d, fd in dead:
        remove_tree(d)
        os.close(fd)
    return len(dead)


_OVERLAYS_WORK: set = set()  # the state folders where the probe passed


def overlay_problem(state: Path, engine_cfg: Dict[str, Any]) -> str:
    """Why engine.sandbox_writable cannot be shown as throwaway overlays here, or "": tried once per state folder
    with a folder of its own (a kernel, a file system or a bubblewrap older than 0.11 can lack them). The real
    folders are never mounted writable instead."""
    listed = [str(p) for p in engine_cfg.get("sandbox_writable") or [] if str(p).strip()]
    if not listed or str(state) in _OVERLAYS_WORK:
        return ""
    why = ""
    try:
        ov = Overlays(Path(state))
    except OSError as e:
        ov, why = None, str(e)
    if ov is not None:
        spec = Spec("probe", Path("/"))
        spec.overlays = ov
        try:
            real = ov.dir / "real"
            real.mkdir()
            (real / "kept").write_text("real")
            spec.pin(real, real, True)
            p = subprocess.run(spec.argv(["/bin/sh", "-c", 'echo written > "$0/kept" && cat "$0/kept"', str(real)]),
                               capture_output=True, text=True, timeout=20, pass_fds=spec.pass_fds())
            if p.returncode != 0 or p.stdout.strip() != "written":
                why = (p.stderr or "a write in it failed").strip()[-300:]
            elif (real / "kept").read_text() != "real":
                why = "a write in one reached the real folder"
        except (OSError, subprocess.SubprocessError, Refused) as e:
            why = str(e)
        finally:
            spec.discard()
    if why:
        return (f"engine.sandbox_writable ({', '.join(listed)}) needs throwaway overlay mounts, which do not work in "
                f"{state} ({why}): khoros never gives a sandbox the real folder to write. Use bubblewrap 0.11 or later "
                "on a kernel with overlayfs in user namespaces, or list the folders in engine.sandbox_readable "
                "(read-only) instead")
    _OVERLAYS_WORK.add(str(state))
    return ""


def run_shown(resolv: Path = Path("/etc/resolv.conf")) -> List[Tuple[Path, Path]]:
    """(source, destination) of what a sandbox still needs of /run: the file a linked /etc/resolv.conf points to
    (systemd-resolved, NetworkManager). No socket: without systemd-resolved's, nss-resolve says "unavailable" and
    name resolution goes on with /etc/hosts and resolv.conf's servers."""
    if not resolv.is_symlink():
        return []
    named = Path(os.path.normpath(resolv.parent / os.readlink(resolv)))
    return [(resolv.resolve(), named)] if _inside(named, RUN) else []


class Spec:
    """One sandbox: bwrap's arguments, built in the order bwrap applies them, and a record of what it allows."""

    def __init__(self, kind: str, cwd: Path, network: bool = True, minimal: bool = False):
        self.kind, self.cwd, self.network, self.minimal = kind, Path(cwd), network, minimal
        self.masked: List[Path] = []  # replaced by an empty read-only folder first (the owner's home, the checkout)
        self.readonly: List[Path] = []  # shown again (read-only) after /tmp and the masked folders are replaced
        self.hidden: List[Path] = []
        self.writable: List[Path] = []
        self.readonly_at: List[Tuple[Path, Path]] = []  # (source, destination): a configured link, at its own path
        self.writable_at: List[Tuple[Path, Path]] = []
        self.ro_over: List[Tuple[Path, Path]] = []  # (source, destination) read-only binds inside writable places
        # (open O_PATH descriptor, destination): what the allowlist shows, pinned when it was vetted (pin)
        self.ro_fd: List[Tuple[int, Path]] = []
        self.overlays: Optional[Overlays] = None  # the writable ones: throwaway copy-on-write views
        self.lower_fd: List[Tuple[int, Path]] = []  # (descriptor of the real folder, the overlay's lower folder)
        self.merged: List[Tuple[Path, Path]] = []  # (the overlay's view, destination)
        self.daemons: Dict[Path, bool] = {}  # an empty folder over each registry of the owner's build daemons -> writable

    def pin(self, src: Path, dst: Path, writable: bool, ident: Optional[Tuple[int, int]] = None) -> None:
        """Bind `src` at `dst` (`writable`: a throwaway overlay of it) through a descriptor opened now: a link put in its place after the vet (a landing
        that turns a listed folder into one) is not followed at bwrap's mount. Refused when what is at `src` is no
        longer what was vetted (another path, or `ident`: another file)."""
        try:
            flags = os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC
            fd = os.open(str(src), flags | (os.O_DIRECTORY if src.is_dir() and not src.is_symlink() else 0))
        except OSError:
            return  # gone: nothing to show (as --bind-try)
        try:
            st = os.fstat(fd)
            if os.readlink(f"/proc/self/fd/{fd}") != str(src) or (ident and (st.st_dev, st.st_ino) != ident):
                raise Refused(f"{src} changed after khoros checked it (a link or another file in its place)")
        except (OSError, Refused):
            os.close(fd)
            raise
        if not writable:
            self.ro_fd.append((fd, Path(dst)))
            return
        try:
            shown = next((v for v, d in self.merged if d == src), None)  # its own path came first: one view of it
            if shown is None and stat.S_ISDIR(st.st_mode):
                d = self.overlays.folder(src)
                self.lower_fd.append((fd, d / "lower"))
                shown, fd = d / "merged", -1
            elif shown is None:
                shown = self.overlays.copy(fd, src)
            self.merged.append((shown, Path(dst)))
        finally:
            if fd >= 0:
                os.close(fd)

    def pass_fds(self) -> Tuple[int, ...]:
        return tuple(fd for fd, _ in [*self.ro_fd, *self.lower_fd])

    def close(self) -> None:
        for fd in self.pass_fds():
            try:
                os.close(fd)
            except OSError:
                pass
        self.ro_fd, self.lower_fd = [], []

    def discard(self) -> None:
        """After the command ended: what it wrote in the overlays is deleted."""
        self.close()
        if self.overlays is not None:
            self.overlays.discard()

    def __del__(self):
        self.discard()

    def args(self) -> List[str]:
        """bwrap's arguments. --unshare-pid with --die-with-parent: the command runs in a PID namespace of its own,
        whose init bwrap kills when bwrap itself exits (the command ended, or a timeout killed its group), and the
        kernel then kills every process left in it: a daemon (setsid) the command leaves behind does not outlive
        it. Without --die-with-parent that init stays while such a process runs."""
        run: List[Path] = []
        if self.minimal:  # an empty root: the system's programs and libraries, a fresh empty home, nothing else
            a = []
            for d in SYSTEM_DIRS:
                p = Path(d)
                if p.is_symlink():
                    a += ["--symlink", os.readlink(p), d]
                elif p.is_dir():
                    a += ["--ro-bind", d, d]
            for name in SYSTEM_ETC:
                p = Path("/etc") / name
                if p.exists():  # a link (resolv.conf into /run) is bound as what it points to
                    a += ["--ro-bind", str(p.resolve()), str(p)]
            a += ["--dev", "/dev", "--proc", "/proc", "--unshare-pid", "--die-with-parent", "--unshare-ipc",
                  "--tmpfs", "/tmp", "--tmpfs", str(Path(os.path.expanduser("~")).resolve())]
        else:
            a = ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-pid", "--die-with-parent",
                 "--unshare-ipc", "--tmpfs", "/tmp"]
            # a read-only bind does not stop a connect(): the docker socket is root on the machine for its group
            run = [p for p in RUN if p.is_dir() and not p.is_symlink()]
            for p in run:
                a += ["--tmpfs", str(p)]
            for src, dst in run_shown():
                a += ["--ro-bind-try", str(src), str(dst)]
        if not self.network:
            a.append("--unshare-net")
        masked = [p for p in self.masked if p.is_dir()]  # nothing to hide where there is no folder
        for p in masked:
            a += ["--tmpfs", str(p)]
        for p in self.readonly:
            a += ["--ro-bind-try", str(p), str(p)]
        for src, dst in self.readonly_at:
            a += ["--ro-bind-try", str(src), str(dst)]
        for fd, dst in self.ro_fd:
            a += ["--ro-bind-fd", str(fd), str(dst)]
        hidden_dirs = []
        for p in self.hidden:
            if p.is_dir():
                a += ["--tmpfs", str(p)]
                hidden_dirs.append(p)
            elif p.exists():
                a += ["--ro-bind", "/dev/null", str(p)]
        for p in self.writable:
            a += ["--bind-try", str(p), str(p)]
        for src, dst in self.writable_at:
            a += ["--bind-try", str(src), str(dst)]
        for src, dst in self.merged:
            a += ["--bind", str(src), str(dst)]
        for dst in self.daemons:
            a += ["--tmpfs", str(dst)]
        for src, dst in self.ro_over:
            a += ["--ro-bind-try", str(src), str(dst)]
        for p in [*masked, *hidden_dirs, *run, *(d for d, own in self.daemons.items() if not own)]:  # after the binds inside them: their mount points exist now
            a += ["--remount-ro", str(p)]
        return a + ["--chdir", str(self.cwd)]

    def argv(self, cmd: List[str]) -> List[str]:
        """With overlays, two mount namespaces around the sandbox: bwrap mounts an overlay from paths, never from a
        descriptor, so the first one binds each real folder, through the descriptor that was vetted, at the
        overlay's lower folder, and the second one mounts the overlays from there."""
        bwrap = shutil.which("bwrap") or "bwrap"
        out = [bwrap, *self.args(), "--", *cmd]
        if self.lower_fd:
            around = [bwrap, "--dev-bind", "/", "/", "--die-with-parent"]
            mounts = [x for d, _ in self.overlays.layers for x in (
                "--overlay-src", str(d / "lower"), "--overlay", str(d / "upper"), str(d / "work"), str(d / "merged"))]
            binds = [x for fd, d in self.lower_fd for x in ("--ro-bind-fd", str(fd), str(d))]
            out = [*around, *binds, "--", *around, *mounts, "--", *out]
        return out

    def record(self, env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        return {"kind": self.kind, "tool": "bwrap", "cwd": str(self.cwd), "network": self.network,
                "file_system": "system dirs and its own folders only" if self.minimal else "read-only, some hidden",
                "writable": [str(p) for p in self.writable],
                "overlays": [str(d) for _, d in self.merged], "hidden": [str(p) for p in self.hidden if p.exists()],
                "daemon_registries": [str(p) for p in self.daemons],
                "masked": [str(p) for p in self.masked], "shown": [str(p) for p in self.readonly],
                "links": [f"{d} -> {s}" for s, d in [*self.readonly_at, *self.writable_at]],
                "readonly_inside": [str(d) for _, d in self.ro_over], "pid_namespace": True, "private_tmp": True,
                "env": sorted(env) if env is not None else None, "args": self.args()}


HIDDEN_WALK_DEPTH, HIDDEN_WALK_MAX = 5, 500  # docker keeps context TLS keys 4 levels down  # how far each hidden folder is searched for links out of it
# applications' own folders: large and deep (transcripts, caches, profiles), searched 2 levels down: a stowed login
# file (~/.claude/.credentials.json), a profile linked elsewhere (~/.mozilla/firefox/<x>.default -> /data/ff)
APP_HOME = (".claude", ".mozilla", ".config/google-chrome", ".config/chromium", ".gemini")


# caches and logs inside credential folders: many entries, no logins (docker's context metadata is small)
HIDDEN_WALK_PRUNE = {"cache", "caches", "logs", "log", "discovery", "http-cache", "cliextensions", "tmp"}


def _link_targets(folder: Path, depth_max: int = HIDDEN_WALK_DEPTH, notes: Optional[List[str]] = None,
                  depth_note: bool = True) -> List[Path]:
    """The resolved targets of the links inside a hidden folder (GNU stow's ~/.aws/credentials ->
    ~/dotfiles/aws/credentials, ~/.ssh/id -> /keys/id): visible there otherwise. Searched `depth_max` levels down
    and over at most HIDDEN_WALK_MAX entries, caches and logs skipped (HIDDEN_WALK_PRUNE); past the bound the
    search stops (the folder itself stays hidden) and `notes` says which links are not followed. In a cache or
    log folder (HIDDEN_WALK_PRUNE) the links in it and in its direct children are followed (AWS SSO's tokens in
    ~/.aws/sso/cache), after the rest of the folder and against a bound of their own (a big logs/ cannot use up
    the bound for its siblings); it is not searched deeper."""
    out: List[Path] = []
    seen = {False: 0, True: 0}  # entries counted: the main walk's, and the cache and log folders' (their own bound)
    deeper = False
    todo: List[Tuple[Path, int, Optional[int]]] = [(folder, 1, None)]  # (folder, its entries' level, levels left)
    pruned: List[Tuple[Path, int, Optional[int]]] = []  # cache and log folders: scanned after the rest
    while todo or pruned:
        d, level, left = todo.pop() if todo else pruned.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        top = d == folder  # its own entries: every link followed (cheap: no stat) before the bound applies
        budget = left is not None
        seen[budget] += len(entries)
        if seen[budget] > HIDDEN_WALK_MAX and not top:
            if notes is not None:
                notes.append(f"the hidden {folder} holds over {HIDDEN_WALK_MAX} entries"
                             f"{' in its cache and log folders' if budget else ''}: links in "
                             f"{'them' if budget else 'it'} past those are not followed (their targets are not "
                             f"hidden)")
            if not budget:
                return out
            pruned.clear()
            continue
        for e in entries:
            if e.is_symlink():
                t = Path(e.path).resolve()
                if t not in out and not _inside(t, [Path("/tmp")]):  # the sandbox's /tmp is its own
                    out.append(t)
            elif e.is_dir(follow_symlinks=False) and left != 0:
                nleft = left - 1 if left is not None else (1 if e.name in HIDDEN_WALK_PRUNE else None)
                if level < depth_max:
                    (pruned if nleft is not None else todo).append((Path(e.path), level + 1, nleft))
                else:
                    deeper = True
    if deeper and notes is not None and depth_note:  # (an application's folder: its depth limit is documented)
        notes.append(f"the hidden {folder} has folders deeper than {depth_max} levels: links in them are not "
                     f"followed (their targets are not hidden)")
    return out


def firefox_profiles(folder: Path) -> List[Path]:
    """Where Firefox's profiles.ini says its profiles are (Path=, absolute with IsRelative=0): a profile kept outside
    ~/.mozilla holds its logins and cookies."""
    import configparser

    ini = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        ini.read(folder / "profiles.ini", encoding="utf-8")
    except (OSError, configparser.Error, UnicodeDecodeError):
        return []
    out = []
    for name in ini.sections():
        path = ini[name].get("Path", "").strip()
        if path:
            rel = ini[name].get("IsRelative", "1").strip() != "0"
            p = (folder / path if rel else Path(path)).resolve()
            if p not in out:
                out.append(p)
    return out


def hidden_places(state: Path, home: Path, notes: Optional[List[str]] = None) -> List[Path]:
    """What an implementer and a gate run never see: the credential folders of the home, also where each really
    is (~/.ssh -> ~/dotfiles/ssh, ~/.aws -> /elsewhere/aws: visible there through the read-only root otherwise)
    and where each link inside one points (_link_targets: `notes` gets what it did not search), /run/user/<uid>
    and the state folder."""
    out: List[Path] = []
    for h in HIDDEN_HOME:
        p = home / h
        real = p.resolve()
        app = h in APP_HOME
        found = [p, real, *(_link_targets(real, 2 if app else HIDDEN_WALK_DEPTH, notes, depth_note=not app)
                            if real.is_dir() else [])]
        if h == ".mozilla":
            found += firefox_profiles(real / "firefox")
        for q in found:
            if q not in out:
                out.append(q)
    return [*out, Path(f"/run/user/{os.getuid()}"), Path(state)]


def _hide_common(spec: Spec, state: Path, home: Path) -> None:
    spec.hidden += hidden_places(state, home)


def common_git_dir(root: Path) -> Path:
    """The main checkout's git folder (a linked worktree's common one): its objects are a task repository's
    alternate, and a gate worktree's .git points into it."""
    dotgit = Path(root) / ".git"
    try:
        if dotgit.is_file():
            gitdir = dotgit.parent / dotgit.read_text().split("gitdir:", 1)[1].strip()  # relative: to .git's folder
            common = gitdir / "commondir"
            return (gitdir / common.read_text().strip()).resolve() if common.is_file() else gitdir.resolve()
    except (OSError, IndexError):
        pass
    return dotgit


def allowlist_problem(root: Path, state: Path, engine_cfg: Dict[str, Any]) -> str:
    """Why engine.sandbox_readable or sandbox_writable would undo the sandbox, or "": an entry that is the owner's
    home, the main checkout or the state folder, or a folder holding one (~/Projects shows the checkout's .env)."""
    home = Path(os.path.expanduser("~")).resolve()
    guarded = [("your home", home), ("the main checkout", Path(root).resolve()), ("the state folder", Path(state).resolve())]
    for key in ("sandbox_readable", "sandbox_writable"):
        for entry in engine_cfg.get(key) or []:
            if not str(entry).strip():
                continue
            named = Path(os.path.abspath(os.path.expanduser(str(entry))))
            for what, place in guarded:
                if _inside(place, [named, named.resolve()]):
                    return (f"engine.{key} lists {entry}, which holds {what} ({place}): the sandbox would show it "
                            f"to workers and gate runs; list the folders they need inside it instead")
    return ""


def alternates(objects: Path) -> List[Path]:
    """The object stores `objects` borrows from (objects/info/alternates, theirs too): a git command in the
    sandbox reads them, so a store under the masked home is shown again, read-only."""
    out: List[Path] = []
    todo = [Path(objects)]
    while todo and len(out) < 32:
        store = todo.pop()
        try:
            lines = (store / "info" / "alternates").read_text().splitlines()
        except OSError:
            continue
        for line in lines:
            if line.strip() and not line.startswith("#"):
                p = (store / line.strip()).resolve()  # a relative entry is relative to its own store
                if p not in out:
                    out.append(p)
                    todo.append(p)
    return out


class Refused(Exception):
    """A sandbox the engine will not build: an allowlist entry would show what the sandbox hides."""


def _link_hops(path: Path) -> List[Path]:
    """The links met while resolving `path`, each at its physical place (a link's own target followed, as the
    kernel does): a link in a place a sandboxed process writes can be pointed anywhere between two spawns."""
    hops: List[Path] = []
    cur, todo = Path("/"), list(Path(path).parts[1:])
    while todo and len(hops) < 40:
        c = todo.pop(0)
        if c in ("", "."):
            continue
        if c == "..":
            cur = cur.parent
            continue
        nxt = cur / c
        if nxt.is_symlink():
            hops.append(nxt)
            t = os.readlink(nxt)
            todo = [*Path(t).parts[1:], *todo] if os.path.isabs(t) else [*Path(t).parts, *todo]
            if os.path.isabs(t):
                cur = Path("/")
        else:
            cur = nxt
    return hops


def vet_allowlist(root: Path, state: Path, engine_cfg: Dict[str, Any], writable: List[Path],
                  vetted: Optional[List[Tuple[str, Path, Path, Tuple[int, int]]]] = None) -> str:
    """Why this spawn's sandbox would show what it hides, or "": checked each time a sandbox is built, as the
    entries are resolved then (a link retargeted since, a config that changed during the run). Refused: an entry
    that is or holds the home, the main checkout or the state folder (allowlist_problem); one whose target is,
    holds or is inside a hidden place (~/.ssh, the state folder); one whose path goes through a link that lives in
    a place a sandboxed process writes (`writable`: the spec's own, engine.sandbox_writable), or whose target is
    in such a place (it could be swapped for a link)."""
    problem = allowlist_problem(root, state, engine_cfg)
    if problem:
        return problem
    home = Path(os.path.expanduser("~")).resolve()
    try:
        hidden = [*hidden_places(Path(state).resolve(), home)]
    except Refused as e:
        return str(e)
    checkout, real = Path(root), Path(root).resolve()
    w_entries = engine_cfg.get("sandbox_writable") or []
    wplaces = [Path(p).resolve() for p in writable] + _expand(w_entries)
    for key in ("sandbox_readable", "sandbox_writable"):
        for entry in engine_cfg.get(key) or []:
            if not str(entry).strip():
                continue
            named = Path(os.path.abspath(os.path.expanduser(str(entry))))
            target = named.resolve()
            runtime = _gate_runtime([named, target], [checkout, real]) if key == "sandbox_writable" else ""
            if runtime:
                return (f"engine.{key} lists {entry}, {runtime}: the gate runs tests with it, so no sandboxed process "
                        "may write it; list another folder")
            if _inside(named, [checkout]) or _inside(named, [real]):
                own = real / named.relative_to(checkout if _inside(named, [checkout]) else real)
                if target != own:  # a tracked link (a landed commit) would show the checkout's .env
                    return (f"engine.{key} lists {entry}, inside the main checkout, which is or goes through a link "
                            f"(to {target}): list a real folder of the checkout")
            elif _inside(target, [real]):
                return f"engine.{key} lists {entry}, a link into the main checkout ({target}): list the folder itself"
            else:
                ww = _world_writable(named, key == "sandbox_writable") or _world_writable(
                    target, key == "sandbox_writable")
                if ww or _inside(named, SHARED_SCRATCH) or _inside(target, SHARED_SCRATCH):
                    return (f"engine.{key} lists {entry}, under {ww or 'shared scratch space'}: a world-writable "
                            f"(shared) folder any process, concurrent gate runs included, can write or rename in: "
                            f"list a folder of your own")
            for h in hidden:
                if _inside(target, [h]) or _inside(h, [target]) or _inside(named, [h]) or _inside(h, [named]):
                    return f"engine.{key} lists {entry}, which is, holds or is inside the hidden {h}"
            for hop in _link_hops(named):
                if _inside(hop.parent, wplaces):
                    return (f"engine.{key} lists {entry}, which goes through the link {hop} in a place sandboxed "
                            f"processes write (engine.sandbox_writable or their own folders): list its target")
            if key == "sandbox_readable" and _inside(target, wplaces) and target not in wplaces:
                return (f"engine.{key} lists {entry}, which is inside a place sandboxed processes write "
                        f"(engine.sandbox_writable): it could be swapped for a link; it is writable already")
            if vetted is not None:
                try:
                    st = os.stat(target)
                    vetted.append((key, named, target, (st.st_dev, st.st_ino)))
                except OSError:
                    pass  # not there: nothing to show
    return ""


GATE_RUNTIME_LINKS = (".venv", "venv", "node_modules")  # verifier.WORKTREE_LINKS that hold code a test run imports


def _gate_runtime(paths: List[Path], checkouts: List[Path]) -> str:
    """Why a folder holds code the gate's test runs import ("" when it does not): a Python virtual environment
    (pyvenv.cfg in it or a folder above it, or in a folder right below it), or the main checkout's .venv, venv or
    node_modules, which the gate links into its worktrees."""
    for p in paths:
        for d in (p, *p.parents):
            if (d / "pyvenv.cfg").is_file():
                return f"which is or is inside a Python virtual environment ({d})"
        try:
            below = [c for c in p.iterdir() if c.is_dir() and (c / "pyvenv.cfg").is_file()]
        except OSError:
            below = []
        if below:
            return f"which holds a Python virtual environment ({below[0]})"
        for c in checkouts:
            for name in GATE_RUNTIME_LINKS:
                if _inside(p, [c / name]):
                    return f"which is or is inside the main checkout's {name}, linked into the gate's worktrees"
    return ""


def _world_writable(path: Path, own_bind: bool) -> str:
    """The first folder on `path` (from /, the path itself included unless it is its own writable bind) that every
    user can write (o+w, sticky or not), or "": what is in it can be replaced under the sandbox."""
    parts = [Path(*path.parts[:i]) for i in range(1, len(path.parts) + 1)]
    for p in parts if not own_bind else parts[:-1]:
        try:
            st = os.lstat(p)
        except OSError:
            break  # the rest does not exist yet
        if stat.S_ISDIR(st.st_mode) and st.st_mode & stat.S_IWOTH:
            return str(p)
    return ""


def _show_allowlist(spec: Spec, root: Path, state: Path, engine_cfg: Dict[str, Any], own: List[Path]) -> None:
    """Vet the allowlist (vet_allowlist) and bind what it checked through descriptors (Spec.pin): a readable entry
    where the sandbox masks (the home, the checkout), /tmp or /run, a writable one anywhere, as a throwaway overlay;
    a link at its own path too."""
    vetted: List[Tuple[str, Path, Path, Tuple[int, int]]] = []
    problem = vet_allowlist(root, state, engine_cfg, own, vetted) or overlay_problem(Path(state), engine_cfg)
    if problem:
        raise Refused(problem)
    if any(key == "sandbox_writable" for key, *_ in vetted):
        try:
            spec.overlays = Overlays(Path(state))
        except OSError as e:
            raise Refused(f"no overlay for engine.sandbox_writable could be made in {state}: {e}")
    shown = [*spec.masked, Path("/tmp"), *RUN]
    for key, named, target, ident in vetted:
        writable = key == "sandbox_writable"
        for dst in dict.fromkeys([target, named]):
            if writable or _inside(dst, shown):
                try:
                    spec.pin(target, dst, writable, ident)
                except (OSError, Refused):
                    spec.discard()
                    raise
    try:
        _hide_daemons(spec, engine_cfg, [(target, dst, key == "sandbox_writable") for key, named, target, _ in vetted
                                         for dst in dict.fromkeys([target, named])])
    except Refused:
        spec.discard()
        raise


def gradle_homes(engine_cfg: Dict[str, Any]) -> Tuple[List[Path], List[Path]]:
    """-> (~/.gradle and $GRADLE_USER_HOME, the listed folders and their children that look like a Gradle home: one
    that only the owner's shell names)."""
    known = _expand(["~/.gradle", os.environ.get("GRADLE_USER_HOME") or ""])
    like: List[Path] = []
    for entry in _expand([*(engine_cfg.get("sandbox_readable") or []), *(engine_cfg.get("sandbox_writable") or [])]):
        try:
            for d in [entry, *(c for c in entry.iterdir() if c.is_dir())]:
                if d not in known and any((d / x).is_dir() for x in ("daemon", "wrapper/dists", "caches/journal-1")):
                    like.append(d.resolve())
        except OSError:  # a file, or not there
            continue
    return known, like


def _hide_daemons(spec: Spec, engine_cfg: Dict[str, Any], shown: List[Tuple[Path, Path, bool]]) -> None:
    """An empty folder over every registry of the owner's build daemons that the sandbox would see (in a listed folder,
    or outside the home): localhost is shared, so with a daemon's port and token a build runs in that daemon, out of
    the sandbox. In a writable view it is writable too: the sandbox's own daemons register there. shown: (the
    allowlist's target, where it is shown, writable)."""
    home = Path(os.path.expanduser("~")).resolve()
    known, like = gradle_homes(engine_cfg)
    data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    places = [*(d / "daemon" for d in [*known, *like]), data / "kotlin" / "daemon"]
    for pattern in DAEMONS_HOME:
        places += home.glob(pattern) if "*" in pattern else [home / pattern]
    for place in dict.fromkeys(p.resolve() for p in places):
        for target, dst, writable in shown:
            if _inside(target, [place]):
                if not target.is_dir():
                    raise Refused(f"the allowlist lists {dst}, a file of a build daemon's registry: a build could be "
                                  f"handed to that daemon, outside the sandbox")
                spec.daemons[dst] = writable
            elif _inside(place, [target]):
                if writable or place.is_dir():
                    spec.daemons[dst / place.relative_to(target)] = writable
                elif place.parent in known and place.parent.is_dir():
                    raise Refused(f"engine.sandbox_readable shows the Gradle home {place.parent}, which has no {place.name}/ "
                                  f"to hide: a daemon you start later would be reachable from the sandbox. `mkdir "
                                  f"{place}`, or list it in engine.sandbox_writable")
        if place.is_dir() and not _inside(place, [*spec.masked, Path("/tmp"), *RUN]):
            spec.daemons.setdefault(place, False)


def own_code() -> Path:
    """khoros's own code (plugin/): gate runs start its unit runner and its CLI from here."""
    return Path(__file__).resolve().parents[1]


def _mask_home(spec: Spec, root: Path, state: Path, home: Path, engine_cfg: Dict[str, Any],
               show: List[Path]) -> None:
    """An implementer or a gate test run runs the task's code: the owner's home and the main checkout (untracked
    files such as .env included) are empty read-only folders. Shown again, read-only: the main checkout's git
    folder and .harness/ (the board, for `khoros task show`), khoros's own code, `show`, and
    `engine.sandbox_readable` (toolchains under the home: ~/.local/share/jdk-17). Everything outside the home stays
    visible read-only, as before."""
    spec.masked += [home, Path(root)]
    common = common_git_dir(Path(root))
    stores = alternates(common / "objects")
    writable = [Path(state).resolve(), *_expand(engine_cfg.get("sandbox_writable") or [])]
    for store in stores:  # one a sandboxed process can write could be filled with anything, or point anywhere
        if _inside(store, writable):
            raise Refused(f"the main repository borrows objects from {store} (objects/info/alternates), in a place "
                          f"sandboxed processes write (engine.sandbox_writable or khoros's state)")
    for p in [common, *stores, Path(root) / ".harness", own_code(), *show]:
        if _inside(p, [*spec.masked, Path("/tmp"), *RUN]) and p not in spec.readonly:  # elsewhere it is visible as it is
            spec.readonly.append(p)


def _inside(p: Path, folders: List[Path]) -> bool:
    return any(p == f or f in p.parents for f in folders)


def hidden_path_dirs(path: str, engine_cfg: Dict[str, Any]) -> List[str]:
    """The PATH entries under the owner's home that an implementer and a gate test run do not see (not in
    engine.sandbox_readable or sandbox_writable): a tool there fails as "command not found" in a phase."""
    home = Path(os.path.expanduser("~")).resolve()
    entries = [*(engine_cfg.get("sandbox_readable") or []), *(engine_cfg.get("sandbox_writable") or [])]
    listed = [*_expand(entries), *(named for _, named in _links(entries))]
    out: List[str] = []
    for entry in (path or "").split(os.pathsep):
        if not entry.strip():
            continue
        p = Path(os.path.abspath(os.path.expanduser(entry)))
        if _inside(p, [home]) and not (_inside(p, listed) or _inside(p.resolve(), listed)) and str(p) not in out:
            out.append(str(p))
    return out


def worker_spec(root: Path, state: Path, wt: Path, gdir: Path, scratch: Path, claude_home: Path,
                settings: Path, slots: Path, engine_cfg: Dict[str, Any], program: str = "claude") -> Spec:
    """The worker writes its worktree, its own git folder (engine.TaskRepo: its objects and refs; its config,
    info/ and alternates stay the engine's) and its scratch folder. The shared repository, objects included, is
    read-only. Each writable folder is a mount point inside, so the worker cannot rename it and put another in
    its place."""
    # A real Claude Code call (haiku, -p, stream-json) answered in this sandbox on 2026-12-07 (home masked, the
    # binary through program_paths, the login copied into its CLAUDE_CONFIG_DIR): $0.004.
    home = Path(os.path.expanduser("~")).resolve()
    spec = Spec("worker", wt)
    plugins = home / ".claude" / "plugins"
    gdir = Path(gdir)
    _mask_home(spec, Path(root), state, home, engine_cfg, program_paths(program))
    _hide_common(spec, state, home)
    # its objects folder is a mount point of its own (it cannot be moved away and replaced by one with other
    # alternates); objects/info, with the alternate, is read-only
    spec.writable += [Path(wt), gdir, gdir / "objects", Path(scratch)]
    _show_allowlist(spec, root, state, engine_cfg, [Path(wt), gdir, Path(scratch)])
    spec.ro_over += [(gdir / "config", gdir / "config"), (gdir / "info", gdir / "info"),
                     (gdir / "objects" / "info", gdir / "objects" / "info"),
                     (settings, settings), (slots, slots), (plugins, plugins), (plugins, claude_home / "plugins"),
                     (claude_home / "settings.json", claude_home / "settings.json")]
    return spec


def program_paths(program: str) -> List[Path]:
    """What a program needs shown in a minimal sandbox: the file it is called by (a link such as ~/.local/bin/claude)
    and the folder of what it resolves to (Claude Code's versions folder; the fake worker's folder in tests)."""
    found = shutil.which(program) or program
    p = Path(os.path.abspath(found))
    real = p.resolve()
    out = [real.parent]
    if p != real:
        out.append(p)
    return out


def reviewer_spec(root: Path, state: Path, rdir: Path, scratch: Path, claude_home: Path, settings: Path,
                  engine_cfg: Dict[str, Any], program: str = "claude") -> Spec:
    """A read-only role (reviewer, adjudicator, define, advise, prototype) writes only its folder (its result file;
    a prototype's out/) and its scratch folder. It sees nothing else of the machine but the system's programs and
    libraries: not the owner's home, not the main checkout (untracked files such as .env included), not khoros's
    state, no task's worktree. The copy of the commit (tree/) and the context (context/) are read-only."""
    # A real Claude Code call (haiku, -p, stream-json) answered in this sandbox on 2026-12-07 with nothing more
    # opened: DNS through SYSTEM_ETC's resolv.conf/hosts/nsswitch, TLS through /etc/ssl and ca-certificates, the
    # login from the .credentials.json prepare_claude_home copies into its CLAUDE_CONFIG_DIR, the binary through
    # program_paths (the ~/.local/bin link and its versions folder).
    home = Path(os.path.expanduser("~")).resolve()
    spec = Spec("reviewer", rdir, minimal=True)
    plugins = home / ".claude" / "plugins"
    spec.writable += [Path(rdir), Path(scratch)]
    spec.ro_over += [(p, p) for p in program_paths(program)]
    spec.ro_over += [(Path(rdir) / "tree", Path(rdir) / "tree"), (Path(rdir) / "context", Path(rdir) / "context"),
                     (settings, settings), (plugins, plugins), (plugins, claude_home / "plugins"),
                     (claude_home / "settings.json", claude_home / "settings.json")]
    return spec


def gate_spec(root: Path, state: Path, cwd: Path, tmp: Path, engine_cfg: Dict[str, Any]) -> Spec:
    home = Path(os.path.expanduser("~")).resolve()
    net = str(engine_cfg.get("network") or "on").lower() != "off"
    spec = Spec("gate", cwd, network=net)
    _mask_home(spec, Path(root), state, home, engine_cfg, [])
    _hide_common(spec, state, home)
    if _inside(own_code(), spec.hidden):  # an installed plugin (~/.claude/plugins/cache): its runner and CLI
        spec.ro_over.append((own_code(), own_code()))
    spec.writable += [Path(cwd), Path(tmp)]
    _show_allowlist(spec, root, state, engine_cfg, [Path(cwd), Path(tmp)])
    dotgit = Path(cwd) / ".git"
    if dotgit.exists() and not dotgit.is_symlink():  # the worktree's link to its git folder: the engine's git uses it
        spec.ro_over.append((dotgit, dotgit))
    return spec


class Holder:
    """What a gate command's sandbox keeps until the command ended: its descriptors and its overlays, which go with
    it, so no gate command sees what another one or a worker wrote; nothing, for a refused one."""

    def __init__(self, spec: Optional[Spec] = None):
        self.spec = spec

    def pass_fds(self) -> Tuple[int, ...]:
        return self.spec.pass_fds() if self.spec else ()

    def close(self) -> None:
        if self.spec:
            self.spec.discard()


def gate_wrapper(root: Path, state: Path, engine_cfg: Dict[str, Any], tag: str) -> Callable:
    """verifier's command hook for the engine's gate: every test, lint and check command of a gate runs in
    `gate_spec`, with a clean environment (the command's own variables kept)."""
    keep = [*(str(x) for x in engine_cfg.get("pass_env") or []), "PYTHONDONTWRITEBYTECODE"]

    def wrap(cmd: Any, cwd: Path, shell: bool, env: Dict[str, str], tmp: Path, own: List[str],
             show: List[Tuple[Path, Path]] = ()):
        argv = ["/bin/sh", "-c", cmd] if shell else list(cmd)
        new = clean_env(env, keep, {k: env[k] for k in own if k in env})
        new.update(TMPDIR=str(tmp), KHOROS_VERIFY_DEPTH=env.get("KHOROS_VERIFY_DEPTH", "1"))
        private_daemons(new)
        if tag:
            new["KHOROS_ENGINE"] = tag
        spec = None
        try:
            spec = gate_spec(root, state, Path(cwd), Path(tmp), engine_cfg)
            for src, dst in show:  # the setup step's files (verify.setup_readable), pinned like the allowlist
                spec.pin(Path(src), Path(dst), False)
        except Refused as e:  # the command does not run: it fails with the reason, and the ledger says so
            from ledger import emit

            if spec is not None:
                spec.discard()
            emit(Path(root), "sandbox.refused", actor="khoros-engine", attrs={"kind": "gate", "reason": str(e)})
            return ["/bin/sh", "-c", 'echo "khoros: sandbox refused: $0" >&2; exit 126', str(e)], new, Holder()
        program = Path(argv[0]) if argv and os.path.isabs(str(argv[0])) else None
        if program is not None and _inside(program, [Path(root)]):  # verify.worktree_setup: the checkout's trusted
            spec.readonly.append(program)                           # copy, shown alone (read-only)
        return spec.argv(argv), new, Holder(spec)

    return wrap


def setup_note(root: Path, verify_cfg: Dict[str, Any]) -> str:
    """What `khoros run` and `khoros doctor` say when verify.worktree_setup reads the checkout ($KHOROS_SOURCE_ROOT,
    in the setting or in its script) but verify.setup_readable lists nothing: in the sandbox it would find nothing
    there. "" otherwise."""
    setup = str(verify_cfg.get("worktree_setup") or "").strip()
    if not setup or verify_cfg.get("setup_readable"):
        return ""
    text = setup
    first = setup.split()[0]
    if "/" in first:
        try:
            text += (Path(first) if os.path.isabs(first) else Path(root) / first).read_text(errors="replace")[:200_000]
        except OSError:
            pass
    if "KHOROS_SOURCE_ROOT" not in text:
        return ""
    return (f"verify.worktree_setup ({setup}) reads your checkout ($KHOROS_SOURCE_ROOT), which the run engine's "
            "sandbox hides: list the files it needs (local.properties) in verify.setup_readable")


def made_by_engine(task: Dict[str, Any]) -> bool:
    """Did a run engine's worker write this task's commits (the engine keeps its attempts on the task)?"""
    return isinstance((task.get("payload") or {}).get("engine"), dict)


@contextlib.contextmanager
def owner_run(root: Path, state: Path, engine_cfg: Dict[str, Any], worker_code: bool):
    """The owner's `khoros land`, `revert` and `gate-replay` run tests, checks and worktree_setup of commits a
    run engine's worker wrote: in the gate sandbox too, when bubblewrap works (`worker_code`: such a commit is
    involved). Yields the mode, "bwrap" or "" (unsandboxed: no worker code, or no usable bubblewrap)."""
    from verifier import _SANDBOX, set_command_sandbox

    if not worker_code or probe() or _SANDBOX["wrap"] is not None:
        yield ""
        return
    set_command_sandbox(gate_wrapper(Path(root), Path(state), engine_cfg, ""))
    try:
        yield "bwrap"
    finally:
        set_command_sandbox(None)


# --------------------------------------------------------------------------- Claude Code's config for a worker

def _write_new(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Create `path` (it must not exist; never through a link)."""
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def _read_owner(path: Path) -> Optional[bytes]:
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        return f.read(4_000_000) if os.fstat(f.fileno()).st_mode & 0o170000 == 0o100000 else None


def prepare_claude_home(home: Path) -> None:
    """The worker's CLAUDE_CONFIG_DIR, made fresh for each attempt (whatever the last worker left there, links
    included, is removed first, without following anything): the owner's settings.json (read-only inside), a copy
    of the login, and the few account fields of ~/.claude.json Claude Code needs to start. The owner's projects,
    history and other sessions are not in it. Nothing is written back: a login the worker refreshed stays in its
    copy (`login_problem` keeps a phase from starting on a login that would expire during it)."""
    real = Path(os.path.expanduser("~")) / ".claude"
    if os.path.islink(home) or os.path.isfile(home):
        os.unlink(home)
    shutil.rmtree(home, ignore_errors=True)
    home.mkdir(parents=True)
    (home / "plugins").mkdir()
    settings = _read_owner(real / "settings.json")
    _write_new(home / "settings.json", settings if settings is not None else b"{}\n")
    login = _read_owner(real / ".credentials.json")
    if login is not None:
        _write_new(home / ".credentials.json", login)
    try:
        data = json.loads(_read_owner(Path(os.path.expanduser("~")) / ".claude.json") or b"{}")
    except ValueError:
        data = {}
    keep = {k: data[k] for k in CLAUDE_JSON_KEYS if isinstance(data, dict) and k in data}
    keep["autoUpdates"] = False
    _write_new(home / ".claude.json", json.dumps(keep).encode())


def drop_login(claude_home: Path) -> bool:
    """Delete the login copy of a phase that ended, never following a link the worker left. -> was there one?"""
    return remove_beneath(Path(claude_home).parent, f"{Path(claude_home).name}/.credentials.json")


def drop_logins(runs: Path) -> int:
    """Delete the login copies left under runs/ (an engine that died during a phase, or an older Khoros, which kept
    them): no phase runs when this is called. -> how many."""
    found = [p for deep in ("*/workers/*", "*/workers/*/*")
             for p in Path(runs).glob(f"{deep}/scratch/claude/.credentials.json")]
    return sum(remove_beneath(Path(runs), str(p.relative_to(runs))) for p in found)


def login_problem(window_s: float, env: Dict[str, str], now: Optional[float] = None) -> str:
    """Why a worker cannot start a phase on the owner's Claude login: it expires within `window_s` seconds (the
    worker would refresh it in its own copy, which can invalidate the owner's). "" when it is valid long enough,
    or the worker authenticates otherwise (CLAUDE_CODE_OAUTH_TOKEN, ANTHROPIC_API_KEY), or there is no login file."""
    if env.get("CLAUDE_CODE_OAUTH_TOKEN") or env.get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN"):
        return ""
    raw = _read_owner(Path(os.path.expanduser("~")) / ".claude" / ".credentials.json")
    if raw is None:
        return ""
    try:
        exp = float(json.loads(raw)["claudeAiOauth"]["expiresAt"]) / 1000
    except (ValueError, KeyError, TypeError):
        return ""
    now = time.time() if now is None else now
    if exp - now >= window_s:
        return ""
    return ("the Claude login expires at " + time.strftime("%H:%M", time.localtime(exp)) + ", before a worker's phase "
            "could end: use Claude Code once (it refreshes the login), or set CLAUDE_CODE_OAUTH_TOKEN (`claude "
            "setup-token`) in the engine's environment; the run goes on by itself after that")


def read_beneath(base: Path, rel: str, limit: int = 4_000_000) -> bytes:
    """A regular file under `base`, opened without following a link in any part of `rel` (the worker owns
    everything under its worktree): no reading through it into the owner's files, no blocking on a FIFO."""
    parts = [x for x in Path(rel).parts if x not in ("", ".")]
    fd = _parent_beneath(base, parts[:-1], create=False)
    try:
        ffd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    finally:
        os.close(fd)
    with os.fdopen(ffd, "rb") as f:
        if os.fstat(f.fileno()).st_mode & 0o170000 != 0o100000:
            raise OSError(f"{rel} is not a regular file")
        return f.read(limit)


def _parent_beneath(base: Path, parts: List[str], create: bool) -> int:
    """A descriptor of the folder `parts` under `base`, each component opened without following a link (and made
    when `create`). The caller closes it."""
    fd = os.open(str(base), os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts:
            if part == "..":
                raise OSError(f"'..' in a path beneath {base}")
            try:
                nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o755, dir_fd=fd)
                nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nfd
    except BaseException:
        os.close(fd)
        raise
    return fd


def write_beneath(base: Path, rel: str, data: bytes) -> None:
    """Write a file under `base` (a worktree whose content a worker chose) without following a link in any part of
    `rel`: a folder or the file replaced by a link refuses the write (OSError) instead of writing where it points.
    Missing folders are made."""
    parts = [x for x in Path(rel).parts if x not in ("", ".")]
    if not parts or Path(rel).is_absolute():
        raise OSError(f"not a path beneath {base}: {rel}")
    fd = _parent_beneath(base, parts[:-1], create=True)
    try:
        ffd = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644,
                      dir_fd=fd)
    finally:
        os.close(fd)
    with os.fdopen(ffd, "wb") as f:
        if os.fstat(f.fileno()).st_mode & 0o170000 != 0o100000:
            raise OSError(f"{rel} is not a regular file")
        f.write(data)


def remove_beneath(base: Path, rel: str) -> bool:
    """Remove a file under `base` without following a link in its path. -> whether it was removed."""
    parts = [x for x in Path(rel).parts if x not in ("", ".")]
    if not parts:
        return False
    try:
        fd = _parent_beneath(base, parts[:-1], create=False)
    except OSError:
        return False
    try:
        os.unlink(parts[-1], dir_fd=fd)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


# --------------------------------------------------------------------------- what the sandbox cannot show itself

def _digest(p: Path) -> str:
    try:
        st = p.stat()
        if st.st_size > 1_000_000:
            return f"{st.st_size}:{st.st_mtime_ns}"
        return hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    except OSError:
        return "?"


def snapshot(root: Path, state: Path) -> Dict[str, Any]:
    """Protected paths, before or after a phase: .harness/ (but the board, whose writes the engine's event record
    covers), the shared repository's git config, HEAD, packed-refs, hooks, info/, object store and linked worktrees'
    git folders, khoros's state files (but its bookkeeping, STATE_SKIP) and the main checkout's `git status`."""
    files: Dict[str, str] = {}
    root, state = Path(root), Path(state)
    harness = root / ".harness"
    if harness.is_dir():
        for p in harness.rglob("*"):
            if p.is_file() and not p.name.startswith("blackboard.db"):
                files[str(p)] = _digest(p)
    common = root / ".git"
    for p in [common / "config", common / "packed-refs", common / "HEAD",
              *(sorted(q for d in ("hooks", "info") if (common / d).is_dir() for q in (common / d).rglob("*")))]:
        if p.is_file():
            files[str(p)] = _digest(p)
    # the object store and the linked worktrees' git folders: by size, time and inode (too many to hash); new
    # objects and new worktrees are khoros's own landings and gate runs
    for d in ("objects", "worktrees"):
        if (common / d).is_dir():
            for p in (common / d).rglob("*"):
                if p.is_file() and not p.name.endswith(".lock"):
                    st = p.stat()
                    files[str(p)] = f"{st.st_size}:{st.st_mtime_ns}:{st.st_ino}"
    if state.is_dir():
        for p in state.rglob("*"):
            rel = p.relative_to(state).parts
            if p.is_file() and rel[0] not in STATE_SKIP and not p.name.endswith(".tmp"):
                files[str(p)] = _digest(p)
    st = subprocess.run(["git", "status", "--porcelain=v1", "--untracked-files=all"], cwd=str(root),
                        capture_output=True, text=True, timeout=120)
    return {"files": files, "status": sorted(st.stdout.splitlines()) if st.returncode == 0 else None,
            "new_ok": [str(state / "results"), str(common / "objects"), str(common / "worktrees")],
            "gone_ok": [str(common / "worktrees")]}


def changes(before: Dict[str, Any], after: Dict[str, Any]) -> List[str]:
    """What changed in protected paths between two snapshots. New cache files under results/ are the engine's
    own gate runs (each is checked against its hash on the board when read); new objects and worktree folders its
    landings and gate runs; a worktree folder that goes is a gate run's that ended."""
    out = []
    b, a = before["files"], after["files"]
    under = lambda p, roots: any(p.startswith(r + os.sep) for r in roots)  # noqa: E731
    for p in sorted(set(b) | set(a)):
        if p not in a:
            if not under(p, before["gone_ok"]):
                out.append(f"deleted {p}")
        elif p not in b:
            if not under(p, before["new_ok"]):
                out.append(f"created {p}")
        elif a[p] != b[p]:
            out.append(f"modified {p}")
    if before["status"] is not None and after["status"] is not None and before["status"] != after["status"]:
        gone = [l for l in before["status"] if l not in after["status"]]
        new = [l for l in after["status"] if l not in before["status"]]
        out += [f"main checkout: {l.strip()}" for l in new] + [f"main checkout, no longer: {l.strip()}" for l in gone]
    return out


def denials(text: str) -> List[str]:
    """Lines of a tool result that show a denied write or read."""
    return [l.strip()[:240] for l in str(text).splitlines() if DENIAL.search(l)]
