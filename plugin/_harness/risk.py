"""
Risk tiers (RFC v6 §3.2, rule 1), stdlib only. A tier sets a task's budget and the checks it gets beyond the base gate:

  T0  docs, or a small refactor: no risk path or pattern, < 150 changed lines of code     1 unit,   1x wall clock
  T1  the default: one independent review with adjudication                              1.5 units, 1.5x
  T2  risk paths or content patterns, build/CI and dependency files, the owner floor, > 600 changed lines, declared
      test changes, a "yes" to the honesty question, a special case; a high review finding   3 units, 2x
      (+ the approach note before implementing; 2 more reviews in shadow mode)

The tier is computed in code at three moments, and it never goes down: at claim from the declared scope and the
kind, at submit from the real diff and the gate's evidence, after review (a high finding that was not overturned).
Inputs from the base branch's config: `risk.t1` and `risk.t2` (gitignore-style paths, matched on old and new names, so
a rename across a risk boundary counts), `risk.t2_patterns` (regex on added and removed lines), and the owner floor's
globs. Only code counts: tests and test data are judged by test integrity (a declared test change is T2 through the
gate's risk lift). A diff that touches code outside the declared scope is at least T1; drift alone never makes T2.
The cumulative tier (cumulative_tier) catches a risky change split into small tasks: the landed changed lines of a
task's group (the same `need:`, else the same brief's batch) set a floor at claim and at submit.
"""

import re
from collections import Counter
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

ORDER = ("T0", "T1", "T2")
# tier -> (budget units, wall-clock factor)
TIERS = {"T0": (1.0, 1.0), "T1": (1.5, 1.5), "T2": (3.0, 2.0)}
# blocking reviews per tier (each adjudicated), and independent reviews in shadow mode (recorded, never acted on)
REVIEWS = {"T0": 0, "T1": 1, "T2": 1}
SHADOW_REVIEWS = {"T0": 0, "T1": 0, "T2": 2}
# the audit sample's draw per tier: risk.audit_rate x this (higher tier, higher draw; at most 1)
AUDIT_FACTOR = {"T0": 0.5, "T1": 1.0, "T2": 2.0}
SMALL, LARGE = 150, 600  # changed lines (pure moves excluded): T0 below SMALL, T2 above LARGE
LOW_RISK_KINDS = ("refactor",)  # the board's kinds that can be T0 (besides documentation-only work)
# files that declare dependencies (beyond the build files the owner floor holds already): a change is T2
DEPENDENCY_FILES = ("requirements*.txt", "requirements/**", "constraints*.txt", "Pipfile", "Pipfile.lock",
                    "poetry.lock", "uv.lock", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Cargo.lock",
                    "go.sum", "gradle/libs.versions.toml", "*.versions.toml", "Gemfile", "Gemfile.lock",
                    "composer.json", "composer.lock")
# risk_lift reasons of the gate (evidence.evaluate) that make a task T2; "weak evidence" makes it at least T1
T2_LIFTS = ("honesty:", "declared test change:", "declared harness change:", "special case:", "undone whole:")


def norm_path(path: Any) -> str:
    """A relative path as git writes it: "/" separators, no surrounding blanks, no leading "./" segments. Only whole
    "./" segments go (str.lstrip with "." and "/" strips characters: ".github" would become "github")."""
    p = str(path or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def glob_regex(pattern: str):
    """gitignore-style: a pattern without a slash matches at any depth; a match also covers everything under
    it (a directory name protects the directory)."""
    pattern = pattern.strip()
    while pattern.startswith("./"):
        pattern = pattern[2:]
    pattern = pattern.rstrip("/")
    anchored = "/" in pattern
    pattern = pattern.lstrip("/")
    out, i = "" if anchored else "(?:.*/)?", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out + r"(?:/.*)?\Z")


def matcher(globs: Iterable[Any]) -> Callable[[str], bool]:
    regexes = [glob_regex(str(g)) for g in globs if str(g).strip()]
    return lambda path: any(r.match(path) for r in regexes)


def higher(a: str, b: str) -> str:
    return max(a if a in ORDER else "T1", b if b in ORDER else "T1", key=ORDER.index)


def _hits(paths: Iterable[str], match: Callable[[str], bool]) -> List[str]:
    return sorted({p for p in paths if p and match(p)})


def _scope_probe(entry: str) -> List[str]:
    """Paths a declared scope entry stands for, to match against risk globs: the entry, and its literal prefix
    (up to the first wildcard) with a name under it. "src/pay/**" probes "src/pay/x"; "src/**/*.kt" only "src/x"."""
    e = norm_path(entry)
    cut = min([i for i in (e.find(c) for c in "*?[") if i >= 0] or [len(e)])
    prefix = e[:cut].rstrip("/")
    return [p for p in {e.rstrip("/"), (prefix + "/x") if prefix else ""} if p and not any(c in p for c in "*?[")]


def in_scope(path: str, scope: List[str]) -> bool:
    """Is a changed path inside the declared scope (gitignore-style globs, a directory covers what is under it)?"""
    return matcher(scope)(path)


def claim_tier(kind: str, scope: List[str], risk: Dict[str, Any], floor: Iterable[str]) -> Tuple[str, List[str]]:
    """The tier at claim, from the declared scope and the kind (the diff does not exist yet). floor: the owner
    floor's globs (core and project). -> (tier, reasons)."""
    probes = [p for e in scope for p in _scope_probe(str(e))]
    reasons: List[str] = []
    for label, globs in (("risk.t2 path", risk.get("t2") or []), ("owner floor", list(floor)),
                         ("risk.irreversible", risk.get("irreversible") or [])):
        hits = _hits(probes, matcher(globs))
        if hits:
            reasons.append(f"scope: {label}: {', '.join(hits[:3])}")
    if reasons:
        return "T2", reasons
    t1 = _hits(probes, matcher(risk.get("t1") or []))
    if t1:
        return "T1", [f"scope: risk.t1 path: {', '.join(t1[:3])}"]
    from evidence import is_prose

    if scope and all(is_prose(str(e).rstrip("/*")) or str(e).startswith("docs/") for e in scope):
        return "T0", ["scope: documentation only"]
    if kind in LOW_RISK_KINDS:
        return "T0", [f"kind: {kind}, no risk path in its scope"]
    return "T1", ["default"]


def changed_lines(files: List[Dict[str, Any]]) -> int:
    """Added plus removed lines, without pure moves (a line removed in one place and added unchanged in another,
    blank lines aside)."""
    added = Counter(t.strip() for f in files for _, t in f["added"] if t.strip())
    removed = Counter(t.strip() for f in files for _, t in f["removed"] if t.strip())
    moved = sum((added & removed).values())
    return sum(added.values()) + sum(removed.values()) - 2 * moved


def diff_tier(files: List[Dict[str, Any]], kind: str, scope: List[str], risk: Dict[str, Any],
              floor_reasons: List[str], gate_lift: List[str]) -> Tuple[str, List[str]]:
    """The tier from the real diff (evidence.diff_files records) and the gate's verdict. floor_reasons: why the
    owner floor holds the landing ([] when it does not); gate_lift: the gate's risk_lift reasons. -> (tier,
    reasons); the scope drift floor is applied here too."""
    from evidence import is_prose, located_test

    # tests and test data (by location) are judged by test integrity (a declared change is T2 through the gate's
    # lift): the tier reads the code the task changes, so a test that names a risky API is no risky change. A
    # helper, a runner or data the tests read is code all the same.
    code = [f for f in files if not located_test(f)]
    paths = sorted({p for f in code for p in (f.get("old"), f.get("new")) if p})
    t2: List[str] = []
    for label, globs in (("risk.t2 path", risk.get("t2") or []), ("dependency file", DEPENDENCY_FILES)):
        hits = _hits(paths, matcher(globs))
        if hits:
            t2.append(f"{label}: {', '.join(hits[:3])}" + (f" (+{len(hits) - 3} more)" if len(hits) > 3 else ""))
    t2 += [f"owner floor: {r}" for r in floor_reasons]
    helpers = sorted(f.get("new") or f.get("old") for f in code if f.get("helper"))
    if helpers:  # it changes what the tests check
        t2.append(f"test helper changed: {', '.join(helpers[:3])}")
    patterns = []
    for p in risk.get("t2_patterns") or []:
        try:
            patterns.append(re.compile(str(p)))
        except re.error:
            t2.append(f"risk.t2_patterns has an invalid regex {str(p)[:60]!r}: treated as a hit")
    for rx in patterns:
        hit = next((f"{f.get('new') or f.get('old')}:{ln}" for f in code for ln, t in [*f["added"], *f["removed"]]
                    if rx.search(t)), None)
        if hit:
            t2.append(f"content pattern {rx.pattern[:40]!r} at {hit}")
    n = changed_lines(code)
    if n > LARGE:
        t2.append(f"{n} changed lines (> {LARGE})")
    t2 += [r for r in gate_lift if r.startswith(T2_LIFTS)]
    if t2:
        tier, reasons = "T2", t2
    else:
        t1 = _hits(paths, matcher(risk.get("t1") or []))
        weak = [r for r in gate_lift if r.startswith("weak evidence")]
        if t1:
            tier, reasons = "T1", [f"risk.t1 path: {', '.join(t1[:3])}"]
        elif weak:
            tier, reasons = "T1", weak
        elif paths and all(is_prose(p) for p in paths):
            tier, reasons = "T0", ["documentation only"]
        elif kind in LOW_RISK_KINDS and n < SMALL:
            tier, reasons = "T0", [f"{kind}, {n} changed lines (< {SMALL}), no risk path or pattern"]
        else:
            tier, reasons = "T1", ["default" if n < SMALL or kind not in LOW_RISK_KINDS
                                   else f"{kind}, {n} changed lines (>= {SMALL})"]
    drift = sorted(p for p in paths if scope and not in_scope(p, scope))
    if drift:  # a floor, not a lift: on Project A's history a one-step lift made T2 the norm (RFC v6 §3.2)
        tier = higher(tier, "T1")
        reasons = [*reasons, f"scope drift (at least T1): {', '.join(drift[:5])}"
                   + (f" (+{len(drift) - 5} more)" if len(drift) > 5 else "") + " outside the declared scope"]
    return tier, reasons


def task_group(task: Dict[str, Any]) -> str:
    """The group a task's cumulative tier counts in: its need, else its brief's batch, else none ("")."""
    p = task["payload"]
    return f"need:{p['need']}" if p.get("need") else (f"batch:{p['batch']}" if p.get("batch") else "")


def same_group(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """Do two tasks count together for the cumulative tier: the same brief's batch, or the same need?"""
    pa, pb = a["payload"], b["payload"]
    return bool((pa.get("batch") and pa.get("batch") == pb.get("batch"))
                or (pa.get("need") and pa.get("need") == pb.get("need")))


def cumulative_tier(tasks: List[Dict[str, Any]], task: Dict[str, Any], own_lines: int = 0) -> Tuple[str, List[str]]:
    """The floor from the task's group (RFC v6 §3.2): every task that shares its brief's batch or its need (a new
    need per task does not make groups of one). The changed lines the group landed or submitted (a parallel lane's
    submit counts before it lands), plus the task's own at submit: SMALL or more -> no T0, more than LARGE -> T2.
    -> (floor, reasons); "T0" with no reasons when the group sets none."""
    if not task_group(task):
        return "T0", []
    group = [t for t in tasks if t["id"] != task["id"] and t["status"] in ("LANDED", "SUBMITTED")
             and same_group(task, t)]
    n = sum(int(t["payload"].get("changed_lines") or 0) for t in group) + int(own_lines or 0)
    if n < SMALL:
        return "T0", []
    floor = "T2" if n > LARGE else "T1"
    names = ", ".join(t["id"] for t in group[:5]) + (f" (+{len(group) - 5} more)" if len(group) > 5 else "")
    return floor, [f"cumulative: its batch and need have {n} changed lines with this task"
                   + (f" ({names} landed or submitted)" if group else "") + f" ({floor} floor)"]


def audit_rate(rate: Any, tier: Optional[str]) -> float:
    try:
        rate = min(1.0, max(0.0, float(rate)))
    except (TypeError, ValueError):
        rate = 0.1
    return round(min(1.0, rate * AUDIT_FACTOR.get(tier or "T1", 1.0)), 4)


def budget(tier: Optional[str], unit_tokens: Any, phase_minutes: Any) -> Tuple[int, float, str]:
    """(output tokens for the task, wall-clock seconds per phase, tier); a task without a tier is T1."""
    tier = tier if tier in TIERS else "T1"
    units, wall = TIERS[tier]
    return int(float(unit_tokens) * units), float(phase_minutes) * 60 * wall, tier
