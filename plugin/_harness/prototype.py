"""
Prototype stage (RFC v6 §3.8; P5), stdlib only: the code checks around the prototype phase of a brief and the
owner's commands on its versions (`khoros prototype ...`).

- Trigger: a DRAFT task of a define batch gets a prototype when define asks for one (`"prototype": "ux"`, the
  "uncertain" label of the RFC), or its scope matches `prototype.triggers` (UI paths); the owner sets or waives one
  with `khoros prototype set`. Kinds: ux (clickable static HTML), api (an OpenAPI document with example responses:
  the mock is static), data (a schema with sample data and queries), spike (a feasibility note). No build step:
  a version is static files, never run by khoros or its worker.
- A version is written by a worker in a read-only copy of the base commit (the reviewer's sandbox; only out/ and
  its result file are writable). scan() holds each folder to the rules before it is kept: allowed file types, no
  link, dotfile or special file, size caps, the kind's entry file; a ux version carries its screen inventory
  (parse_inventory). Round 1 offers 2-3 variants with distinct content; a revision round one version.
- Versions live in git, never on a branch: each is a tree under `refs/khoros/prototypes/<task>` (store), with a
  manifest.json (content hash = the tree id, parent, kind, round, cost). Append-only (read-tree --prefix refuses
  an existing version) and moved by compare-and-swap. Nothing merges this ref: prototype code never reaches the
  base branch through this path, and promoted() refuses a task commit that copies a prototype file.
- The owner views versions only through khoros: `serve` (khoros's own static server, in bubblewrap, seeing only
  the versions, on 127.0.0.1, every response with a CSP that blocks outside connections) or `export` (a zip with
  the same policy in each HTML file and a README saying what it is). Worker text on a khoros page is escaped.
- Choosing is the owner's: it writes the screen inventory into the task; the implementer must name a test the gate
  saw fail then pass for each screen (inventory_problem). After a triggered task lands, the project's screenshot
  command (`prototype.screenshot_command`) runs in the gate sandbox; the first accepted shot of a screen is its
  baseline, later ones are marked same or changed by hash (never pixel-diffed against the HTML prototype).
"""

import fnmatch
import hashlib
import html
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import time
import unicodedata
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

KINDS = ("ux", "api", "data", "spike")
ENTRY = {"ux": ("index.html",), "api": ("openapi.json", "openapi.yaml", "openapi.yml"), "data": ("schema.sql",),
         "spike": ("notes.md",)}
EXTENSIONS = (".html", ".htm", ".css", ".js", ".mjs", ".json", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp",
              ".ico", ".woff", ".woff2", ".md", ".txt", ".yaml", ".yml", ".sql", ".csv")
LIMITS = {"files": 200, "file_bytes": 2 << 20, "total_bytes": 8 << 20, "concept": 500, "screens": 40, "items": 40,
          "item": 300, "feedback": 4000}
FIRST_ROUND = (2, 3)  # variants of the first round (RFC §3.8: 2-3 deliberately different concepts)
INVENTORY_FIELDS = ("texts", "components", "states", "navigation")
SCREEN_ID = re.compile(r"S-\d{1,3}")
VERSION = re.compile(r"v\d{1,4}")
REF = "refs/khoros/prototypes/"
MIN_PROMOTED = 256  # bytes: a smaller identical file (an empty stylesheet) proves no copying
SAFE_GIT = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0")
# served versions and exported HTML: no connection beyond the version's own files, no form posted anywhere. A served
# version lives on its own origin (its own port) and is framed only by khoros's index (csp_version); the index
# itself runs no script and is framed by nothing (CSP_INDEX).
CSP_SERVE = ("default-src 'self' 'unsafe-inline' data: blob:; connect-src 'self'; form-action 'none'; "
             "base-uri 'none'")
CSP_EXPORT = "default-src 'self' 'unsafe-inline' data: blob:; connect-src 'none'; form-action 'none'; base-uri 'none'"
CSP_INDEX = ("default-src 'none'; style-src 'self'; frame-src {frames}; frame-ancestors 'none'; base-uri 'none'; "
             "form-action 'none'")
# an iframe's sandbox for a version: its scripts run, on an opaque origin; it cannot navigate the owner's tab, open
# windows or post forms (never allow-same-origin, allow-top-navigation, allow-popups, allow-forms)
FRAME_SANDBOX = "allow-scripts"
HTML_START = re.compile(rb"\A(?:\xef\xbb\xbf)?(?:\s|<!--.*?-->)*<(?:!doctype\b|html\b|head\b)", re.I | re.S)
# SVG: what an element or attribute may not be (local names, namespace stripped, case-folded) and the URL schemes
# no link, source or animated value may start with
SVG_ELEMENTS = {"script", "foreignobject", "iframe", "embed", "object", "handler", "listener"}
SVG_URL_ATTRS = {"href", "src", "values", "to", "from", "by"}
BAD_SCHEMES = ("javascript:", "data:", "vbscript:")
HTML_URL_ATTRS = {"href", "src", "action", "formaction", "xlink:href", "data", "poster", "background"}
TEXT_TYPES = (".html", ".htm", ".css", ".js", ".mjs", ".json", ".svg", ".md", ".txt", ".yaml", ".yml", ".sql",
              ".csv")
# the P5 decision rule (RFC v6 §5), shown with the judgments recorded so far
DECISION_RULE = {"features": 5, "by": "2027-04-09", "max_cost_ratio": 1.5,
                 "rule": "on the next 5 UI features the owner says whether the prototype stage helped "
                         "(`khoros prototype judge <task> helped|not \"...\"`), and UI-task cost is at most 1.5x the "
                         "pre-stage median"}


# --------------------------------------------------------------------------- triggers

def _glob_hit(path: str, pattern: str) -> bool:
    p = pattern.strip().lstrip("/")
    if not p:
        return False
    if p.endswith("/"):
        p += "**"
    if p.endswith("/**") and not any(c in p[:-3] for c in "*?["):
        return path.startswith(p[:-2])
    return fnmatch.fnmatchcase(path, p)


def triggered(asked: Any, scope: List[str], triggers: List[str]) -> Tuple[str, str]:
    """-> (kind, why) of a batch task's prototype, or ("", "") when it gets none: define asked for a kind, or a
    scope entry matches a `prototype.triggers` glob (UI paths: a ux prototype)."""
    kind = str(asked or "").strip().lower()
    if kind in KINDS:
        return kind, "define asked for one"
    for entry in scope:
        e = str(entry).strip()
        e = e[2:] if e.startswith("./") else e
        for g in triggers:
            if any(_glob_hit(c, str(g)) for c in (e, e.split("*")[0] + "x")):
                return "ux", f"scope {e} matches prototype.triggers {g}"
    return "", ""


def awaits_choice(payload: Dict[str, Any]) -> bool:
    """A triggered task without a chosen version: `claim` and `spec accept` refuse it (RFC §3.8)."""
    p = payload.get("prototype") or {}
    return p.get("kind") in KINDS and not p.get("chosen")


# --------------------------------------------------------------------------- a version's files

def scan(folder: Path, kind: str) -> Tuple[List[Tuple[str, int]], str]:
    """The files of a version folder a worker wrote -> ([(relative path, size)], problem). Nothing is followed:
    a link, a dotfile, a special file or a file type outside EXTENSIONS refuses the folder, as do the size caps
    and a missing entry file of the kind."""
    folder = Path(folder)
    try:
        st = os.lstat(folder)
    except OSError:
        return [], f"{folder.name}: no such folder"
    if not stat.S_ISDIR(st.st_mode):
        return [], f"{folder.name} is not a folder"
    files: List[Tuple[str, int]] = []
    total = 0
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        for name in sorted(dirnames + filenames):
            full = Path(dirpath) / name
            rel = full.relative_to(folder).as_posix()
            problem = name_problem(name)
            if problem:
                return [], f"{rel!r}: {problem}"
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                return [], f"{rel} is a link: a prototype holds plain files"
            if stat.S_ISDIR(st.st_mode):
                continue
            if not stat.S_ISREG(st.st_mode):
                return [], f"{rel} is not a regular file"
            if not name.lower().endswith(EXTENSIONS):
                return [], f"{rel}: only {', '.join(EXTENSIONS)} files"
            if st.st_size > LIMITS["file_bytes"]:
                return [], f"{rel} is over {LIMITS['file_bytes'] >> 20} MB"
            total += st.st_size
            problem = content_problem(full, name)
            if problem:
                return [], f"{rel}: {problem}"
            files.append((rel, st.st_size))
    if len(files) > LIMITS["files"] or total > LIMITS["total_bytes"]:
        return [], f"more than {LIMITS['files']} files or {LIMITS['total_bytes'] >> 20} MB"
    names = {r for r, _ in files}
    if not any(e in names for e in ENTRY[kind]):
        return [], f"a {kind} prototype needs {' or '.join(ENTRY[kind])} at its top"
    return sorted(files), ""


def name_problem(name: str) -> str:
    """A file or folder name a version may have: no dotfile, no leading '-', no backslash, no control or format
    character (git's and a shell's reading of a name must be the one khoros checked)."""
    if name.startswith("."):
        return "no dotfiles in a prototype"
    if name.startswith("-") or "\\" in name:
        return "a name may not start with '-' or hold a backslash"
    if any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn") for c in name):
        return "a name may not hold control or format characters"
    return ""


def _bad_url(value: str, scheme_list: bool = False) -> bool:
    """A URL (already decoded) a browser would run or load as a document: javascript:, data: or vbscript:, after
    the whitespace and control characters a browser ignores. scheme_list: a ';'-separated list (SVG values)."""
    for item in (value.split(";") if scheme_list else [value]):
        bare = "".join(ch for ch in item if not (ch.isspace() or unicodedata.category(ch) in ("Cc", "Cf")))
        if bare.casefold().startswith(BAD_SCHEMES):
            return True
    return False


def svg_problem(data: bytes) -> str:
    """An SVG khoros keeps is parsed XML (no DOCTYPE, entity or processing instruction; parse errors refused) with
    no element of SVG_ELEMENTS, no on* attribute and no link, source or animated value to a BAD_SCHEMES URL."""
    import xml.etree.ElementTree as ET

    why = "an SVG with a script, an event attribute, an embedded document, a script or data link or a DTD"
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return why + " (not UTF-8)"
    decl = re.match(r"\s*<\?xml\s[^>]*\?>", text)
    if re.search(r"<!(?:doctype|entity)", text, re.I) or "<?" in text[decl.end() if decl else 0:]:
        return why + " (a declaration or processing instruction)"
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except ET.ParseError:
        return why + " (not well-formed XML)"
    for el in root.iter():
        if not isinstance(el.tag, str) or el.tag.rsplit("}", 1)[-1].casefold() in SVG_ELEMENTS:
            return why
        for key, value in el.attrib.items():
            local = key.rsplit("}", 1)[-1].casefold()
            if local.startswith("on") or (local in SVG_URL_ATTRS and _bad_url(value, local == "values")):
                return why
    return ""


def html_problem(data: bytes) -> str:
    """An HTML page khoros keeps, read with html.parser (attributes decoded as a browser does): no meta
    http-equiv=refresh, no javascript:/vbscript: URL in a link, source or form action."""
    from html.parser import HTMLParser

    found: List[str] = []

    class Scan(HTMLParser):
        def handle_starttag(self, tag, attrs):
            for key, value in attrs:
                key, value = key.casefold(), value or ""
                if tag == "meta" and key == "http-equiv" and value.strip().casefold() == "refresh":
                    found.append("an HTML page may not refresh or redirect itself (meta http-equiv=refresh)")
                elif key in HTML_URL_ATTRS and _bad_url(value) and \
                        not "".join(value.split()).casefold().startswith("data:"):
                    found.append("an HTML page with a javascript: or vbscript: URL")

        handle_startendtag = handle_starttag

    scanner = Scan(convert_charrefs=True)
    scanner.feed(data.decode("utf-8", errors="replace"))
    scanner.close()
    return found[0] if found else ""


def content_problem(path: Path, name: str) -> str:
    """Active content khoros cannot keep inside its policy: an HTML page must start with its doctype, html or head
    (the policy goes before everything) and pass html_problem; an SVG must pass svg_problem."""
    low = name.lower()
    if not low.endswith((".html", ".htm", ".svg")):
        return ""
    data = path.read_bytes()
    if low.endswith(".svg"):
        return svg_problem(data)
    if not HTML_START.match(data):
        return "an HTML page starts with <!doctype html>, <html> or <head>"
    return html_problem(data)


def _strs(value: Any, cap: int) -> Optional[List[str]]:
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        return None
    return [" ".join(x.split())[:LIMITS["item"]] for x in value if x.strip()][:cap]


def parse_inventory(raw: Any) -> Tuple[List[Dict[str, Any]], str]:
    """A screen inventory (RFC §3.8: texts, components, states, navigation per screen) -> (screens, problem).
    raw: {"screens": [{"id": "S-1", "name": "...", "texts": [...], ...}]} or the list itself."""
    from product import control_in

    items = raw.get("screens") if isinstance(raw, dict) else raw
    if not isinstance(items, list) or not items:
        return [], 'the inventory needs "screens": a non-empty list'
    bad = control_in(items)  # its texts reach the owner's terminal and an implementer's prompt
    if bad:
        return [], f"the inventory holds a control or format character ({bad})"
    if len(items) > LIMITS["screens"]:
        return [], f"at most {LIMITS['screens']} screens"
    out: List[Dict[str, Any]] = []
    for i, s in enumerate(items, 1):
        if not isinstance(s, dict):
            return [], f"screen {i} is not an object"
        sid, name = str(s.get("id") or "").strip(), " ".join(str(s.get("name") or "").split())
        if not SCREEN_ID.fullmatch(sid) or any(x["id"] == sid for x in out):
            return [], f"screen {i}: id {sid!r} is not a new S-<n>"
        if not name:
            return [], f"screen {sid} has no name"
        screen = {"id": sid, "name": name[:LIMITS["item"]]}
        for f in INVENTORY_FIELDS:
            got = _strs(s.get(f) if s.get(f) is not None else [], LIMITS["items"])
            if got is None:
                return [], f"screen {sid}: {f} is not a list of strings"
            screen[f] = got
        if not screen["texts"] and not screen["components"]:
            return [], f"screen {sid} lists no texts and no components"
        out.append(screen)
    return out, ""


def parse_round(rec: Any, rdir: Path, kind: str, first: bool) -> Tuple[List[Dict[str, Any]], str]:
    """The prototype phase's result -> ([{folder, concept, files, inventory}], problem). rec: {"variants":
    [{"folder": "out/a", "concept": "..."}]}; each folder must be inside out/ and pass scan(); round 1 needs 2-3
    variants with distinct content, a revision exactly one; a ux variant has its inventory.json."""
    if not isinstance(rec, dict) or not isinstance(rec.get("variants"), list):
        return [], 'the result needs a "variants" list'
    lo, hi = FIRST_ROUND if first else (1, 1)
    if not lo <= len(rec["variants"]) <= hi:
        return [], f"this round needs {lo}-{hi} variant(s), not {len(rec['variants'])}" if lo != hi else \
            f"a revision round makes exactly 1 version, not {len(rec['variants'])}"
    out_dir = (Path(rdir) / "out").resolve()
    got: List[Dict[str, Any]] = []
    digests = set()
    for i, v in enumerate(rec["variants"], 1):
        if not isinstance(v, dict):
            return [], f"variant {i} is not an object"
        rel = str(v.get("folder") or "").strip().strip("/")
        parts = rel.split("/")
        if len(parts) != 2 or parts[0] != "out" or parts[1] in ("", ".", "..") or parts[1].startswith("."):
            return [], f"variant {i}: folder {rel!r} is not out/<name>"
        folder = out_dir / parts[1]
        files, problem = scan(folder, kind)
        if problem:
            return [], f"variant {i} ({rel}): {problem}"
        from product import control_in

        if control_in(v.get("concept")):
            return [], f"variant {i}: the concept holds a control or format character ({control_in(v.get('concept'))})"
        concept = " ".join(str(v.get("concept") or "").split())[:LIMITS["concept"]]
        if not concept:
            return [], f"variant {i}: say what its concept is (\"concept\")"
        inventory: List[Dict[str, Any]] = []
        if kind == "ux":
            try:
                inventory, problem = parse_inventory(json.loads((folder / "inventory.json").read_text("utf-8")))
            except (OSError, ValueError) as e:
                inventory, problem = [], f"inventory.json: {e}"
            if problem:
                return [], f"variant {i} ({rel}): {problem}"
        digest = hashlib.sha256(b"".join(rel_.encode() + b"\0" + (folder / rel_).read_bytes()
                                         for rel_, _ in files)).hexdigest()
        if digest in digests:
            return [], f"variant {i} is identical to another: variants must differ"
        digests.add(digest)
        got.append({"folder": folder, "concept": concept, "files": files, "inventory": inventory})
    return got, ""


# --------------------------------------------------------------------------- versions in git

def _git(root: Path, *args: str, data: Optional[bytes] = None, env: Optional[Dict[str, str]] = None) -> str:
    p = subprocess.run(["git", *SAFE_GIT, *args], cwd=str(root), input=data, capture_output=True, timeout=120,
                       env={**os.environ, **(env or {})})
    if p.returncode:
        raise RuntimeError(f"git {args[0]}: {p.stderr.decode(errors='replace').strip()[-300:]}")
    return p.stdout.decode().strip()


def _read_file(folder: Path, rel: str) -> bytes:
    """A scanned file's bytes, never through a link (sandbox.read_beneath)."""
    from sandbox import read_beneath

    return read_beneath(folder, rel, LIMITS["file_bytes"] + 1)


def ref(tid: str) -> str:
    return REF + tid


def tree_of(root: Path, folder: Path, files: List[Tuple[str, int]]) -> str:
    """The git tree of a scanned folder: each file written as a blob (no filters, no attributes of the
    repository), trees built bottom-up with mktree. -> the tree id (the version's content hash)."""
    blobs = [_git(root, "hash-object", "-w", "--no-filters", "--stdin", data=_read_file(Path(folder), rel))
             for rel, _ in files]
    tree: Dict[str, Any] = {}
    for (rel, _), blob in zip(files, blobs):
        node = tree
        *dirs, name = rel.split("/")
        for d in dirs:
            node = node.setdefault(d + "/", {})
        node[name] = blob

    def write(node: Dict[str, Any]) -> str:
        lines = []
        for name, v in sorted(node.items()):
            if name.endswith("/"):
                lines.append(f"040000 tree {write(v)}\t{name[:-1]}")
            else:
                lines.append(f"100644 blob {v}\t{name}")
        return _git(root, "mktree", data=("\n".join(lines) + "\n").encode())

    return write(tree)


def ref_versions(root: Path, tid: str) -> List[str]:
    """The versions on the task's ref (some may not be on the board yet: a round that stopped between the two)."""
    out = subprocess.run(["git", *SAFE_GIT, "ls-tree", "--name-only", ref(tid)], cwd=str(root), capture_output=True,
                         text=True).stdout.split()
    return [n for n in out if VERSION.fullmatch(n)]


def next_version(board: List[str], on_ref: List[str]) -> int:
    """The next version number past every version on the board and on the ref: a version is never reused."""
    return 1 + max([int(v[1:]) for v in [*board, *on_ref] if VERSION.fullmatch(v)] or [0])


def store(root: Path, tid: str, trees: List[Tuple[str, str]], manifest: Dict[str, Any]) -> str:
    """Add a round's versions [(name, tree)] and the task's manifest to its ref in one commit, one compare-and-swap
    of the ref: all of the round or none. An existing version is never replaced (read-tree --prefix refuses it).
    -> the new commit."""
    index = Path(_git(root, "rev-parse", "--absolute-git-dir")) / f"khoros-prototype-{os.getpid()}.index"
    env = {"GIT_INDEX_FILE": str(index), "GIT_AUTHOR_NAME": "khoros", "GIT_AUTHOR_EMAIL": "khoros@localhost",
           "GIT_COMMITTER_NAME": "khoros", "GIT_COMMITTER_EMAIL": "khoros@localhost"}
    old = subprocess.run(["git", *SAFE_GIT, "rev-parse", "-q", "--verify", ref(tid) + "^{commit}"], cwd=str(root),
                         capture_output=True, text=True).stdout.strip()
    try:
        _git(root, "read-tree", *([old] if old else ["--empty"]), env=env)
        for version, vtree in trees:
            _git(root, "read-tree", f"--prefix={version}/", vtree, env=env)
        blob = _git(root, "hash-object", "-w", "--no-filters", "--stdin",
                    data=json.dumps(manifest, indent=1, sort_keys=True).encode())
        _git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},manifest.json", env=env)
        tree = _git(root, "write-tree", env=env)
        commit = _git(root, "commit-tree", tree, *(["-p", old] if old else []), "-m",
                      f"prototype {tid} {', '.join(v for v, _ in trees)}", env=env)
        _git(root, "update-ref", ref(tid), commit, old or "0" * 40)
        return commit
    finally:
        try:
            index.unlink()
        except OSError:
            pass


def manifest(task: Dict[str, Any]) -> Dict[str, Any]:
    """The task's manifest.json (RFC §3.8): its versions (content hash, parent, kind, round, concept, cost),
    the chosen one and the feedback by source."""
    p = task["payload"].get("prototype") or {}
    return {"task": task["id"], "kind": p.get("kind"), "chosen": (p.get("chosen") or {}).get("version"),
            "versions": [{k: v.get(k) for k in ("version", "tree", "parent", "round", "concept", "files", "bytes",
                                                "at", "output_tokens")} for v in p.get("versions") or []],
            "feedback": [{k: f.get(k) for k in ("source", "version", "text", "at")} for f in p.get("feedback") or []]}


def extract(root: Path, tid: str, dest: Path) -> List[str]:
    """The task's versions as files in dest (a fresh folder), from its ref: regular files only. -> the versions."""
    p = subprocess.run(["git", *SAFE_GIT, "archive", "--format=tar", ref(tid)], cwd=str(root), capture_output=True,
                       timeout=120)
    if p.returncode:
        raise RuntimeError(f"no prototype versions of {tid} ({p.stderr.decode(errors='replace').strip()[-200:]})")
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(p.stdout)) as tar:
        members = [m for m in tar.getmembers() if (m.isfile() or m.isdir()) and not m.name.startswith("/")
                   and ".." not in m.name.split("/")]
        if hasattr(tarfile, "data_filter"):
            tar.extractall(dest, members=members, filter="data")
        else:
            tar.extractall(dest, members=members)
    return sorted(d.name for d in dest.iterdir() if d.is_dir() and VERSION.fullmatch(d.name))


def _norm_text(data: bytes) -> str:
    return " ".join(data.decode("utf-8", errors="replace").split())


def _bare(text: str) -> str:
    return "".join(text.split())


def _shingles(text: str, n: int = 5) -> set:
    words = re.findall(r"\w+|[^\w\s]", text.lower())
    return {" ".join(words[i:i + n]) for i in range(max(0, len(words) - n + 1))}


SIMILAR = 0.5  # shingle overlap (Jaccard) from which a changed file counts as a near copy of a prototype file
MIN_SHINGLES = 20


def promoted(root: Path, base: str, head: str) -> Tuple[List[str], List[str]]:
    """RFC §3.8, prototype code is never promoted to production code. -> (copies, near copies) among the files a
    task's change adds or changes: a copy is a prototype file of MIN_PROMOTED bytes or more, byte for byte or with
    only whitespace changed; a near copy shares SIMILAR or more of its 5-word shingles with a prototype text file
    (flagged for review, not refused). Items read 'path (= task vN/file)'."""
    def git_out(*args: str) -> bytes:
        return subprocess.run(["git", *SAFE_GIT, *args], cwd=str(root), capture_output=True).stdout

    proto_blobs: Dict[str, str] = {}
    refs = git_out("for-each-ref", "--format=%(refname)", REF).decode().split()
    for tid in (r[len(REF):] for r in refs):
        for line in git_out("ls-tree", "-r", "-l", ref(tid)).decode(errors="replace").splitlines():
            meta, _, path = line.partition("\t")
            parts = meta.split()
            if len(parts) == 4 and parts[1] == "blob" and parts[3].isdigit() and int(parts[3]) >= MIN_PROMOTED \
                    and path != "manifest.json" and len(proto_blobs) < 2000:
                proto_blobs.setdefault(parts[2], f"{tid} {path}")
    if not proto_blobs:
        return [], []
    texts: Dict[str, Tuple[str, str, set]] = {}  # blob -> (label, normalised text, shingles)
    for blob, label in proto_blobs.items():
        if label.lower().endswith(TEXT_TYPES):
            t = _norm_text(git_out("cat-file", "blob", blob))
            texts[blob] = (label, t, _shingles(t))
    copies, near = [], []
    raw = git_out("diff", "--raw", "--no-renames", "--no-abbrev", "-z", base, head).decode(errors="replace")
    fields = raw.split("\0")
    for meta, path in zip(fields[0::2], fields[1::2]):
        parts = meta.split()
        if len(parts) < 5 or parts[4] not in ("A", "M"):
            continue
        blob = parts[3]
        if blob in proto_blobs:
            copies.append(f"{path} (= {proto_blobs[blob]})")
            continue
        if not path.lower().endswith(TEXT_TYPES + (".kt", ".kts", ".java", ".swift", ".ts", ".tsx", ".jsx", ".py",
                                                    ".xml", ".dart", ".vue", ".scss")):
            continue
        data = git_out("cat-file", "blob", blob)
        if len(data) > LIMITS["file_bytes"] or len(data) < MIN_PROMOTED:
            continue
        t = _norm_text(data)
        mine = _shingles(t)
        for label, pt, ps in texts.values():
            if _bare(t) == _bare(pt):
                copies.append(f"{path} (= {label}, whitespace aside)")
                break
            if len(mine) >= MIN_SHINGLES and len(ps) >= MIN_SHINGLES and \
                    len(mine & ps) / len(mine | ps) >= SIMILAR:
                near.append(f"{path} (~ {label})")
                break
    return copies, near


# --------------------------------------------------------------------------- inventory to UI tests

def _test_hit(name: str, cases: List[str]) -> Optional[str]:
    n = name.strip()
    return next((k for k in cases if n and (k == n or k.endswith(("::" + n, "." + n, "#" + n, "/" + n, " " + n)))),
                None)


def test_file(case: str, changed: List[str]) -> Optional[str]:
    """The changed test file a test case comes from: its path starts the case id (tests/x.py::T::t), or its file
    name's stem is a part of it (JUnit's com.app.HomeTest.shows)."""
    for f in changed:
        if case.startswith(f + "::") or case.startswith(f + " "):
            return f
    parts = set(re.split(r"[.:#/ ]+", case))
    return next((f for f in changed if Path(f).stem in parts), None)


def _test_name(case: str) -> str:
    name = case.rsplit("::", 1)[-1].strip()
    name = re.sub(r"\[.*\]$", "", name).strip()  # a parameterised case: name[1]
    return name[:-2] if name.endswith("()") else name


def _brace_span(text: str, start: int) -> Optional[str]:
    """text from `start` to the brace that closes the first '{' after it, skipping strings, chars and comments.
    None when no such brace (the file cannot be read this way)."""
    i, depth, n = text.find("{", start), 0, len(text)
    if i < 0:
        return None
    while i < n:
        c = text[i]
        if text.startswith("//", i):
            i = text.find("\n", i)
            i = n if i < 0 else i
        elif text.startswith("/*", i):
            i = text.find("*/", i + 2)
            if i < 0:
                return None
            i += 1
        elif c in "\"'`":
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if text[j] == "\\" else 1
            if j >= n:
                return None
            i = j
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
        i += 1
    return None


def test_span(path: str, text: str, case: str) -> Optional[str]:
    """The source of the test function a case names, in its file: Python through ast (the function, decorators
    to its last line; else a class of that name); Kotlin, Java, JS and TS by a brace scan from its declaration
    (`fun name(`, `` fun `name`( ``, `void name(`, `function name(`, `it("name"`, `test("name"`). -> "" when the
    file reads but holds no such test; None when the file cannot be read this way (checked whole instead)."""
    import ast

    name = _test_name(case)
    if path.endswith(".py"):
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return None
        for kinds in ((ast.FunctionDef, ast.AsyncFunctionDef), (ast.ClassDef,)):
            for node in ast.walk(tree):
                if isinstance(node, kinds) and node.name == name:
                    lines = text.splitlines()
                    first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                    return "\n".join(lines[first - 1:node.end_lineno])
        return ""
    if not path.endswith((".kt", ".kts", ".java", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".groovy", ".swift",
                          ".dart", ".scala")):
        return None
    if _brace_span(text, 0) is None and "{" in text:
        return None
    q = re.escape(name)
    for pat in (rf"\bfun\s+`{q}`\s*\(", rf"\bfun\s+{q}\s*\(", rf"\bfunc\s+{q}\s*\(",
                rf"\b(?:void|def)\s+{q}\s*\(", rf"\bfunction\s+{q}\s*\(",
                rf"\b(?:it|test|specify)\s*\(\s*(['\"`]){q}\1", rf"^\s*{q}\s*\([^)]*\)\s*\{{"):
        m = re.search(pat, text, re.M)
        if m:
            line_start = text.rfind("\n", 0, m.start()) + 1
            return _brace_span(text, line_start) or None
    return ""


def inventory_problem(inventory: List[Dict[str, Any]], result: Dict[str, Any], shown: List[str],
                      source: Callable[[str], Optional[Tuple[str, str]]]) -> Tuple[str, Dict[str, str]]:
    """Each screen of the chosen inventory names its own test (`inventory_tests` in the result file): one the gate
    saw fail before the change and pass after it (`shown`, the evidence's fail->pass cases), not the test of
    another screen, whose own source (test_span of source(case) -> (the test file's path, its text at the head), or
    None) mentions the screen: its id, its name, or one of its texts or components; a file test_span cannot read
    is checked whole. -> (problem, {screen: test case})."""
    if not inventory:
        return "", {}
    mapping = result.get("inventory_tests")
    if not isinstance(mapping, dict):
        return ("the task has a chosen prototype: the result file needs \"inventory_tests\": {screen id: test}, a "
                "test per screen of its inventory"), {}
    missing = [s["id"] for s in inventory if not isinstance(mapping.get(s["id"]), str) or not mapping[s["id"]]]
    if missing:
        return f"no test named for screen(s) {', '.join(missing)} of the inventory (\"inventory_tests\")", {}
    got: Dict[str, str] = {}
    problems = []
    for s in inventory:
        case = _test_hit(mapping[s["id"]], shown)
        if case is None:
            problems.append(f"{s['id']}: {mapping[s['id']]} did not fail before the change and pass after it")
            continue
        if case in got.values():
            problems.append(f"{s['id']}: {case} is the test of another screen; each screen has its own")
            continue
        found = source(case)
        text = ""
        if found:
            span = test_span(found[0], found[1], case)
            text = found[1] if span is None else span
        marks = [s["id"], s["name"], *s.get("texts", []), *s.get("components", [])]
        if not any(m and len(m) >= 3 and m in text for m in marks):
            problems.append(f"{s['id']}: the source of {case} names neither the screen ({s['id']}, "
                            f"{s['name']!r}) nor one of its texts or components")
            continue
        got[s["id"]] = case
    if problems:
        return "the inventory's screens are not each shown by a test: " + "; ".join(problems[:5]), got
    return "", got


# --------------------------------------------------------------------------- viewing: serve and export

def esc(x: Any) -> str:
    return html.escape(str(x), quote=True)


def inject_csp(data: bytes, csp: str) -> bytes:
    """An HTML file with the policy before anything else: the very first bytes are a doctype and the policy's
    meta element, so no element of the page (scan() refused one before a doctype, html or head) precedes it."""
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    meta = f'<!DOCTYPE html><meta http-equiv="Content-Security-Policy" content="{html.escape(csp, quote=False)}">'
    return meta.encode() + data


INDEX_CSS = ("body{font:14px system-ui;margin:12px}.row{display:flex;gap:12px;overflow-x:auto}"
             "section{flex:1 0 380px}iframe{width:100%;height:640px;border:1px solid #ccc}.m{color:#666}")


def index_page(task: Dict[str, Any], versions: List[str], urls: Optional[Dict[str, str]] = None) -> str:
    """khoros's own page of a task's versions: no script, styles from index.css, every worker and owner text
    escaped. urls: {version: its own origin's address} when served (each framed in FRAME_SANDBOX); without it
    (an export) each version is a link."""
    p = task["payload"].get("prototype") or {}
    chosen = (p.get("chosen") or {}).get("version")
    by_v = {v["version"]: v for v in p.get("versions") or []}
    cells = []
    for v in versions:
        rec = by_v.get(v) or {}
        notes = "".join(f"<li><b>{esc(f.get('source'))}</b>: {esc(f.get('text'))}</li>"
                        for f in p.get("feedback") or [] if f.get("version") == v)
        if urls:
            view = f'<iframe src="{esc(urls[v])}" sandbox="{FRAME_SANDBOX}"></iframe>'
        else:
            entry = next((e for e in ENTRY.get(str(p.get("kind")), ()) if e), "index.html")
            view = f'<a href="{esc(v)}/{esc(entry)}">{esc(v)}/{esc(entry)}</a>'
        cells.append(f'<section><h2>{esc(v)}{" (chosen)" if v == chosen else ""}</h2>'
                     f'<p>{esc(rec.get("concept") or "")}</p>'
                     f'<p class="m">round {esc(rec.get("round"))}, parent {esc(rec.get("parent") or "-")}, '
                     f'tree {esc(str(rec.get("tree") or "")[:12])}</p>{view}'
                     + (f"<ul>{notes}</ul>" if notes else "")
                     + f'<p><code>khoros prototype choose {esc(task["id"])} {esc(v)}</code></p></section>')
    return ("<!DOCTYPE html><html><head><meta charset='utf-8'><title>prototype "
            f"{esc(task['id'])}</title><link rel='stylesheet' href='index.css'></head><body>"
            f"<h1>{esc(task['id'])}: {esc(task['title'])}</h1>"
            "<p class='m'>Prototype versions written by a Khoros worker: unreviewed and throwaway. Each runs on an "
            "origin of its own, sandboxed: it cannot reach this page, your tab, other windows or forms, and cannot "
            "fetch from other sites. A version's scripts can still navigate its own frame to another site, and so could carry off what its prototype worker could read (the repository at the base commit and the brief), never your own files.</p>"
            f"<p><code>khoros prototype feedback {esc(task['id'])} --from &lt;who&gt; [--version vN] \"...\"</code></p>"
            f"<div class='row'>{''.join(cells)}</div></body></html>")


def make_server(directory: Path, port: int = 0, host: str = "127.0.0.1", csp: str = CSP_SERVE):
    """khoros's static server for one folder: read-only, GET and HEAD only, every response with `csp` and no
    caching; a request whose Host is not this server (127.0.0.1:<port> or localhost:<port>) is refused, so another
    site cannot reach it by DNS rebinding. Paths are resolved under `directory` by http.server (no link in it)."""
    import functools
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    class Handler(SimpleHTTPRequestHandler):
        def end_headers(self):
            self.send_header("Content-Security-Policy", csp)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def log_message(self, fmt, *args):
            pass

        def _host_ok(self) -> bool:
            port = self.server.server_address[1]
            if (self.headers.get("Host") or "").strip().lower() in (f"127.0.0.1:{port}", f"localhost:{port}"):
                return True
            self.send_error(421, "Misdirected Request")
            return False

        def do_GET(self):
            if self._host_ok():
                super().do_GET()

        def do_HEAD(self):
            if self._host_ok():
                super().do_HEAD()

        def do_POST(self):
            self.send_error(405)

        do_PUT = do_DELETE = do_POST

    return ThreadingHTTPServer((host, port), functools.partial(Handler, directory=str(directory)))


def csp_version(index_port: int) -> str:
    return CSP_SERVE + f"; frame-ancestors http://127.0.0.1:{index_port} http://localhost:{index_port}"


def version_urls(versions: List[str], port: int) -> Dict[str, str]:
    """Each version on an origin of its own: the index on `port`, version n on port + n."""
    return {v: f"http://127.0.0.1:{port + i}/index.html" for i, v in enumerate(versions, 1)}


def serve_all(view: Path, port: int, versions: List[str]) -> List[Any]:
    """The index (strict policy, framed by nothing) on `port` and each version on a port of its own, framed only
    by the index. -> the servers (started, in threads)."""
    import threading

    frames = " ".join(sorted({u.rsplit("/", 1)[0] for u in version_urls(versions, port).values()})) or "'none'"
    servers = [make_server(view, port, csp=CSP_INDEX.format(frames=frames))]
    servers += [make_server(view / v, port + i, csp=csp_version(port)) for i, v in enumerate(versions, 1)]
    for srv in servers:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    return servers


def write_view(view: Path, task: Dict[str, Any], versions: List[str], port: int) -> None:
    (view / "index.html").write_text(index_page(task, versions, version_urls(versions, port)), encoding="utf-8")
    (view / "index.css").write_text(INDEX_CSS, encoding="utf-8")


def serve_spec(state: Path, view: Path, port: int, versions: List[str]):
    """The bubblewrap sandbox of `khoros prototype serve`: the system's programs only (sandbox.Spec minimal), the
    extracted versions and khoros's own code read-only, the network shared (the owner's browser reaches
    127.0.0.1). -> argv to run."""
    import sys

    import sandbox

    here = Path(__file__).resolve().parent
    spec = sandbox.Spec("prototype-serve", view, minimal=True)
    spec.ro_over += [(view, view), (here, here), *((p, p) for p in sandbox.program_paths(sys.executable))]
    return spec.argv([sys.executable, "-I", str(here / "prototype.py"), "serve", str(view), str(port),
                      ",".join(versions)])


def export_zip(root: Path, task: Dict[str, Any], dest: Path, work: Path) -> Path:
    """A self-contained zip of a task's versions for a co-owner or user (RFC §3.8): every HTML file starts with
    CSP_EXPORT (inject_csp), plus manifest.json, khoros's index of the versions (links, no script) and a README
    that says what it is. scan() refused SVG files with active content when the version was kept."""
    versions = extract(root, task["id"], work)
    readme = (f"Prototype versions of {task['id']}: {task['title']}\n\n"
              "Written by an AI worker of Khoros: unreviewed and throwaway, not the product. Static files only, no "
              "server and no installer: open index.html, then a version, in a browser. Each HTML page starts with a "
              "Content-Security-Policy that forbids network connections and form posts; a link or a script that "
              "navigates the page can still leave it, to another site, and so could carry off what the AI worker "
              "could read (the project's repository and the brief). Open it in a browser profile without logins "
              "you care about. Send your notes to the owner, who records them with `khoros prototype feedback`.\n")
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("README.txt", readme)
        z.writestr("index.html", inject_csp(index_page(task, versions).encode(),
                                            "default-src 'none'; style-src 'self'; base-uri 'none'; "
                                            "form-action 'none'"))
        z.writestr("index.css", INDEX_CSS)
        z.writestr("manifest.json", json.dumps(manifest(task), indent=1))
        for v in versions:
            for f in sorted((work / v).rglob("*")):
                if f.is_file() and not f.is_symlink():
                    data = f.read_bytes()
                    if f.suffix.lower() in (".html", ".htm"):
                        data = inject_csp(data, CSP_EXPORT)
                    elif f.suffix.lower() == ".svg" and svg_problem(data):
                        continue  # never kept (scan); never exported either
                    z.writestr(f.relative_to(work).as_posix(), data)
    return dest


# --------------------------------------------------------------------------- screenshots

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MAX_SIDE, MAX_PIXELS = 16384, 40_000_000


def png_problem(data: bytes) -> str:
    """A PNG khoros keeps: its signature, an IHDR first, and declared dimensions within MAX_SIDE and MAX_PIXELS."""
    if not data.startswith(PNG_MAGIC) or data[12:16] != b"IHDR" or len(data) < 24:
        return "not a PNG"
    w, h = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if not (0 < w <= MAX_SIDE and 0 < h <= MAX_SIDE) or w * h > MAX_PIXELS:
        return f"{w}x{h} is too large"
    return ""


def collect_shots(wt: Path, pattern: str, dest: Path, limit: int = 60) -> List[Dict[str, Any]]:
    """PNG files the screenshot command left in the worktree under `pattern` (a glob relative to it), read
    without following a link anywhere in their path (sandbox.read_beneath), each checked (png_problem) and
    copied out. -> [{name, sha256, path, bytes}]."""
    from sandbox import read_beneath

    out = []
    if pattern.startswith("/") or ".." in pattern.split("/"):
        return out
    for f in sorted(Path(wt).glob(pattern)):
        if len(out) >= limit:
            break
        name = f.relative_to(wt).as_posix()
        if not name.lower().endswith(".png"):
            continue
        try:
            data = read_beneath(Path(wt), name, LIMITS["file_bytes"] + 1)
        except OSError:
            continue  # a link, or a folder that is one
        if len(data) > LIMITS["file_bytes"] or png_problem(data):
            continue
        target = dest / name.replace("/", "__")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        out.append({"name": name, "sha256": hashlib.sha256(data).hexdigest(), "path": str(target),
                    "bytes": len(data)})
    return out


def shot_marks(shots: List[Dict[str, Any]], baseline: Dict[str, Any]) -> List[Tuple[Dict[str, Any], str]]:
    """Each shot against its screen's baseline: "baseline" (it is the baseline), "same", "changed" or "new"."""
    out = []
    for s in shots:
        b = baseline.get(s["name"])
        out.append((s, "new" if not b else ("same" if b["sha256"] == s["sha256"] else "changed")))
    return out


# --------------------------------------------------------------------------- the P5 decision

def _median(xs: List[float]) -> Optional[float]:
    xs = sorted(xs)
    if not xs:
        return None
    n = len(xs)
    return float(xs[n // 2]) if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0


def ui_task(task: Dict[str, Any], triggers: List[str]) -> bool:
    """A UI task: it had a prototype, or its scope matches prototype.triggers."""
    p = task["payload"]
    return bool((p.get("prototype") or {}).get("kind") in KINDS
                or triggered("", p.get("scope_files") or [], triggers)[0])


def stats(tasks: List[Dict[str, Any]], triggers: List[str]) -> Dict[str, Any]:
    """What the P5 decision reads: landed UI tasks with and without a chosen prototype, the median output tokens
    of each (a prototyped task's own plus its prototype rounds'), their ratio against the rule's 1.5, and the
    owner's judgments."""
    landed = [t for t in tasks if t["status"] == "LANDED" and t["task_type"] != "brief" and ui_task(t, triggers)]
    with_p = [t for t in landed if (t["payload"].get("prototype") or {}).get("chosen")]
    without = [t for t in landed if t not in with_p]

    def cost(t: Dict[str, Any]) -> Optional[int]:
        own = (t["payload"].get("engine") or {}).get("output_tokens")
        if own is None:
            return None
        return int(own) + sum(int(v.get("output_tokens") or 0)
                              for v in (t["payload"].get("prototype") or {}).get("versions") or [])

    pre = _median([c for c in map(cost, without) if c is not None])
    post = _median([c for c in map(cost, with_p) if c is not None])
    judged = [{"task": t["id"], **t["payload"]["prototype"]["judgment"]} for t in tasks
              if (t["payload"].get("prototype") or {}).get("judgment")]
    prototyped = [t for t in tasks if (t["payload"].get("prototype") or {}).get("versions")]
    return {"prototyped": len(prototyped), "chosen": sum(1 for t in prototyped if t["payload"]["prototype"].get("chosen")),
            "versions": sum(len(t["payload"]["prototype"]["versions"]) for t in prototyped),
            "ui_landed": len(landed), "ui_landed_with": len(with_p),
            "median_tokens_without": pre, "median_tokens_with": post,
            "cost_ratio": round(post / pre, 3) if pre and post is not None else None,
            "judgments": judged, "decision_rule": DECISION_RULE}


def format_stats(s: Dict[str, Any]) -> str:
    ratio = s["cost_ratio"]
    return (f"Prototypes (RFC v6 P5): {s['prototyped']} task(s) prototyped, {s['versions']} version(s), "
            f"{s['chosen']} chosen; landed UI tasks {s['ui_landed']} ({s['ui_landed_with']} with a prototype)\n"
            f"  median output tokens per landed UI task: without {s['median_tokens_without'] or '-'}, with "
            f"{s['median_tokens_with'] or '-'}" + (f" (x{ratio}; the rule allows x{DECISION_RULE['max_cost_ratio']})"
                                                   if ratio is not None else " (no ratio yet)") + "\n"
            f"  judgments: {len(s['judgments'])} of {DECISION_RULE['features']} UI features (decision by "
            f"{DECISION_RULE['by']}): " + ("; ".join(f"{j['task']} {j['verdict']}" for j in s["judgments"]) or "-"))


def main(argv: List[str]) -> int:
    """`prototype.py serve <dir> <port>`: the static server, as run inside its sandbox by `khoros prototype
    serve`."""
    if len(argv) == 4 and argv[0] == "serve":
        servers = serve_all(Path(argv[1]), int(argv[2]), [v for v in argv[3].split(",") if VERSION.fullmatch(v)])
        import threading

        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
        for srv in servers:
            srv.shutdown()
        return 0
    return 2


if __name__ == "__main__":
    import sys

    sys.exit(main(sys.argv[1:]))
