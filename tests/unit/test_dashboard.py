"""The dashboard (RFC v7 §3): what it says needs the owner, the data file, and the page in a real browser."""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugin" / "_harness"))

import dashboard as dash  # noqa: E402
import engine as eng  # noqa: E402

NOW = 1_798_300_000.0
CHROME = next((p for p in map(shutil.which, ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser"))
               if p), None)


def rec(kind, task, at, run=None, /, **attrs):
    return {"kind": kind, "task_id": task, "run_id": run, "attrs": attrs,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(at))}


def task(tid, status="PENDING", title="", **payload):
    return {"id": tid, "title": title or f"Task {tid}", "status": status, "task_type": "feature", "priority": "Q2",
            "depends_on": payload.pop("deps", []), "created_at": NOW - 9000, "updated_at": payload.pop("at", NOW - 60),
            "owner": None, "payload": payload}


def running(state="RUNNING", reason="", alive=True, lanes=()):
    return {"run": {"id": "R1", "mode": "technical", "state": state, "reason": reason, "plugin_version": "7",
                    "pid": 1, "started_at": NOW - 7200}, "engine_alive": alive, "lanes": list(lanes)}


def lane(tid, phase="implement", since=NOW - 600):
    return {"task": tid, "phase": phase, "attempt": 1, "since": since, "idle_s": 1, "output_tokens": 1, "budget": 9}


class DashboardBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "proj-0123456789"
        self.state.mkdir()

    def data(self, tasks=(), records=(), run=None, now=NOW, **kw):
        return dash.page_data(Path("/x/proj"), list(records), self.state, list(tasks), run, kw.pop("stalled", []),
                              kw.pop("day_usd", 200.0), 2, now, **kw)


class TestNeeds(DashboardBase):
    def test_every_block_is_a_question_in_plain_words(self):
        for kind in [*dash.WORDS, "fail_to_pass"]:
            t = task("a", "BLOCKED", blocked={"kind": kind, "reason": "why <x>", "question": "what now?", "at": NOW - 5})
            n = dash.task_need(t)
            self.assertTrue(n["h"] and n["p"], kind)
            self.assertNotIn("_", n["h"])
            self.assertEqual(bool(n.get("answer")), kind != "spec", kind)
        self.assertEqual(dash.task_need(task("a", "BLOCKED", blocked={"kind": "budget", "reason": "r"}))["quick"], "go on")
        self.assertIsNone(dash.task_need(task("a")))

    def test_a_long_question_is_whole_in_the_details(self):
        words = "word " * 300 + "end"
        n = dash.task_need(task("a", "BLOCKED", blocked={"kind": "question", "reason": "r", "question": words}))
        self.assertTrue(n["p"].endswith("…"))
        self.assertIn("end", n["d"])
        n = dash.task_need(task("a", "BLOCKED", blocked={"kind": "question", "reason": "r", "question": "short?"}))
        self.assertEqual((n["p"], n["d"]), ("short?", ""))

    def test_a_held_landing_says_what_changed_and_how_to_approve(self):
        n = dash.task_need(task("a", "SUBMITTED", owner_wait={"at": NOW, "reasons": [
            "changes the rules that judge: docs/A.md", "not done: AC-2"]}))
        self.assertEqual((n["h"], n["p"], n["cmd"]), ("It changed protected files. Is that OK?", "docs/A.md; AC-2",
                                                      "khoros land --confirm a"))

    def test_the_runs_own_needs(self):
        need = lambda **kw: dash.run_need(running(**kw), NOW)  # noqa: E731
        self.assertIsNone(need())
        self.assertIsNone(dash.run_need({"run": None}, NOW))
        self.assertEqual(need(alive=False)["cmd"], "khoros run resume")
        self.assertIn("Several checks failed", need(state="HALTED", reason="circuit breaker: 3 gate refusals or blocks "
                                                    "in a row", alive=False)["p"])
        self.assertIsNone(need(state="PAUSED", reason="an API rate or usage limit: no new work until 10:00"))
        self.assertEqual(need(state="PAUSED", reason="4 landings since the owner last looked (run.max_landings)")["cmd"],
                         "khoros seen")
        self.assertEqual(need(state="PAUSED", reason="something new")["p"], "something new")
        self.assertIsNone(need(state="DONE", reason="no work left", alive=False))
        self.assertIn("7 min", dash.run_need({**running(), "not_responding_s": 440}, NOW)["p"])

    def test_a_pause_is_known_by_the_engines_own_words(self):
        """The engine's reasons are prose: every mark pause_kind reads must be in the engine's (or login_problem's)
        source, so a changed wording fails here and not on the page."""
        folder = Path(eng.__file__).parent
        source = "".join((folder / f).read_text() for f in ("engine.py", "sandbox.py"))
        source = re.sub(r'"\s*\n\s*(?:\+ )?f?"', "", source)  # strings broken over lines
        marks = {"limit": "an API rate or usage limit", "money": "today's money limit",
                 "main": "commits khoros did not make", "look": "landings since the owner last looked",
                 "questions": "questions wait for the owner", "checkout": "passed the gate and cannot land",
                 "stuck": "nothing can go on", "disk": "MB free in", "login": "Claude login",
                 "version": "the installed Khoros changed"}
        for kind, mark in marks.items():
            self.assertEqual(dash.pause_kind(f"x {mark} y"), kind)
            self.assertIn(mark, source, kind)
            self.assertTrue(kind in dash.QUIET or kind in dash.PAUSES, kind)
        self.assertEqual(dash.pause_kind("?"), "other")

    def test_the_run_comes_first_then_the_longest_wait(self):
        out = dash.needs([task("new", "BLOCKED", blocked={"kind": "question", "question": "?", "at": NOW - 1}),
                          task("old", "BLOCKED", blocked={"kind": "question", "question": "?", "at": NOW - 99}),
                          task("m", "SUBMITTED", land_failure={"at": NOW - 50, "reason": "conflicts in a.py"})],
                         running(alive=False), [{"id": "s", "idle_min": 30, "since": "x"}], NOW)
        self.assertEqual([n["key"] for n in out], ["run", "stall-s", "old", "m", "new"])
        self.assertEqual(out[3]["cmd"], "khoros land m")


class TestData(DashboardBase):
    RECORDS = [rec("task.claimed", "a", NOW - 4000),
               rec("engine.attempt", "a", NOW - 3000, phase="implement", duration_s=990, cost_usd=1.5),
               rec("gate.evidence", "a", NOW - 2700, outcome="refused", durations={"stage1_s": 290}, blocks=["b: x"]),
               rec("review.finding", "a", NOW - 2600, severity="high", claim="c", file="x/y.py"),
               rec("task.blocked", "a", NOW - 2500, kind="question"), rec("task.answered", "a", NOW - 2000, text="yes"),
               rec("task.claimed", "a", NOW - 1900), rec("task.landed", "a", NOW - 1000)]

    def test_a_tasks_history_is_its_stretches_of_time(self):
        h = dash.history(self.RECORDS, ["a", "b"])["a"]
        self.assertEqual([(s[0], s[2] - s[1], s[4]) for s in h["s"]],
                         [("w", 990, "Writing"), ("g", 290, "sent it back"), ("y", 500, "Waited for you")])
        self.assertEqual(h["cl"], [[NOW - 4000, NOW - 2500], [NOW - 1900, NOW - 1000]])
        self.assertEqual([e[1] for e in h["ev"]], ["back", "ask", "answer", "land"])
        self.assertEqual(h["f"], [[NOW - 2600, "high", "c", "y.py"]])

    def test_a_lane_at_work_has_an_open_stretch(self):
        d = self.data([task("a", "CLAIMED")], [rec("task.claimed", "a", NOW - 700)], running(lanes=[lane("a")]))
        t = d["tasks"][0]
        self.assertEqual((t["s"], t["lane"]["step"], t["lane"]["since"]),
                         ([["w", NOW - 600, None, 0, "Writing"]], 0, NOW - 700))
        after = [rec("task.claimed", "a", NOW - 700), rec("engine.attempt", "a", NOW - 100, phase="implement",
                                                        duration_s=500, cost_usd=1)]
        t = self.data([task("a", "CLAIMED")], after, running(lanes=[lane("a")]))["tasks"][0]
        self.assertEqual((t["lane"]["o"], t["s"][-1][:3]), ("Tests", ["g", NOW - 100, None]))
        t = self.data([task("a", "CLAIMED")], after, running(alive=False, lanes=[lane("a")]))["tasks"][0]
        self.assertNotIn("lane", t)  # no engine: nothing is at work

    def test_the_version_changes_with_what_is_shown_and_not_with_the_time(self):
        tasks = [task("a", "CLAIMED")]
        v = lambda now, **kw: re.search(r'khorosData\("(\w+)"', dash.data_file(  # noqa: E731
            self.data(tasks, self.RECORDS, running(lanes=[lane("a")]), now=now, **kw), now)).group(1)
        self.assertEqual(v(NOW), v(NOW + 7))
        self.assertNotEqual(v(NOW), v(NOW, day_usd=0.0))

    def test_an_old_closed_task_keeps_its_totals_only(self):
        old = task("a", "LANDED", at=NOW - 20 * 86400)
        t = self.data([old], self.RECORDS)["tasks"][0]
        self.assertEqual(t["tot"], {"w": 990, "g": 290, "y": 500})
        self.assertNotIn("s", t)

    def test_the_last_day_of_work_stays_however_long_ago(self):
        old = [rec("task.claimed", "a", NOW - 30 * 86400), rec("task.landed", "a", NOW - 30 * 86400 + 900)]
        t = self.data([task("a", "LANDED", at=NOW - 30 * 86400 + 900)], old)["tasks"][0]
        self.assertEqual(t["cl"], [[NOW - 30 * 86400, NOW - 30 * 86400 + 900]])

    def test_pauses_begin_and_end_with_the_engine(self):
        login = "the Claude login expires at 16:10"
        got = dash.pauses([rec("engine.paused", None, NOW - 90, reason=login),
                           rec("engine.paused", None, NOW - 80, reason=login + " (and x)"),
                           rec("engine.running", None, NOW - 50), rec("engine.paused", None, NOW - 9, reason="?")], NOW - 999)
        self.assertEqual(got, [[NOW - 90, NOW - 50, "login"], [NOW - 9, None, "other"]])

    def test_the_newest_reading_of_the_limits_counts_whichever_project_made_it(self):
        self.assertIsNone(dash.limits(self.state))
        other = self.state.parent / "other-0123456789"
        other.mkdir()
        (self.state / "limits.json").write_text("[10, 1, 2, 3, 4]")
        (other / "limits.json").write_text("[20, 5, 6, 7, 8]")
        self.assertEqual(dash.limits(self.state), [20, 5, 6, 7, 8])
        (other / "limits.json").write_text("{broken")
        self.assertEqual(dash.limits(self.state), [10, 1, 2, 3, 4])

    def test_the_other_projects_say_how_much_needs_the_owner(self):
        for name, first in (("new-0123456789", '// {"name": "New", "needs": 2}\n'), ("old-0123456789", None)):
            d = self.state.parent / name
            d.mkdir()
            (d / "dashboard.html").write_text("x")
            if first:
                (d / "dashboard-data.js").write_text(first + "rest")
        got = dash.other_projects(self.state)
        self.assertEqual([(p["name"], p["needs"]) for p in got], [("New", 2), ("old", None)])

    def test_the_data_file_cannot_end_its_script(self):
        text = dash.data_file(self.data([task("a", title="</script><script>alert(1)</script>" + chr(0x2028))]), NOW)
        self.assertNotIn("<", text)
        self.assertNotIn(chr(0x2028), text)
        body = text.split("\n", 1)[1].split(",", 2)[2].rstrip().removesuffix(");")
        self.assertIn("</script>", json.loads(body)["tasks"][0]["title"])

    def test_the_page_asks_nobody_and_runs_only_its_own_script(self):
        page = dash.page_html()
        self.assertNotIn("@@CSP@@", page)
        self.assertRegex(page, r"default-src 'none'; .*script-src 'sha256-[\w+/=]{44}' file:;")
        self.assertNotRegex(page, r"https?://")
        self.assertNotRegex(page, r"\son[a-z]+=\"")
        for call in ("fetch(", "XMLHttpRequest", "WebSocket", "sendBeacon", "location.reload", "eval("):
            self.assertNotIn(call, page)


class TestMeter(unittest.TestCase):
    def test_a_session_reads_both_limits(self):
        m = eng.StreamMeter(lambda: 1.0)
        event = lambda **w: json.dumps({"type": "rate_limit_event", "rate_limit_info": {  # noqa: E731
            "status": "allowed", "unifiedWindows": w}})
        m.feed(event(five_hour={"utilization": 0.155, "resetsAt": 5}))
        self.assertIsNone(m.limits)
        m.feed(event(five_hour={"utilization": 0.155, "resetsAt": 5}, seven_day={"utilization": 0.01, "resetsAt": 7}))
        self.assertEqual(m.limits, [15.5, 5.0, 1.0, 7.0])
        m.feed(event())
        self.assertEqual(m.limits, [15.5, 5.0, 1.0, 7.0])
        self.assertIsNone(m.limited)


@unittest.skipUnless(CHROME, "no Chrome or Chromium here: the page is tested in one where there is")
class TestPageInABrowser(DashboardBase):
    """The page as the owner has it open. script: runs in the page after its first data."""

    def browse(self, data, script="", size="1200,800", policy=False, hash_=""):
        page = dash.page_html()
        if not policy:  # the test's own script is not the page's
            page = re.sub(r"<meta http-equiv=.*?>\n", "", page)
        page = page.replace("</body>", "<script>addEventListener('load',()=>setTimeout(async()=>{const out=[];try{"
                            + script + "}catch(e){out.push('ERROR '+e.message)}const p=document.createElement('pre');"
                            "p.id='result';p.textContent=JSON.stringify(out);document.body.append(p)},1500))</script></body>")
        now = time.time()
        (self.state / "dashboard.html").write_text(page)
        (self.state / "dashboard-data.js").write_text(dash.data_file(data, now))
        with tempfile.TemporaryDirectory() as profile:
            p = subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--no-sandbox", "--no-first-run",
                                f"--user-data-dir={profile}", f"--window-size={size}", "--virtual-time-budget=6000",
                                "--dump-dom", (self.state / "dashboard.html").as_uri() + hash_],
                               capture_output=True, text=True, timeout=90)
        self.assertIn('id="app"', p.stdout, p.stderr[-800:])
        m = re.search(r'<pre id="result">(.*?)</pre>', p.stdout, re.S)
        import html
        return p.stdout, (json.loads(html.unescape(m.group(1))) if m else None)

    def live(self, **kw):
        """A run at work now: one lane, one question."""
        now = time.time()
        tasks = [task("a", "CLAIMED", "The first task"), task("q", "BLOCKED", "The asking task", blocked={
            "kind": "question", "question": "Which one?", "reason": "r", "at": now - 300}), task("n", deps=["a"])]
        records = [rec("task.claimed", "a", now - 700), *kw.pop("records", [])]
        return self.data(tasks, records, running(lanes=[lane("a", since=now - 600)]), now=now, **kw)

    def test_an_update_keeps_typed_text_focus_scroll_and_open_details(self):
        new = self.live(records=[rec("gate.evidence", "a", time.time() - 5, outcome="refused",
                                     durations={"stage1_s": 60}, blocks=["x"])])
        new["tasks"][2]["title"] = "A new title"
        _, out = self.browse(self.live(), "const A=document.querySelector('#app'),q=document.querySelector('textarea');"
                             "q.focus();q.value='half an ans';q.setSelectionRange(4,4);scrollTo(0,150);const y=scrollY;"
                             "let n=0;const seen=new MutationObserver(m=>n+=m.length);"
                             "seen.observe(A,{subtree:true,childList:true,attributes:true,characterData:true});"
                             "for(let i=0;i<10;i++)khorosData('v2',Date.now()/1000," + json.dumps(new).replace("<", "") + ");"
                             "await 0;const first=n;for(let i=0;i<10;i++)khorosData('v2',Date.now()/1000,{});await 0;"
                             "out.push(document.querySelector('textarea')===q,q.value,document.activeElement===q,"
                             "q.selectionStart,scrollY===y&&y>0,first>0&&first<60,n-first,A.innerText.includes('A new title'),"
                             "A.innerText.includes('Sent back by the tests'));", size="1000,500")
        self.assertEqual(out, [True, "half an ans", True, 4, True, True, 0, True, True])

    def test_the_answer_is_a_command_the_shell_reads_as_typed(self):
        _, out = self.browse(self.live(), "let got='';Object.defineProperty(navigator,'clipboard',{value:{writeText:"
                             "async t=>{got=t}}});document.querySelector('textarea').value=" + json.dumps("it's $HOME `x`")
                             + ";document.querySelector('[data-a=\"copy:q\"]').click();await new Promise(r=>setTimeout(r,50));"
                             "out.push(got)")
        words = subprocess.run(["sh", "-c", "khoros() { printf '%s|' \"$@\"; }; " + out[0]], capture_output=True, text=True)
        self.assertEqual(words.stdout, "answer|q|it's $HOME `x`|")

    def test_text_from_a_worker_stays_text(self):
        bad = "<img src=x onerror=\"document.title='owned'\"><script>document.title='owned'</script>'\"&"
        data = self.live()
        for t in data["tasks"]:
            t.update(title=bad, sum=bad, ac=[bad], f=[[1, bad, bad, bad]])
            if t.get("lane"):
                t["lane"].update(says=bad, doing=bad)
        for n in data["needs"]:
            n.update(h=bad, p=bad, d=bad)
        data["name"] = bad
        for view in ("", "#v=work", "#v=ins", "#t=a"):
            dom, out = self.browse(data, "out.push(document.querySelectorAll('#app img,#app script').length,"
                                   "document.title.includes('owned')&&!document.title.includes('<'))", hash_=view)
            self.assertEqual(out, [0, False], view)

    def test_it_works_with_its_policy_and_the_policy_stops_foreign_scripts(self):
        data = self.live(extra="<p>kept</p><img src=x onerror=\"document.body.dataset.owned=1\">")
        dom, out = self.browse(data, "document.body.dataset.owned=1", policy=True, hash_="#v=ins")
        self.assertIsNone(out)  # the test's own inline script did not run
        self.assertIn("kept", dom)
        self.assertNotIn("data-owned", dom)
        dom, _ = self.browse(data, policy=True)
        self.assertIn("One task in progress.", dom)

    def test_every_situation_has_its_sentence_and_fits_a_phone(self):
        now = time.time()
        self.assertEqual(self.data()["run"], None)
        soon = [now - 60, 100, now + 3000, 30, now + 400000]
        full = [now - 60, 15, now + 3000, 30, now + 400000]
        paused = lambda why: running("PAUSED", why, lanes=[])  # noqa: E731
        cases = [(None, None, "All ready work is done."), (running(), full, "Picking the next task."),
                 (running(lanes=[lane("a", since=now - 60), lane("b", since=now - 60)]), full, "Two tasks in progress."),
                 (paused("the Claude login expires at 16:10"), full, "The work is paused."),
                 (paused("an API rate or usage limit: no new work until 15:10"), soon, "Waiting for your Claude limit until 15:10."),
                 (paused("today's money limit is reached"), full, "Today’s spending limit is reached."),
                 (running("HALTED", "circuit breaker: 3 gate refusals or blocks in a row"), full, "The work has stopped."),
                 (running(alive=False), None, "The work has stopped.")]
        for run, lim, says in cases:
            tasks = [task("a", "CLAIMED"), task("b", "CLAIMED")] if run and run["lanes"] else []
            data = self.data(tasks, [], run, now=now)
            data["lim"] = lim
            _, out = self.browse(data, "const w=[];for(const v of ['now','work','ins']){document.querySelector("
                                 "'[data-a=\"view:'+v+'\"]').click();w.push(document.documentElement.scrollWidth<=innerWidth)}"
                                 "document.querySelector('[data-a=\"view:now\"]').click();"
                                 "out.push(document.querySelector('h1').innerText.includes(" + json.dumps(says) + "),...w)",
                                 size="500,900")
            self.assertEqual(out, [True, True, True, True], says)

    def test_the_open_page_reads_the_data_file_again_by_itself(self):
        (self.state / "dashboard.html").write_text("")
        data = json.dumps(self.live()).replace("<", "")
        real, dash.data_file = dash.data_file, lambda *_: (
            "globalThis.N=(globalThis.N||0)+1;khorosData('v'+N,Date.now()/1000,{..." + data + ",name:'read '+N});")
        try:
            _, out = self.browse({}, "const b=document.querySelector('.day');await new Promise(r=>setTimeout(r,4000));"
                                 "out.push(N>=3,document.querySelector('.proj').innerText.startsWith('read '+N),"
                                 "document.querySelector('.day')===b,document.head.querySelectorAll('script').length<2)")
        finally:
            dash.data_file = real
        self.assertEqual(out, [True, True, True, True])

    def test_a_project_at_rest_shows_when_it_last_worked(self):
        at = time.time() - 12 * 86400
        data = self.data([task("a", "LANDED", "The old task", at=at + 900)],
                         [rec("task.claimed", "a", at), rec("task.landed", "a", at + 900)], now=time.time())
        _, out = self.browse(data, "const d=document.querySelector('.day').innerText;out.push(d.includes('Last worked'),"
                             "d.includes('Nothing has run'))")
        self.assertEqual(out, [True, False])
        _, out = self.browse(self.data(now=time.time()), "out.push(document.querySelector('.day').innerText"
                             ".includes('Nothing has run yet'))")
        self.assertEqual(out, [True])

    def test_a_silent_engine_is_no_news_not_work(self):
        _, out = self.browse(self.live(), "khorosData(document.V||'v3',Date.now()/1000-600," +
                             json.dumps({**self.live(), "audits": [1, 0]}).replace("<", "") + ");"
                             "out.push(document.querySelector('h1').innerText.includes('No news from Khoros.'))")
        self.assertEqual(out, [True])


if __name__ == "__main__":
    unittest.main()
