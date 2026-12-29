"""Offline tests for the two update scripts, daily_update.py and update_stats.py.

Run them after changing either script:

    python scripts/test_scripts.py

The tests work on a temporary copy of the repository, so README.md and the other files here are never
changed. They need only the Python standard library and no network: a small local server stands in
for the language model, and any other web request fails the run. Add -v to list every check.
"""
import contextlib
import datetime as dt
import importlib.util
import io
import itertools
import json
import pathlib
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

REPO = pathlib.Path(__file__).resolve().parent.parent
# A made-up preprint. The tests list it first, then upgrade it to a published version.
FIX_ARXIV = "2601.99999"
FIX_TITLE = "Learning to Steer Magnetic Microrobots Through a Test Channel"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def is_svg(text):
    try:
        return ET.fromstring(text).tag.endswith("svg")
    except ET.ParseError:
        return False


def cand(**fields):
    """A candidate paper shaped like the ones the fetch step builds."""
    paper = dict(title="", abstract="", doi="", arxiv="", pmid="", venue="", venue_type="journal", date="2026-11-01",
                 event="", code="", website="", sources=["test"])
    paper.update(fields)
    return paper


class FakeModel:
    """A local stand-in for an OpenAI-compatible API. Chat requests always get the same status and results."""

    def __init__(self, status, results=()):
        self.calls = 0
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # list models
                self.reply(200, {"data": [{"id": "m"}]})

            def do_POST(self):  # chat completion
                self.rfile.read(int(self.headers.get("Content-Length", 0)))  # unread data can reset the connection
                fake.calls += 1
                self.reply(status, {"choices": [{"message": {"content": json.dumps({"results": list(results)})}}]})

            def reply(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def record(title, venue="IEEE Robotics and Automation Letters", kind="journal-article", date=(2026, 11, 20), **more):
    """A Crossref record."""
    return dict({"type": kind, "title": [title], "container-title": [venue] if isinstance(venue, str) else venue,
                 "created": {"date-parts": [list(date)]}}, **more)


def whole_run(du, found, crossref=None, outage=(), verdict="include", section="Control and Navigation", refused=(),
              unregistered=(), link_ok=lambda url: True, model=None, days=10):
    """One complete daily run, main(["run"]), with only the outside world faked: the search returns `found`,
    Crossref answers from `crossref` (DOI -> record), fails for the DOIs in `outage` and refuses to look up the
    titles in `refused`, the DOIs in `unregistered` do not resolve, and the judge gives every paper the same verdict,
    or whatever `model` (prompt -> reply) says.
    Test fixes here rather than on one helper: a helper can pass its own test and still be handed something else in
    production, as happened to the CIS-RAM label."""
    crossref = {doi.lower(): dict(message, DOI=doi) for doi, message in (crossref or {}).items()}
    run = SimpleNamespace(asked=[], lookups=[])

    def get_json(url, **kwargs):
        if "doi.org/api/handles/" in url:
            if url.split("/handles/")[1] in unregistered:
                raise RuntimeError("HTTP 404 from doi.org")
            return {"responseCode": 1}
        path, _, query = url.partition("?")
        if path.endswith("/works"):  # the look-up of listed preprints by title
            title = du.norm_title(urllib.parse.parse_qs(query)["query.title"][0])
            if title in map(du.norm_title, refused):
                raise RuntimeError("HTTP 429 from api.crossref.org")
            near = [(du.title_ratio(du.norm_title(m["title"][0]), title), m) for m in crossref.values()]
            return {"message": {"items": [m for ratio, m in sorted(near, key=lambda x: -x[0]) if ratio > 0.5]}}
        doi = urllib.parse.unquote(path.split("/works/")[1]).lower()
        run.lookups.append(doi)
        if doi in outage or doi not in crossref:
            raise RuntimeError(f"HTTP {503 if doi in outage else 404} from api.crossref.org")
        return {"message": crossref[doi]}

    def chat(system, prompt):
        run.asked.append(prompt)
        if model:
            return model(prompt)
        return json.dumps({"results": [{"id": "c1", "decision": verdict, "section": section, "subgroup": "",
                                        "reason": "ok"}]})

    before = [p.read_text(encoding="utf-8").splitlines() for p in (du.README, du.PROCESSED)]
    summary = du.ROOT / "summary.md"
    real = du.SOURCES, du.get_json, du.link_ok, du.LLM.__dict__["from_env"]
    du.SOURCES = (("test", lambda days: [du.rec(**{"source": "test", **paper}) for paper in found]),)
    du.get_json, du.link_ok = get_json, link_ok
    du.LLM.from_env = staticmethod(lambda: SimpleNamespace(chat=chat, label=lambda: "test judge"))
    du._crossref_failures = 0
    du.NOTES.clear()
    try:
        du.main(["run", "--summary", str(summary), "--days", str(days)])
    finally:
        du.SOURCES, du.get_json, du.link_ok, du.LLM.from_env = real
    readme, log = (p.read_text(encoding="utf-8").splitlines() for p in (du.README, du.PROCESSED))
    run.added = [x for x in readme if x.startswith("- [") and "](#" not in x and x not in before[0]]
    run.logged = [x for x in log if x not in before[1]]
    run.queue, run.notes, run.problems = du.QUEUE.read_text(encoding="utf-8"), list(du.NOTES), du.check_readme()
    run.report = summary.read_text(encoding="utf-8")
    return run


def slow_day(du, first_try_hangs=(), dead=(), answer=1, papers=25):
    """A daily run with the real search code and the real http(), but a fake clock and fake servers: every request
    takes `answer` seconds, the first try of each request to a host in `first_try_hangs` times out, and the hosts
    in `dead` never answer. Returns (minutes it took, papers the judge saw, hosts that answered)."""
    clock, tried, asked, answered = [2e9], set(), [], set()
    items = [{"DOI": f"10.1109/slow.{n}", **record(f"Deep reinforcement learning for magnetic microrobot number {n}")}
             for n in range(papers)]

    def urlopen(req, timeout=60):
        url, host = req.full_url, urllib.parse.urlsplit(req.full_url).hostname
        hangs = any(x in host for x in dead) or (any(x in host for x in first_try_hangs) and (url, req.data) not in tried)
        tried.add((url, req.data))
        clock[0] += min(answer, timeout) if not hangs else timeout
        if hangs or answer > timeout:
            raise TimeoutError("timed out")
        answered.add(host)
        if "model.test" in host:
            asked.append(url)
            reply = {"choices": [{"message": {"content": json.dumps({"results": [{"id": "c1", "decision": "exclude"}]})}}]}
        elif "/works/" in url:
            reply = {"message": next((x for x in items if url.endswith(x["DOI"])), None)}
            if not reply["message"]:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b"Resource not found."))
        elif "crossref" in host:
            reply = {"message": {"items": items if "query.bibliographic" in url else []}}
        else:
            reply = {"results": [], "data": [], "esearchresult": {"idlist": []}}
        return io.BytesIO(json.dumps(reply).encode() if "arxiv" not in host else b'<feed xmlns="http://www.w3.org/2005/Atom"/>')

    real = du.time, urllib.request.urlopen, du.LLM.__dict__["from_env"]
    du.time = SimpleNamespace(time=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    urllib.request.urlopen = urlopen
    du.LLM.from_env = staticmethod(lambda: du.LLM("key", "https://model.test/v1", "m"))
    du._started, du._crossref_failures = clock[0], 0
    du._last_call.clear()
    try:
        du.main(["run"])
    finally:
        du.time, urllib.request.urlopen, du.LLM.from_env = real
        du._started, du._deadline = time.time(), None
        du._last_call.clear()
    return (clock[0] - 2e9) / 60, len(asked), answered


def run_checks(check):
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="awesome-list-tests-"))
    try:
        copy = tmp / "repo"
        shutil.copytree(REPO, copy, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        du = load("daily_update", copy / "scripts" / "daily_update.py")
        us = load("update_stats", copy / "scripts" / "update_stats.py")
        checks(du, us, copy, check)
        whole_run_checks(du, us, copy, check)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def checks(du, us, copy, check):
    # --- a new preprint is listed in its section; later checks upgrade this entry
    fixture = cand(title=FIX_TITLE, arxiv=FIX_ARXIV, venue="arXiv", venue_type="preprint", date="2026-01-15",
                   kind="new", decision="include", section="Control and Navigation")
    done = du.insert({"candidates": [fixture]})
    listed = next((e for e in du.list_entries(du.README) if FIX_ARXIV in e["url"]), None)
    check("insert: a new preprint is listed in its section", len(done["added"]) == 1 and listed is not None)
    if listed is None:
        return  # every later check builds on this entry
    arx, ltitle = FIX_ARXIV, FIX_TITLE
    methods_file = copy / "assets" / "methods.json"
    log0, readme0, queue0, methods0 = (p.read_text(encoding="utf-8")
                                       for p in (du.PROCESSED, du.README, du.QUEUE, methods_file))

    def reset():
        for path, text in ((du.PROCESSED, log0), (du.README, readme0), (du.QUEUE, queue0), (methods_file, methods0)):
            path.write_text(text, encoding="utf-8")

    # --- dates: first online, never in the future
    future = [du.TODAY.year + 1, 1, 1]
    check("date: created beats a later issue date",
          du.crossref_date({"created": {"date-parts": [[2023, 3, 27]]}, "issued": {"date-parts": [[2024, 4]]}})
          == "2023-03-27")
    check("date: published-online is used when present",
          du.crossref_date({"published-online": {"date-parts": [[2025, 4, 25]]},
                            "created": {"date-parts": [[2025, 4, 1]]}}) == "2025-04-25")
    check("date: a future issue date falls back to created",
          du.crossref_date({"issued": {"date-parts": [future[:2]]}, "created": {"date-parts": [[2026, 10, 20]]}})
          == "2026-10-20")

    # --- upgrades need agreeing titles; near misses are queued
    c = cand(title="Thermal Conductivity of Ferrofluids in Rotating Magnetic Fields", doi="10.1016/j.jmmm.2026.1",
             arxiv=arx, venue="Journal of Magnetism and Magnetic Materials")
    fresh, ups, poss = du.split_known([c])
    check("upgrade: a shared arXiv ID with an unrelated title is only a possible upgrade", not ups and poss == [c])
    c = cand(title=ltitle, doi="10.1103/test.123", arxiv=arx, venue="Physical Review E")
    fresh, ups, poss = du.split_known([c])
    check("upgrade: a shared arXiv ID with the same title upgrades", ups == [c])
    du.PROCESSED.write_text(log0 + f"2026-11-01\tinclude\tarxiv:{arx}\tx\n", encoding="utf-8")
    fresh, ups, poss = du.split_known([dict(c)])
    check("upgrade: still found after the arXiv ID was logged again", len(ups) == 1)
    reset()
    c = cand(title=ltitle + ": Part II", doi="10.1109/test.77",
             abstract="We use deep reinforcement learning to steer magnetic microrobots.")
    fresh, ups, poss = du.split_known([c])
    check("upgrade: a near-identical title is queued, not applied", not ups and poss == [c])

    # --- the possible-upgrade path ends in the queue
    done = du.insert(du.judge({"candidates": [dict(c, kind="possible", maybe_upgrade_of=listed["line"])]}))
    check("upgrade: a possible upgrade is queued for a person", len(done["queued"]) == 1
          and "may be the published version" in du.QUEUE.read_text(encoding="utf-8"))
    reset()

    # --- an upgrade switches the link, keeps the arXiv link and keeps the learning-method tag
    want = next(t for t in ("fm", "rl", "dl", "other") if t != us.classify_method(ltitle))
    tags = json.loads(methods0)
    tags[f"arxiv:{arx}"] = want
    methods_file.write_text(json.dumps(tags), encoding="utf-8")
    c = cand(title=ltitle, doi="10.1109/test.4242", arxiv=arx, venue_type="conference", date="2026-10-01",
             venue="2026 IEEE/RSJ International Conference on Intelligent Robots and Systems (IROS)")
    fresh, ups, poss = du.split_known([c])
    done = du.insert(du.judge({"candidates": [dict(u, kind="upgrade") for u in ups]}))
    new = next((e["line"] for e in du.list_entries(du.README) if "10.1109/test.4242" in e["url"]), "")
    check("upgrade: the published version replaces the preprint, arXiv link kept", len(done["upgraded"]) == 1
          and new.startswith(f"- [{ltitle}](https://doi.org/10.1109/test.4242) - IROS 2026.")
          and f"[arXiv](https://arxiv.org/abs/{arx})" in new and listed["line"] not in du.README.read_text(encoding="utf-8"))
    tags = json.loads(methods_file.read_text(encoding="utf-8"))
    check("upgrade: the preprint's learning-method tag is kept",
          tags.get("doi:10.1109/test.4242") == want and tags.get(f"arxiv:{arx}") == want)
    check("upgrade: README is still consistent", du.check_readme() == [])
    reset()

    # --- upgrading a bioRxiv entry keeps the preprint as an extra link
    lines = ["## Control and Navigation", "", "*d*", "",
             "- [Photoacoustic control](https://doi.org/10.1101/2025.08.13.670011) - bioRxiv 2025.08. "
             "[Code](https://github.com/x/y) 🌟", ""]
    c = cand(title="Photoacoustic control", doi="10.1109/MARSS.2024.1", venue="2024 International Conference on "
             "Manipulation, Automation and Robotics at Small Scales (MARSS)", venue_type="conference", date="2024-07-01",
             upgrade_of=lines[4])
    ok = du.upgrade_entry(lines, c)
    new = next(x for x in lines if x.startswith("- "))
    check("upgrade: bioRxiv entry gets the published link first, keeps bioRxiv, code and star", ok
          and new.startswith("- [Photoacoustic control](https://doi.org/10.1109/MARSS.2024.1) - MARSS 2024.")
          and new.endswith("🌟") and "[bioRxiv](https://doi.org/10.1101/2025.08.13.670011)" in new
          and "[Code](https://github.com/x/y)" in new)

    # --- keyword filter: electric motors are not micromotors, deep-learning words are not motors
    for text, hit in (("a convolutional encoder-decoder network", False), ("an autoencoder", False),
                      ("cargo-bearing micromotors", False), ("rotor unbalance of the micromotor", True),
                      ("incremental encoders on the motor shaft", True)):
        check(f"filter: electric-motor rule {'matches' if hit else 'ignores'} '{text}'",
              bool(du.ELECTRIC_MOTOR.search(text)) == hit)
    check("filter: keeps micromotors steered by an encoder-decoder network", du.passes_gate(
        {"title": "Catalytic micromotors navigated by a convolutional encoder-decoder network", "abstract": ""}))
    check("filter: knows microswarms", du.passes_gate(
        {"title": "A Deep Learning-Based Framework for Environment-Adaptive Navigation of Size-Adaptable Microswarms",
         "abstract": ""}))

    # --- hand-written lines in the processed log
    du.PROCESSED.write_text(log0 + "2026-11-24  exclude  10.1234/ABCD.5678  Some blocked paper\n"
                            "2026-11-24 exclude 2601.12345v2 Another blocked paper\n", encoding="utf-8")
    ids, titles = du.load_processed()
    check("log: spaces and an uppercase DOI are accepted", "doi:10.1234/abcd.5678" in ids)
    check("log: a bare arXiv ID with a version is accepted", "arxiv:2601.12345" in ids)
    check("log: a single-space line keeps its full title", du.norm_title("Another blocked paper") in [x for x, _ in titles])
    reset()

    # --- duplicates found in several sources keep the journal DOI over a preprint DOI
    a = cand(title="Learning magnetic microrobot control in flow", doi="10.21203/rs.3.rs-1", venue_type="preprint",
             venue="Research Square")
    b = cand(title="Learning magnetic microrobot control in flow", doi="10.1038/s41467-026-1",
             venue="Nature Communications")
    merged = du.merge([a, b])
    check("merge: the journal DOI is kept", len(merged) == 1 and merged[0]["doi"] == "10.1038/s41467-026-1")

    # --- entry format, links and code detection
    line = ("- [A Title Here](https://doi.org/10.1109/LRA.2025.1) - IEEE RA-L 2025.01. "
            "[Project Page](https://a.github.io/p), [Code](https://github.com/a/b) 🌟")
    m = du.ENTRY_RE.match(line)
    check("format: title, label and extra links parse", m and m["title"] == "A Title Here"
          and m["label"] == "IEEE RA-L 2025.01"
          and [x["kind"] for x in du.LINK_RE.finditer(m["rest"])] == ["Project Page", "Code"])
    line = "- [Some Title](https://doi.org/10.1016/S0140-6736(20)30183-5) - Lancet 2020.02. [code](https://github.com/a/b) 🌟"
    m = du.ENTRY_RE.match(line)
    check("format: a DOI with parentheses parses", m and m["url"].endswith("30183-5")
          and du.DOI_RE.findall(line) == ["10.1016/S0140-6736(20)30183-5"] and du.date_key(line) == (2020, 2))
    c = cand(title="Deep RL for magnetic microrobots", doi="10.1109/LRA.2026.9", venue="IEEE Robotics and Automation Letters",
             date="2026-03-02", arxiv="2601.00001", code="https://github.com/a/b")
    check("format: make_line writes the awesome-lint style", du.make_line(c) ==
          "- [Deep RL for magnetic microrobots](https://doi.org/10.1109/LRA.2026.9) - IEEE RA-L 2026.03. "
          "[arXiv](https://arxiv.org/abs/2601.00001), [code](https://github.com/a/b) 🌟")
    c = cand(title="RL for jellyfish millirobots", doi="10.1007/978-981-95-4897-2_44", venue_type="conference",
             venue="Proceedings of the 4th International Conference on Machine Learning, Cloud Computing and "
                   "Intelligent Mining (MLCCIM2025)", date="2026-06-03")
    check("format: a conference takes the year of the meeting, not of the proceedings",
          " - MLCCIM 2025." in (du.make_line(c) or ""))
    c = cand(title="Robot paper", doi="10.1109/iros.2026.1", venue_type="conference", date="2026-09-01",
             venue="2026 IEEE/RSJ International Conference on Intelligent Robots and Systems (IROS)")
    check("format: an IEEE conference keeps its own year", " - IROS 2026." in (du.make_line(c) or ""))
    check("format: a joint meeting goes by both acronyms", du.short_venue(
        "2026 IEEE International Conference on Cybernetics and Intelligent Systems (CIS) and IEEE International "
        "Conference on Robotics, Automation and Mechatronics (RAM)", "conference") == "CIS-RAM")
    check("format: an acronym may start with a digit", du.short_venue(
        "2025 IEEE International Conference on Manipulation, Manufacturing and Measurement on the Nanoscale (3M-NANO)",
        "conference") == "3M-NANO" and du.short_venue("Any name", "conference", "3M-NANO 2025") == "3M-NANO")
    check("format: a year in brackets is not an acronym", du.short_venue(
        "International Conference on Microrobots (2025)", "conference").startswith("International Conference"))

    # --- a chapter in proceedings that only its book names takes the meeting's name and year (Crossref faked)
    chapter = {"type": "book-chapter", "DOI": "10.1007/978-981-92-3078-5_7",
               "title": ["Magnetic Capsule Trajectory Planning Method Based on Improved Dueling DQN"],
               "container-title": ["Lecture Notes in Mechanical Engineering", "Advances in Bio-inspired System and Robotics"],
               "published-online": {"date-parts": [[2026, 9, 2]]}, "created": {"date-parts": [[2026, 9, 2]]},
               "relation": {"is-part-of": [{"id-type": "doi", "id": "https://doi.org/10.1007/978-981-92-3078-5"}]}}
    book = {"type": "book", "title": ["Advances in Bio-inspired System and Robotics"],
            "subtitle": ["Proceedings of 2025 International Conference on Bio-inspired System and Robotics, Volume 3"]}
    real_get_json = du.get_json
    du.get_json = lambda url, **kw: {"message": book if url.split("/works/")[1].split("?")[0].endswith("3078-5") else chapter}
    try:
        c = cand(title="", doi="10.1007/978-981-92-3078-5_7", venue_type="")
        du.enrich(c)
    finally:
        du.get_json = real_get_json
    check("proceedings: a chapter whose book names the meeting is a conference paper",
          c["venue_type"] == "conference" and " - ICBSR 2025." in (du.make_line(c) or ""))
    check("proceedings: a book that is not proceedings stays a book",
          du.meeting_name({"title": ["Robotics Research"], "subtitle": ["Results of the 2025 Survey"]}) == "")
    check("code: a cited library without a cue is ignored",
          du.code_link("We train with stable-baselines3 (https://github.com/DLR-RM/stable-baselines3).") == "")
    check("code: 'code is available at' counts",
          du.code_link("Code is available at https://github.com/lab/magbot.") == "https://github.com/lab/magbot")
    check("website: link shorteners are refused", du.website_link("Project page: https://bit.ly/abc", author_text=True) == "")

    # --- rewriting the queue keeps a maintainer's own notes
    du.QUEUE.write_text(queue0.rstrip() + "\n\n### Control and Navigation\n\nNote to self: ask the authors about code.\n",
                        encoding="utf-8")
    du.write_queue([], du.readme_structure(readme0.splitlines()))
    check("queue: unrecognised lines are kept", "Note to self: ask the authors about code."
          in du.QUEUE.read_text(encoding="utf-8"))
    reset()

    # --- README check
    check("check: the README passes", du.check_readme() == [])
    label = du.ENTRY_RE.match(listed["line"])["label"]
    bad_line = listed["line"].replace(label, label.split()[0] + " 2099.01", 1)
    du.README.write_text(readme0.replace(listed["line"], bad_line), encoding="utf-8")
    check("check: a future date is caught", any("future" in p for p in du.check_readme()))
    reset()

    # --- language model: a failing API is asked once only, and auto-include needs the strict filter
    papers = [cand(title=f"Deep reinforcement learning for magnetic microrobots {i}", arxiv=f"2611.0000{i}")
              for i in range(4)]
    with FakeModel(500) as fake:
        data = du.judge({"candidates": papers}, du.LLM("k", fake.url, "m"))
    check("model failure: asked once (two tries), then stopped", fake.calls == 2)
    check("model failure: the papers fall back to the queue", all(p["decision"] == "maybe" for p in data["candidates"]))
    loose = cand(title="Smart nanorobots for precise therapy", arxiv="2611.11111",
                 abstract="An overview of intelligent nanorobots.")
    strict = cand(title="Deep reinforcement learning for magnetic microrobot navigation", arxiv="2611.22222")
    accept = [{"id": "c1", "decision": "include", "section": "Control and Navigation", "subgroup": "", "reason": "ok"}]
    with FakeModel(200, accept) as fake:
        du.judge({"candidates": [loose, strict]}, du.LLM("k", fake.url, "m"))
    check("model include: a loose keyword match still waits for review", loose["decision"] == "maybe")
    check("model include: a strict keyword match goes straight in", strict["decision"] == "include")

    # --- adding a paper records its learning method and redraws the charts
    done = du.insert({"candidates": [dict(strict, section="Control and Navigation")]})
    text = du.README.read_text(encoding="utf-8")
    tags = json.loads(methods_file.read_text(encoding="utf-8"))
    check("insert: the learning-method tag is recorded", len(done["added"]) == 1 and tags.get("arxiv:2611.22222") == "rl")
    check("insert: charts and numbers table are redrawn", (copy / "assets" / "learning_methods.svg").exists()
          and "| **Total** |" in text)
    check("badges: every image in the title that lives in the repo is a valid SVG", all(
        is_svg((copy / src).read_text(encoding="utf-8")) for src in re.findall(r"!\[[^\]]*\]\((assets/[^)]+)\)",
                                                                                text.split("\n", 1)[0])))
    check("insert: README is still consistent", du.check_readme() == [])
    reset()

    # --- a quiet day: nothing new, yet the badge and the commit message show that the search ran
    badge_file = copy / "assets" / "last_checked.svg"
    badge_file.write_text("stale", encoding="utf-8")
    msg, summary = copy / "commit.txt", copy / "summary.md"
    before = {p: p.read_text(encoding="utf-8") for p in (du.README, du.QUEUE, du.PROCESSED)}
    real_fetch, real_from_env = du.fetch, du.LLM.__dict__["from_env"]
    du.fetch = lambda days, broad=False: {"date": du.TODAY.isoformat(), "days": days, "broad_filter": broad,
                                          "sources": {"test": "0 (0s)"}, "papers_seen": 0, "candidates": [],
                                          "notes": []}
    du.LLM.from_env = staticmethod(lambda: None)
    try:
        du.main(["run", "--dry-run", "--commit-msg", str(msg)])
        check("quiet day: a dry run changes nothing, not even the badge",
              badge_file.read_text(encoding="utf-8") == "stale" and not msg.exists())
        du.main(["run", "--summary", str(summary), "--commit-msg", str(msg)])
    finally:
        du.fetch, du.LLM.from_env = real_fetch, real_from_env
    badge = badge_file.read_text(encoding="utf-8")
    check("quiet day: the 'last checked' badge shows today",
          f"<title>last checked: {du.TODAY:%Y-%m-%d}</title>" in badge and is_svg(badge))
    check("quiet day: the commit message says nothing was new",
          msg.read_text(encoding="utf-8") == f"Daily check, nothing new ({du.TODAY})\n")
    check("quiet day: the list, the queue and the log stay as they were",
          all(p.read_text(encoding="utf-8") == t for p, t in before.items())
          and "Nothing new today." in summary.read_text(encoding="utf-8"))
    check("rejected papers only: the commit message says the candidates were recorded",
          du.commit_message({"added": [], "upgraded": [], "queued": [], "rejected": [cand(title="x")], "later": []})
          == f"Record reviewed candidates ({du.TODAY})\n")
    reset()

    # --- learning-method classifier
    for title, method in (("Training microrobots to swim by a large language model", "fm"),
                          ("Lyapunov-Constrained DRL for Robust Path Following", "rl"),
                          ("Deep Learning-based 3D Magnetic Microrobot Tracking", "dl"),
                          ("Bayesian optimisation of helical swimmer shape", "other")):
        check(f"method: '{title[:45]}' is {method}", us.classify_method(title) == method)
    check("method: a GAN in the abstract is deep learning", us.classify_method(
        "Sim-to-real image synthesis for microrobots", "We train a Laplacian-pyramid GAN.") == "dl")
    check("method: 'organs' is not read as GAN", us.classify_method("Magnetic microrobots for organs") == "other")


def whole_run_checks(du, us, copy, check):
    methods_file = copy / "assets" / "methods.json"
    paths = (du.README, du.QUEUE, du.PROCESSED, methods_file)
    start = [p.read_text(encoding="utf-8") for p in paths]

    def reset():
        for path, text in zip(paths, start):
            path.write_text(text, encoding="utf-8")

    drl = "Deep reinforcement learning for magnetic microrobot"

    # --- venue labels, from the Crossref record to the README line
    lncs = "Lecture Notes in Computer Science"
    # what real proceedings books call themselves: (title, subtitle) -> label
    books = {
        ("Intelligent Robotics and Applications", "17th International Conference, ICIRA 2024, Xi'an, China, "
         "July 31 – August 2, 2024, Proceedings, Part I"): "ICIRA 2024",
        ("Medical Image Computing and Computer Assisted Intervention – MICCAI 2025", "28th International Conference, "
         "Daejeon, South Korea, September 23–27, 2025, Proceedings, Part IX"): "MICCAI 2025",
        ("Biomimetic and Biohybrid Systems", "14th International Conference, Living Machines 2025, Sheffield, UK, "
         "July 15–18, 2025, Proceedings"): "Living Machines 2025",
        ("Advances in Swarm Intelligence", "15th International Conference on Swarm Intelligence, ICSI 2024, Xining, China, "
         "August 23–26, 2024, Proceedings, Part II"): "ICSI 2024",
        ("25th International Symposium on Measurements and Control in Robotics", "Proceedings of ISMCR 2025"): "ISMCR 2025",
        ("IX Latin American Congress on Biomedical Engineering and XXVIII Brazilian Congress on Biomedical Engineering",
         "Proceedings of CLAIB and CBEB 2024, October 24–28, 2024, Florianópolis, Brazil—Volume 4: Clinical Engineering"):
            "CLAIB-CBEB 2024",
        ("Experimental Robotics", "The 18th International Symposium"): "Experimental Robotics 2026",
        ("Proceedings of the International Conferences on Digital Technology Driven Engineering 2025", ""):
            "International Conferences on Digital Technology Driven Engineering 2025",
        ("Exploring the Future: Emerging Trends in Robotics and AI", "Conference Proceedings of 2025 5th International Joint "
         "Conference on Robotics and Artificial Intelligence"):
            "5th International Joint Conference on Robotics and Artificial Intelligence 2025",
        ("Machine Vision and Robotics", "International Conference on Computational Vision and Robotics - ICCVR-2024"): "ICCVR 2024",
        ("Human-Friendly Robotics 2024", "17th International Workshop on Human-Friendly Robotics"):
            "17th International Workshop on Human-Friendly Robotics 2024",
        ("ABCM Series on Mechanical Sciences", "12th Brazilian Manufacturing Engineering Congress - COBEF"):
            "12th Brazilian Manufacturing Engineering Congress - COBEF 2026",
        ("Mechanism Design for Robotics", "MEDER 2024"): "MEDER 2024",
        ("Automation 2024: Advances in Automation, Robotics and Measurement Techniques", ""): "Automation 2024",
        ("Intelligent Systems and Networks", "Selected Articles from ICISN 2025, Vietnam"): "ICISN 2025",
        ("Proceedings of The 17th Hamlyn Symposium on Medical Robotics 2025", ""): "HSMR 2025",
    }
    topics = iter(("steering in branching vessels", "cargo release under pulsatile flow", "rolling on rough tissue",
                   "docking at a moving target", "crossing a mucus barrier", "gradient climbing in brain ventricles",
                   "retrieval after ophthalmic delivery", "clot removal", "cell sorting on a chip", "biopsy in the bile duct",
                   "lung airway mapping", "tooth canal disinfection", "obstacle avoidance beside electrodes",
                   "stent inspection", "embryo handling", "kidney stone removal", "nerve stimulation", "sperm transport",
                   "wound closure", "tremor compensation", "plaque ablation", "bladder dosing", "retina patching", "bone repair",
                   "eardrum access", "gut sampling", "heat therapy"))
    found, crossref, want = [], {}, {}
    for n, ((title, subtitle), label) in enumerate(books.items()):
        doi, book, paper = f"10.1007/978-3-000-0000{n}-0_7", f"10.1007/978-3-000-0000{n}-0", f"{drl} {next(topics)}"
        found.append(dict(title=paper, doi=doi, venue=lncs, date="2026-02-01"))
        crossref[doi] = record(paper, [lncs, title], "book-chapter", (2026, 2, 1))
        crossref[book] = record(title, lncs, "book", (2026, 2, 1), subtitle=[subtitle] if subtitle else [])
        want[doi] = label
    for doi, venue, event, label in (
            ("10.1109/a.1", "2026 IEEE International Conference on Cybernetics and Intelligent Systems (CIS) and IEEE "
             "International Conference on Robotics, Automation and Mechatronics (RAM)", None, "CIS-RAM 2026"),
            ("10.1109/a.2", "2025 10th International Conference on Robotics and Automation Engineering (ICRAE)", None,
             "ICRAE 2025"),
            ("10.1109/a.3", "2026 10th International Conference on Robotics and Automation Sciences (ICRAS)", None,
             "ICRAS 2026"),
            ("10.1109/a.4", "2026 IEEE International Conference on Robotics and Automation (ICRA)", None, "ICRA 2026"),
            ("10.1145/a.5", "Companion Proceedings of the 21st ACM/IEEE International Conference on Human-Robot Interaction",
             {"acronym": "HRI '26"}, "HRI 2026"),
            ("10.24963/a.6", "Proceedings of the Thirty-Fourth International Joint Conference on Artificial Intelligence",
             {"acronym": "IJCAI-2025"}, "IJCAI 2025"),
            # registered with Crossref years after the meeting
            ("10.52202/a.7", "Advances in Neural Information Processing Systems 35",
             {"acronym": "NeurIPS 2022", "start": {"date-parts": [[2022, 11, 28]]}}, "NeurIPS 2022"),
            ("10.1145/a.11", "Proceedings of the 29th Annual International Conference on Mobile Computing and Networking",
             {"acronym": "ACM MobiCom", "start": {"date-parts": [[2023, 10, 2]]}},
             "29th Annual International Conference on Mobile Computing and Networking 2023"),
            ("10.65109/a.8", "International Joint Conference on Autonomous Agents and Multiagent Systems",
             {"acronym": "AAMAS '04"}, "AAMAS 2004"),
            ("10.1109/a.9", "IECON 2025 – 51st Annual Conference of the IEEE Industrial Electronics Society", None, "IECON 2025"),
            ("10.1117/a.10", "Medical Imaging 2025: Physics of Medical Imaging", None, "Medical Imaging 2025")):
        paper = f"{drl} {next(topics)}"
        found.append(dict(title=paper, doi=doi, venue=venue, date="2026-02-01"))
        crossref[doi] = record(paper, venue, "proceedings-article", (2026, 2, 1), event=event)
        want[doi] = label
    run = whole_run(du, found, crossref)
    for doi, label in want.items():
        line = next((x for x in run.added if f"/{doi})" in x), "(not added)")
        check(f"whole run: label {label}", f"({'https://doi.org/' + doi}) - {label}." in line)
    check("whole run: README is still consistent after many papers", run.problems == [])
    reset()

    # --- a listed preprint finds its published version, whatever the abstract says and however old it is
    plain = "Context-Aware Shared Control for Bimanual Dexterous Handling"  # fails the keyword filter on purpose
    du.insert({"candidates": [cand(title=plain, arxiv="2601.88888", venue="arXiv", venue_type="preprint", kind="new",
                                   date="2026-01-15", decision="include", section="Control and Navigation")]})
    listed = [p.read_text(encoding="utf-8") for p in paths]
    iros = "2026 IEEE/RSJ International Conference on Intelligent Robots and Systems (IROS)"
    run = whole_run(du, [dict(title=plain, doi="10.1109/b.1", venue=iros, venue_type="conference")],
                    {"10.1109/b.1": record(plain, iros, "proceedings-article")})
    want_line = f"- [{plain}](https://doi.org/10.1109/b.1) - IROS 2026. [arXiv](https://arxiv.org/abs/2601.88888)"
    check("whole run: a published version upgrades its preprint although it fails the keyword filter",
          want_line in run.added and "2601.88888) - arXiv" not in du.README.read_text(encoding="utf-8"))
    for path, text in zip(paths, listed):
        path.write_text(text, encoding="utf-8")
    run = whole_run(du, [], {"10.1109/b.1": record(plain, iros.replace("2026", "2025"), "proceedings-article", (2025, 1, 5))})
    check("whole run: a published version no search returns is found by title",
          any(x.startswith(f"- [{plain}](https://doi.org/10.1109/b.1) - IROS 20") for x in run.added))
    for path, text in zip(paths, listed):
        path.write_text(text, encoding="utf-8")
    run = whole_run(du, [dict(title=plain, arxiv="2601.88888", doi="10.1109/b.2")],
                    {"10.1109/b.2": record("Thermal Conductivity of Ferrofluids")})
    check("whole run: a wrong DOI never overwrites a listed preprint", run.added == [] and "Thermal" in run.queue
          and "the titles differ: a new title, or a wrong DOI" in run.queue)
    reset()

    # --- copies on Zenodo, figshare and the like never stand in for the paper, or block it
    title = f"{drl} swarms in coronary vessels"
    copy_ = dict(title=title, doi="10.5281/zenodo.99999999", venue="Zenodo", venue_type="preprint")
    paper = dict(title=title, doi="10.1109/c.1", venue="IEEE RA-L", venue_type="journal")
    known = {"10.1109/c.1": record(title)}
    first = whole_run(du, [copy_], known)
    second = whole_run(du, [copy_, paper], known)
    check("whole run: a repository copy is not listed", first.added == [] and len(first.logged) == 1)
    check("whole run: the paper behind a rejected copy is still added later", len(second.added) == 1
          and "(https://doi.org/10.1109/c.1) - IEEE RA-L 2026.11." in second.added[0])
    reset()
    run = whole_run(du, [copy_, paper], known)
    check("whole run: copy and paper found together give the paper", len(run.added) == 1 and "10.1109/c.1" in run.added[0])
    reset()
    run = whole_run(du, [copy_, dict(title=title, arxiv="2611.44444", venue="arXiv", venue_type="preprint", date="2026-11-09")])
    check("whole run: copy and arXiv version give the arXiv version",
          run.added == [f"- [{title}](https://arxiv.org/abs/2611.44444) - arXiv 2026.11."])
    reset()

    # --- a wrong DOI entered on arXiv
    run = whole_run(du, [dict(title=title, arxiv="2611.44444", doi="10.1109/d.1", venue="arXiv", venue_type="preprint",
                              date="2026-11-09")], {"10.1109/d.1": record("Thermal Conductivity of Ferrofluids")})
    check("whole run: a new arXiv paper with another paper's DOI keeps its own title and link",
          run.added == [f"- [{title}](https://arxiv.org/abs/2611.44444) - arXiv 2026.11."]
          and "Thermal" not in "".join(run.asked + run.logged))
    reset()

    # --- Crossref down: nothing unverified is listed, nothing is lost
    chapter, book = "10.1007/978-3-000-11111-0_2", "10.1007/978-3-000-11111-0"
    known = {"10.1109/c.1": record(title), chapter: record(f"{drl} docking", [lncs, "Some Book"], "book-chapter"),
             book: record("Some Book", lncs, "book", subtitle=["9th International Conference, ICXY 2026, Rome, Italy"])}
    papers = [paper, dict(title=f"{drl} docking", doi=chapter, venue=lncs)]
    run = whole_run(du, papers, known, outage={"10.1109/c.1", book})
    check("whole run: papers wait when Crossref or the parent book cannot be read",
          run.added == [] and run.logged == [] and "wait" in run.queue.lower() and len(run.notes) == 2)
    run = whole_run(du, papers, known)
    check("whole run: they are added once Crossref answers", len(run.added) == 2 and any("- ICXY 2026." in x for x in run.added))
    reset()
    many = [dict(title=f"{drl} {w}", doi=f"10.1109/e.{i}") for i, w in enumerate(("alpha maze", "blood loop", "clamp test",
                                                                                "drug dose", "eel gait", "fin beat"))]
    run = whole_run(du, many, outage={f"10.1109/e.{i}" for i in range(6)})
    check("whole run: an outage is noticed after three failures", len(run.lookups) == 3 and run.logged == [])
    reset()

    # --- one odd paper costs itself, not the day
    run = whole_run(du, [dict(title=title, doi="10.1039/f.1", venue="Soft Matter", venue_type="journal",
                              date=f"{du.TODAY.year + 1}-01-01")])  # not in Crossref, issue dated next year
    check("whole run: a date in the future becomes this month", run.problems == []
          and any(f"- Soft Matter {du.TODAY:%Y.%m}." in x for x in run.added))
    reset()
    lines = du.README.read_text(encoding="utf-8").splitlines()
    first_entry = next(i for i, x in enumerate(lines) if x.startswith("- [") and "](#" not in x)
    kept = list(lines)
    check("add_safely: a change that breaks the README check is undone",
          not du.add_safely(lines, lambda x: x.insert(first_entry, x[first_entry]) or True) and lines == kept)

    # --- "Part II" is not "Part I"
    one, two = (f"Learning-Based Control of Magnetic Microrobots in Pulsatile Flow Part {n}: Simulation" for n in ("I", "II"))
    known = {"10.1002/g.1": record(one, "Small"), "10.1002/g.2": record(two, "Small")}
    whole_run(du, [dict(title=one, doi="10.1002/g.1", venue="Small", venue_type="journal")], known)
    run = whole_run(du, [dict(title=two, doi="10.1002/g.2", venue="Small", venue_type="journal")], known)
    check("whole run: Part II is added although Part I is listed", len(run.added) == 1 and "10.1002/g.2" in run.added[0])
    reset()
    whole_run(du, [dict(title=one, arxiv="2611.55555", venue="arXiv", venue_type="preprint", date="2026-11-09")])
    run = whole_run(du, [dict(title=two, doi="10.1002/g.2", venue="Small", venue_type="journal")],
                    {"10.1002/g.2": record(two, "Small")})
    check("whole run: Part II never overwrites the preprint of Part I", run.added == [] and two in run.queue
          and "2611.55555) - arXiv" in du.README.read_text(encoding="utf-8"))
    reset()

    # --- a queued paper keeps the method its abstract names
    run = whole_run(du, [dict(title="Steering magnetic microrobots", doi="10.1109/h.1", venue_type="journal",
                              abstract="We train a deep neural network to steer magnetic microrobots.")],
                    {"10.1109/h.1": record("Steering magnetic microrobots")}, verdict="maybe")
    check("whole run: a queued paper's learning-method tag is kept for later", "10.1109/h.1" in run.queue
          and json.loads(methods_file.read_text(encoding="utf-8")).get("doi:10.1109/h.1") == "dl")
    reset()

    # --- words in the filter, notices and links
    for title, passes in (("DRL-Based Navigation of Magnetic Microrobots", True), ("RL control of a microrobot swarm", True),
                          ("GAN-based synthesis of magnetic microrobot images", True),
                          ("A PINN for magnetic microrobot dynamics", True),
                          ("Actor-critic steering of helical microrobots", True),
                          ("GaN coils for magnetic microrobots", False), ("RL circuit design for magnetic microrobots", False)):
        check(f"filter: {'keeps' if passes else 'drops'} '{title}'",
              bool(du.passes_gate({"title": title, "abstract": ""}, broad=True)) == passes)
    c = cand(title="A paper", arxiv="2611.66666", venue_type="preprint", website="https://youtu.be/abc")
    check("format: a video is not called a website", "[video](https://youtu.be/abc)" in du.make_line(c))
    for title, abstract, method in (
            ("Skills for helical robots from human demonstrations", "", "rl"),
            ("Tool tracking in OCT", "We benchmark eight deep-learning models.", "dl"),
            ("Field inversion", "A model based on multilayer perceptrons.", "dl"),
            ("Microswimmers learning chemotaxis with genetic algorithms", "Neural networks are evolved.", "other"),
            ("AI-Integrated Microrobots: Recent Advances", "Machine learning and deep learning are reviewed.", "other"),
            ("Deep learning for microrobots: a review", "Reinforcement learning is covered too.", "dl")):
        check(f"method: '{title}' is {method}", us.classify_method(title, abstract) == method)
    title_and_link_checks(du, check, reset)
    several_day_checks(du, us, methods_file, check, reset)
    real_record_checks(du, check, reset)
    two_title_checks(du, check, reset)
    model_checks(du, check, reset)
    by_hand_checks(du, us, check, reset)
    slow_day_checks(du, check, reset)


ARXIV = dict(source="arXiv", venue="arXiv", venue_type="preprint", date="2026-11-09")
JOURNAL = dict(venue="IEEE Robotics and Automation Letters", venue_type="journal")


def title_and_link_checks(du, check, reset):
    # --- titles as Crossref writes them: markup over several lines, formulas, footnote stars
    for raw, clean in (
            ("Control of a Magnetic <i>H</i>\n                    -Shaped Microrobot", "Control of a Magnetic H-Shaped Microrobot"),
            ("<i>Viscotaxis</i>\n  : Microswimmers in gradients", "Viscotaxis: Microswimmers in gradients"),
            ("Magnetic microrobots -a review", "Magnetic microrobots -a review"),
            ("The swimmer <mml:math>\n <mml:mi>C</mml:mi>\n <mml:mi>h</mml:mi>\n<mml:mi>l</mml:mi><mml:mo>\u00a0</mml:mo>"
             "\n<mml:mi>r</mml:mi>\n</mml:math>\n  : forces", "The swimmer Chl r: forces"),
            ("Locomotion via Magnetic Assemblies<sup>*</sup>", "Locomotion via Magnetic Assemblies"),
            ("Active particle navigation (a)", "Active particle navigation"),
            ("Microrobot Path Planning with Informed RRT*", "Microrobot Path Planning with Informed RRT*"),
            ("Microrobot Path Planning with Lazy Theta*", "Microrobot Path Planning with Lazy Theta*")):
        check(f"title: '{clean}'", du.clean_title(raw) == clean)

    # --- which titles name the same paper
    drl = "Deep reinforcement learning for magnetic microrobot"
    for a, b, same in (("navigation with visual feedback", "navigation without visual feedback", False),
                       ("navigation in static vessels", "navigation in dynamic vessels", False),
                       ("steering by supervised learning", "steering by unsupervised learning", False),
                       ("navigation modelling", "navigations modeling", True),
                       ("control in 100 nm channels", "control in 1000 nm channels", False),
                       ("control in micro channels", "control via microchannels", True)):
        check(f"titles: '{a}' and '{b}' are {'the same' if same else 'different'}",
              du.same_words(du.norm_title(f"{drl} {a}"), du.norm_title(f"{drl} {b}")) == same)
    for a, b, same in (("Part I", "Part II", False), ("Part 2", "Part II", True), ("Six-DOF", "6-DOF", True),
                       ("Two-Dimensional", "3D", False), ("Fe₃O₄", "Fe3O4", True)):
        check(f"numbering: '{a}' and '{b}' {'agree' if same else 'differ'}",
              (du.numbering(du.norm_title(a)) == du.numbering(du.norm_title(b))) == same)
    check("titles: 'Part I' is not the start of 'Part II'", not du.same_title(f"{drl} swarms Part I", f"{drl} swarms Part II"))

    # --- Crossref keeps some subtitles apart; without them two papers would look like one
    subs = {f"10.1299/s.{n}": record(drl + "s", subtitle=[f"({s})"]) for n, s in enumerate(("Docking in a clot", "Rolling on skin"))}
    run = whole_run(du, [dict(title=f"{drl}s", doi="10.1299/s.0", **JOURNAL)], subs)
    later = whole_run(du, [dict(title=f"{drl}s: Rolling on skin", doi="10.1299/s.1", **JOURNAL)], subs)
    check("whole run: a subtitle that Crossref keeps apart is part of the title",
          run.added == [f"- [{drl}s: Docking in a clot](https://doi.org/10.1299/s.0) - IEEE RA-L 2026.11."] and len(later.added) == 1)
    reset()

    # --- a link that is not a URL costs itself, not the run
    real_rec = du.rec  # the link comes from the comment field, which only the arXiv search reads
    du.rec = lambda *args, **fields: dict(real_rec(*args, **fields), website="https://[anonymous")
    try:
        run = whole_run(du, [dict(title=f"{drl} docking", arxiv="2611.30001", **ARXIV)], link_ok=du.link_ok)
    finally:
        du.rec = real_rec
    check("whole run: a broken link in a paper costs the link, not the run",
          run.added == [f"- [{drl} docking](https://arxiv.org/abs/2611.30001) - arXiv 2026.11."])
    reset()


def several_day_checks(du, us, methods_file, check, reset):
    drl = "Deep reinforcement learning for magnetic microrobot"
    long_title = f"{drl} navigation through branching coronary vessels under pulsatile flow"
    preprint = dict(title=long_title, arxiv="2611.30002", **ARXIV)

    def readme():
        return du.README.read_text(encoding="utf-8")

    def empty_queue():  # what a person does after reading it
        du.QUEUE.write_text(re.sub(r"\n### .*", "", du.QUEUE.read_text(encoding="utf-8"), flags=re.S) + "\n", encoding="utf-8")

    # --- the same paper with its title written in two ways
    sub, plain = f"{drl}s made of Fe₃O₄ in a flow chamber", f"{drl}s made of Fe3O4 in a flow chamber"
    journal, known = dict(title=plain, doi="10.1109/k.1", **JOURNAL), {"10.1109/k.1": record(plain)}
    other = dict(title=sub, arxiv="2611.30003", **ARXIV)
    run = whole_run(du, [journal, other], known)
    check("whole run: Fe₃O₄ and Fe3O4 on one day give one entry", len(run.added) == 1 and "2611.30003" in run.added[0])
    reset()
    whole_run(du, [journal], known)
    check("whole run: Fe₃O₄ after Fe3O4 adds nothing", whole_run(du, [other], known).added == [])
    reset()
    whole_run(du, [other])
    run = whole_run(du, [journal], known)
    check("whole run: Fe3O4 upgrades the preprint with Fe₃O₄", len(run.added) == 1 and "10.1109/k.1" in run.added[0]
          and "2611.30003) - arXiv" not in readme())
    reset()

    # --- papers whose titles differ by one word are not one paper; the judge and then a person see the second one
    fuzzy = f"{drl} navigation through branching coronary vessels under fuzzy pulsatile flow"
    second, known = dict(title=fuzzy, doi="10.1109/k.2", **JOURNAL), {"10.1109/k.2": record(fuzzy)}
    run = whole_run(du, [second, preprint], known)
    check("whole run: two papers one word apart are both kept", len(run.added) == 1 and "nearly the same title as" in run.queue
          and "2611.30002" in run.queue and len(run.logged) == 2)
    reset()
    run = whole_run(du, [second, preprint], known, verdict="exclude")
    check("whole run: a look-alike title that is off topic does not reach the queue", "nearly the same" not in run.queue)
    reset()
    whole_run(du, [second], known)
    run = whole_run(du, [preprint])
    check("whole run: a preprint one word from a listed paper waits for a person", run.added == [] and "2611.30002" in run.queue
          and "nearly the same title as the listed" in run.queue)
    reset()
    whole_run(du, [second], known)
    run = whole_run(du, [dict(title=long_title, doi="10.1109/k.3", **JOURNAL)], {"10.1109/k.3": record(long_title)})
    check("whole run: two publisher DOIs settle it: the paper is added", len(run.added) == 1 and "10.1109/k.3" in run.added[0])
    reset()
    for a, b in (("Static", "Dynamic"), ("Two-Dimensional", "Three-Dimensional")):
        one, two = (f"{drl} navigation through branching coronary vessels and other {x} Vascular Environments" for x in (a, b))
        whole_run(du, [dict(title=one, arxiv="2611.30004", **ARXIV)])
        run = whole_run(du, [dict(title=two, doi="10.1109/k.4", **JOURNAL)], {"10.1109/k.4": record(two)})
        check(f"whole run: '{b}' never replaces the preprint of '{a}'", run.added == [] and "2611.30004) - arXiv" in readme())
        reset()

    # --- notices and journal covers repeat a title without being the paper
    whole_run(du, [preprint])
    notice = f"Correction to: {long_title}"
    run = whole_run(du, [dict(title=notice, doi="10.1002/k.5", **JOURNAL)], {"10.1002/k.5": record(notice)})
    check("whole run: a correction is not a published version", run.added == run.logged == [] and "Correction" not in run.queue)
    cover = f"{long_title} (Adv. Intell. Syst. 6/2026)"
    run = whole_run(du, [dict(title=cover, doi="10.1002/k.6", **JOURNAL)], {"10.1002/k.6": record(cover)})
    check("whole run: a journal cover is not the paper", run.added == run.logged == [] and "6/2026" not in run.queue)
    reset()

    # --- a wrong DOI on arXiv: list the arXiv version, ask a person once, and leave the DOI free for its own paper
    owner = "Neural network tracking of nanorobots in blood vessels"
    claim, known = dict(preprint, doi="10.1016/k.7"), {"10.1016/k.7": record(owner)}
    first, second = whole_run(du, [claim], known), whole_run(du, [claim], known)
    check("whole run: a wrong DOI: the arXiv version is listed first, and a person is asked the next day",
          len(first.added) == 1 and "2611.30002) - arXiv" in first.added[0] and second.added == []
          and "the titles differ" in second.queue and "claimed-doi:10.1016/k.7" in "".join(second.logged))
    empty_queue()
    third = whole_run(du, [claim], known)
    check("whole run: a wrong DOI: nobody is asked twice", third.logged == [] and "the titles differ" not in third.queue)
    alone = dict(title=owner, doi="10.1016/k.7", **JOURNAL)
    run = whole_run(du, [alone, claim], known)
    check("whole run: a wrong DOI: the paper it belongs to is still added", len(run.added) == 1 and f"[{owner}]" in run.added[0]
          and "arXiv" not in run.added[0])
    reset()
    for order in ([alone, claim], [claim, alone]):
        run = whole_run(du, order, known)
        check(f"whole run: a wrong DOI found with its own paper, {order[0]['venue']} first: both are kept",
              len(run.added) == 1 and f"[{owner}]" in run.added[0] and "arXiv" not in run.added[0]
              and "2611.30002) - arXiv" in run.queue and "carries the DOI of" in run.queue)
        reset()
    whole_run(du, [preprint])
    run = whole_run(du, [alone, claim], known)
    check("whole run: a new title for a listed preprint is a question, not a second entry", run.added == []
          and f"[{owner}]" in run.queue and "the titles differ" in run.queue)
    reset()

    # --- "Part II" with the arXiv ID of "Part I"
    one, two = (f"{drl} swarms, Part {n}: Formation Control" for n in ("I", "II"))
    whole_run(du, [dict(title=one, arxiv="2611.30005", **ARXIV)])
    run = whole_run(du, [dict(title=two, arxiv="2611.30005", doi="10.1109/k.8", **JOURNAL)], {"10.1109/k.8": record(two)})
    check("whole run: a shared arXiv ID does not let Part II replace Part I", run.added == [] and "2611.30005) - arXiv" in readme())
    reset()

    # --- "Part II" on arXiv only, with "Part I" listed as a journal paper: no shared kind of ID to compare
    whole_run(du, [dict(title=one, doi="10.1109/k.13", **JOURNAL)], {"10.1109/k.13": record(one)})
    run = whole_run(du, [dict(title=two, arxiv="2611.30007", **ARXIV)])
    check("whole run: Part II on arXiv is added although Part I is a listed journal paper", len(run.added) == 1)
    reset()

    # --- a possible published version whose DOI does not resolve yet waits for a later run
    whole_run(du, [preprint])
    early = dict(title=fuzzy, doi="10.1109/k.14", **JOURNAL)
    run = whole_run(du, [early], unregistered=["10.1109/k.14"])
    check("whole run: a possible published version waits until its DOI works", run.logged == [] and "10.1109/k.14)" not in run.queue)
    run = whole_run(du, [early], {"10.1109/k.14": record(fuzzy)})
    check("whole run: and then a person is asked", "10.1109/k.14)" in run.queue and "may be the published version" in run.queue)
    reset()

    # --- a possible published version leaves the listed preprint's learning-method tag alone
    whole_run(du, [dict(title="Steering magnetic microrobots", arxiv="2611.30006", abstract="We use reinforcement learning.", **ARXIV)])
    whole_run(du, [dict(title="Magnetic guidance of tiny robots", arxiv="2611.30006", doi="10.1109/k.9", **JOURNAL)],
              {"10.1109/k.9": record("Magnetic guidance of tiny robots")})
    tags = json.loads(methods_file.read_text(encoding="utf-8"))
    check("whole run: a possible published version does not change the preprint's method tag", tags.get("arxiv:2611.30006") == "rl")
    reset()

    # --- the index has one title and Crossref another: compare the second one with the list too
    whole_run(du, [preprint])
    run = whole_run(du, [dict(title=f"{drl} study", doi="10.1109/k.10", **JOURNAL)], {"10.1109/k.10": record(long_title)},
                    refused=[long_title])
    check("whole run: a published version under a garbled title upgrades the preprint", len(run.added) == 1
          and "10.1109/k.10" in run.added[0] and "2611.30002) - arXiv" not in readme())
    reset()
    whole_run(du, [preprint])
    run = whole_run(du, [dict(title="Untitled", doi="10.1109/k.10", **JOURNAL)], {"10.1109/k.10": record(long_title)})
    check("whole run: even when that title would fail the keyword filter", len(run.added) == 1 and "10.1109/k.10" in run.added[0])
    reset()

    # --- a results file from before the bot's own run: never list a title twice, and keep the notes of the fetch
    whole_run(du, [preprint])
    stale = {"candidates": [cand(title=long_title, doi="10.1109/k.11", kind="new")], "notes": ["Crossref was slow."]}
    du.judge(stale)
    stale["candidates"][0]["decision"] = "include"
    done = du.insert(stale)
    check("insert: an old results file does not list a title twice", not done["added"] and "10.1109/k.11" not in readme()
          and any("already listed" in x for x in du.NOTES))
    check("judge: the notes of a separate fetch are kept", "Crossref was slow." in stale["notes"])
    reset()

    # --- a conference paper published in December, before its meeting in January
    sii = f"{du.TODAY.year + 1} IEEE/SICE International Symposium on System Integration (SII)"
    today = (du.TODAY.year, du.TODAY.month, du.TODAY.day)
    run = whole_run(du, [dict(title=long_title, doi="10.1109/k.12", venue=sii, venue_type="conference")],
                    {"10.1109/k.12": record(long_title, sii, "proceedings-article", today)})
    check("whole run: next year's meeting keeps its year and does not break README", len(run.added) == 1
          and f"- SII {du.TODAY.year + 1}." in run.added[0] and run.problems == [])
    chart = (du.ROOT / "assets" / "paper_growth.svg").read_text(encoding="utf-8")
    check("charts: 'counts run to' stays with this year when next year's meeting is listed",
          f">{du.TODAY.year}*<" in chart and f">{du.TODAY.year + 1}<" in chart and f"* {du.TODAY.year} counts run to" in chart)
    reset()

    # --- a queued paper that a person moved to README takes its note along
    whole_run(du, [dict(title=f"{drl} {x}", doi=f"10.1109/m.{x}", **JOURNAL) for x in ("alpha", "omega")],
              {f"10.1109/m.{x}": record(f"{drl} {x}") for x in ("alpha", "omega")}, verdict="maybe")
    text = du.QUEUE.read_text(encoding="utf-8")
    du.QUEUE.write_text("\n".join(x for x in text.splitlines() if not x.startswith(f"- [{drl} omega]")) + "\n", encoding="utf-8")
    du.write_queue([], du.readme_structure(readme().splitlines()))
    left = du.QUEUE.read_text(encoding="utf-8")
    check("queue: a note does not outlive its paper", text.count("  - Found") - left.count("  - Found") == 1 and f"[{drl} alpha]" in left)
    reset()


def real_record_checks(du, check, reset):
    """Records as Crossref and the indexes really give them. Each of these once came out wrong."""
    learned = dict(abstract="We train a deep neural network to steer a magnetic microrobot.")

    # --- titles, dates and labels
    h_shaped = ("Biomimetic Design and Performance Analysis of a Magnetic\n                    <i>H</i>\n"
                "                    \u2010Shaped Microrobot")
    rolling = "Rolling-deformation Motion Characteristics of Magnetorheological Soft Robot"
    medical = "Deep Learning Tracking of Magnetic Microrobots in Cerebral Vessels"
    shelf, embryo = (f"Reinforcement Learning for Magnetic Microrobot {x}" for x in ("Docking on a Shelf", "Handling of Embryos"))
    late = {"issued": {"date-parts": [[2024]]}, "published-print": {"date-parts": [[2024]]}}
    run = whole_run(du, [
        dict(title=h_shaped, doi="10.1002/rob.70177", **learned, **JOURNAL),
        dict(title=rolling, doi="10.3901/jme.2024.21.056", **learned, **JOURNAL),
        dict(title=medical, doi="10.64898/2026.10.25.26366449", venue="bioRxiv", venue_type="preprint"),
        dict(title=shelf, arxiv="2611.31001", venue="IEEE Transactions on Robotics", venue_type="journal", date="2026"),
        dict(title=embryo, arxiv="2610.31003", venue="arXiv", venue_type="preprint", date="2026")],
        {"10.1002/rob.70177": record(h_shaped, "Journal of Field Robotics"),
         "10.3901/jme.2024.21.056": record(rolling, "Journal of Mechanical Engineering", **late),
         "10.64898/2026.10.25.26366449": record(medical, [], "posted-content", (2026, 10, 28), institution=[{"name": "medRxiv"}])})
    for what, line in (
            ("Wiley's hyphen after markup", "- [Biomimetic Design and Performance Analysis of a Magnetic H-Shaped Microrobot]"
             "(https://doi.org/10.1002/rob.70177) - Journal of Field Robotics 2026.11."),
            ("an old issue that was registered years later has only its year",
             f"- [{rolling}](https://doi.org/10.3901/jme.2024.21.056) - Journal of Mechanical Engineering 2024."),
            ("medRxiv is not called bioRxiv", f"- [{medical}](https://doi.org/10.64898/2026.10.25.26366449) - medRxiv 2026.10."),
            ("an arXiv paper that an index files under a journal, with only a year",
             f"- [{shelf}](https://arxiv.org/abs/2611.31001) - arXiv 2026.11."),
            ("an arXiv paper of which an index knows only the year", f"- [{embryo}](https://arxiv.org/abs/2610.31003) - arXiv 2026.10.")):
        check(f"whole run: {what}", line in run.added)
    run = whole_run(du, [], {"10.1109/r.1": record(medical)})
    check("whole run: the published version keeps a link that says medRxiv", run.added == [
        f"- [{medical}](https://doi.org/10.1109/r.1) - IEEE RA-L 2026.11. [medRxiv](https://doi.org/10.64898/2026.10.25.26366449)"])
    reset()

    # --- preprint servers that the script does not know, and publishers with preprints of their own
    ducts, cells = (f"Reinforcement Learning for Magnetic Microrobot {x}" for x in ("Assembly in Ducts", "Sorting of Oocytes"))
    whole_run(du, [dict(title=ducts, doi="10.31224/9001", venue="engrXiv", venue_type="preprint"),
                   dict(title=cells, doi="10.55277/r.2", venue="Some Server", venue_type="preprint")],
              {"10.31224/9001": record(ducts, [], "posted-content"), "10.55277/r.2": record(cells, [], "posted-content")})
    labels = [x.split(" - ")[-1] for x in du.README.read_text(encoding="utf-8").splitlines() if f"[{ducts}]" in x or f"[{cells}]" in x]
    check("whole run: preprints on lesser-known servers are labelled as preprints", sorted(labels) == ["Preprint 2026.11.", "engrXiv 2026.11."])
    run = whole_run(du, [], {"10.1109/r.3": record(ducts), "10.1109/r.4": record(cells)})
    check("whole run: and they switch to the published version", len(run.added) == 2 and run.problems == []
          and "[engrXiv](https://doi.org/10.31224/9001)" in "".join(run.added)
          and "[preprint](https://doi.org/10.55277/r.2)" in "".join(run.added))
    reset()
    reviewed = dict(title=cells, doi="10.7554/elife.99001.1", venue="eLife", venue_type="preprint", date="2026-09-01")
    final = dict(title=cells, doi="10.7554/elife.99001", venue="eLife", venue_type="journal", date="2026-11-20")
    known = {"10.7554/elife.99001.1": record(cells, [], "posted-content", (2026, 9, 1)), "10.7554/elife.99001": record(cells, "eLife")}
    for order in ([reviewed, final], [final, reviewed]):
        run = whole_run(du, order, known)
        check(f"whole run: a publisher's own preprint gives way to its paper, {order[0]['venue_type']} first",
              run.added == [f"- [{cells}](https://doi.org/10.7554/elife.99001) - eLife 2026.11."])
        reset()
    preprint = dict(title=cells, arxiv="2608.31002", **dict(ARXIV, date="2026-08-03"))
    for title in (cells.replace("Oocytes", "Oocyte Cells"), cells.replace("Oocytes", "Human Egg Cells by Size")):
        for kind in ("preprint", "journal"):  # the index may not know that it is a preprint
            whole_run(du, [preprint])
            run = whole_run(du, [dict(reviewed, title=title, venue_type=kind)],
                            {"10.7554/elife.99001.1": record(title, [], "posted-content", (2026, 9, 1))})
            check(f"whole run: a second preprint, '{title[41:]}', is not offered as the published version (index says {kind})",
                  "may be the published version" not in run.queue)
            reset()

    # --- notices and journal covers
    for title, notice in (("Author Correction: Deep learning for magnetic microrobots", True),
                          ("Publisher Correction: Deep learning for magnetic microrobots", True),
                          ("Notice of Removal: Deep learning for magnetic microrobots", True),
                          ("Notice of Violation of IEEE Publication Principles: Deep learning for microrobots", True),
                          ("Corrections to “Learning the Inverse Hitting Problem”", True),
                          ("Errata: Learning to swim", True), ("Guest Editorial Focused Section on Microrobotics", True),
                          ('Supporting Information for "Hierarchical planning with deep reinforcement learning"', True),
                          ("Reply to “Comment on micro- and nanorobots for biofilm eradication”", True),
                          ("Ultrasound-trigged micro/nanorobots for biomedical applications (2/2023)", True),
                          ("Response to Magnetic Fields of Learned Microswimmers", False),
                          ("Comments on Learning in Microrobotics", False),
                          ("Correcting Drift of Magnetic Microrobots by Learning", False),
                          ("Learning gaits of microrobots in 2/3 of a channel", False)):
        check(f"notice: '{title}' is {'a notice' if notice else 'a paper'}", du.is_notice(title) == notice)
    cover, paper = (dict(title=shelf, doi=f"10.1002/aisy.{n}", venue="Advanced Intelligent Systems", venue_type="journal", date=date)
                    for n, date in (("202670949", "2026-07-06"), ("202600923", "2026-10-20")))
    known = {"10.1002/aisy.202670949": record(shelf, "Advanced Intelligent Systems", date=(2026, 7, 6)),
             "10.1002/aisy.202600923": record(shelf, "Advanced Intelligent Systems", date=(2026, 10, 20))}
    line = f"- [{shelf}](https://doi.org/10.1002/aisy.202600923) - Advanced Intelligent Systems 2026.10."
    check("whole run: a journal cover has the title of its paper, but only the paper is listed", whole_run(du, [cover, paper], known).added == [line])
    reset()
    whole_run(du, [dict(title=shelf, arxiv="2611.31001", **ARXIV)])
    run = whole_run(du, [cover], known)
    check("whole run: nor does the cover replace the preprint", run.added == [line + " [arXiv](https://arxiv.org/abs/2611.31001)"])
    reset()
    early, again = (dict(title=shelf, doi=f"10.1109/r.{n}", **dict(JOURNAL, date=date)) for n, date in ((5, "2026-09-03"), (6, "2026-11-20")))
    known = {"10.1109/r.5": record(shelf, date=(2026, 9, 3)), "10.1109/r.6": record(shelf)}
    for order in ([early, again], [again, early]):
        check(f"whole run: of one title under two DOIs the first publication is listed, {order[0]['date']} found first",
              whole_run(du, order, known).added == [f"- [{shelf}](https://doi.org/10.1109/r.5) - IEEE RA-L 2026.09."])
        reset()

    # --- the American Physical Society registers a paper when it is accepted, some weeks before it comes out
    accepted, out = du.TODAY - dt.timedelta(days=40), du.TODAY
    flow = "Learned steering of microswimmers through a street of vortices"
    first = record(flow, "Physical Review Research", date=(accepted.year, accepted.month, accepted.day))
    final = dict(first, **{"published-online": {"date-parts": [[out.year, out.month, out.day]]}})
    whole_run(du, [dict(title=flow, doi="10.1103/zz9z-test", **JOURNAL)], {"10.1103/zz9z-test": first})
    entry = f"- [{flow}](https://doi.org/10.1103/zz9z-test) - Physical Review Research "
    listed = du.README.read_text(encoding="utf-8")
    quiet = whole_run(du, [], {"10.1103/zz9z-test": first})
    silent = whole_run(du, [], {}, outage={"10.1103/zz9z-test"})
    run = whole_run(du, [], {"10.1103/zz9z-test": final})
    check("whole run: a Physical Review paper gets the month in which it came out", entry + f"{accepted:%Y.%m}." in listed
          and quiet.added == quiet.logged == [] and run.added == [entry + f"{out:%Y.%m}."] and run.problems == []
          and entry + f"{accepted:%Y.%m}." not in du.README.read_text(encoding="utf-8"))
    check("whole run: when that look-up fails, nothing changes and nobody is told", silent.added == silent.notes == [])
    by_hand = du.README.read_text(encoding="utf-8").replace(entry + f"{out:%Y.%m}.", f"- [{flow}](https://doi.org/10.1103/zz9z-test) - Phys. Rev. Res. {out:%Y.%m}.")
    du.README.write_text(by_hand, encoding="utf-8")
    old_paper = record(flow, "Physical Review Research", date=(out.year - 1, out.month, 1))
    check("whole run: a venue name corrected by hand stays", whole_run(du, [], {"10.1103/zz9z-test": final}).added == [])
    du.README.write_text(by_hand.replace(f"Phys. Rev. Res. {out:%Y.%m}.", f"Physical Review Research {out.year - 1}.{out:%m}."), encoding="utf-8")
    run = whole_run(du, [], {"10.1103/zz9z-test": old_paper})
    check("whole run: papers that came out long ago are not looked up again", "10.1103/zz9z-test" not in run.lookups)
    reset()


def two_title_checks(du, check, reset):
    """One paper under two titles, and two papers under nearly the same one."""
    drl = "Deep reinforcement learning for magnetic microrobot"

    def readme():
        return du.README.read_text(encoding="utf-8")

    # --- arXiv has the old title, the journal the new one, and one index knows both IDs
    old, new = f"{drl} navigation through branching coronary vessels", "Autonomous endovascular steering of helical microswimmers with a learned policy"
    doi, arxiv = "10.1109/lra.2026.1", "2611.30002"
    on_arxiv, in_journal = dict(title=old, arxiv=arxiv, **ARXIV), dict(title=new, doi=doi, **JOURNAL)
    both = dict(JOURNAL, source="Semantic Scholar", title=new, doi=doi, arxiv=arxiv)
    records = [on_arxiv, dict(on_arxiv, source="OpenAlex"), in_journal, dict(in_journal, source="Crossref"), both]
    merged = [du.merge([du.rec(**{"source": "test", **r}) for r in order]) for order in itertools.permutations(records)]
    check("merge: an index that knows both IDs joins the two records, in any order",
          all([(m["doi"], m["arxiv"], m["title"]) for m in found] == [(doi, arxiv, new)] for found in merged))
    run = whole_run(du, [on_arxiv, in_journal, both], {doi: record(new)})
    check("whole run: such a paper gets one entry, and a person checks the link", run.added == [] and f"[{old}]" not in run.queue
          and run.queue.count(f"- [{new}]") == 1 and f'Semantic Scholar says that it is arXiv {arxiv}, "{old}"' in run.queue)
    reset()

    # --- a preprint that was published under another title: found by the look-up, judged, and then a person decides
    old, new = (f"A swept-back {x} for hydrodynamic cargo delivery" for x in ("design of microswimmer", "microswimmer design"))
    doi, page = "10.1016/j.jfluidstructs.2026.104676", "https://github.com/lab/swept"
    learned = "The shape is found by reinforcement learning."
    known = {doi: record(new, "Journal of Fluids and Structures", abstract="The shape is found by a deep neural network.")}
    whole_run(du, [dict(title=old, doi="10.2139/ssrn.6447087", abstract=f"{learned} Code is available at {page}.", venue="SSRN",
                        venue_type="preprint")], {"10.2139/ssrn.6447087": record(old, [], "posted-content")})
    listed = f"- [{old}](https://doi.org/10.2139/ssrn.6447087) - SSRN 2026.11. [code]({page}) 🌟"
    waiting = (f"- [{new}](https://doi.org/{doi}) - Journal of Fluids and Structures 2026.11. "
               f"[SSRN](https://doi.org/10.2139/ssrn.6447087), [code]({page}) 🌟")
    start = [(p, p.read_text(encoding="utf-8")) for p in (du.README, du.QUEUE, du.PROCESSED)]
    run = whole_run(du, [], known, verdict="exclude")
    check("whole run: an off-topic paper with a title like that of a listed preprint does not reach the queue",
          len(run.asked) == 1 and doi not in run.queue and listed in readme())
    for path, text in start:
        path.write_text(text, encoding="utf-8")
    run = whole_run(du, [], known)
    check("whole run: a preprint published under another title is a question, with a line that is ready to use", listed in readme()
          and run.added == [] and waiting in run.queue.splitlines()
          and f'may be the published version of the listed "{old}" (SSRN 2026.11). If it is the published version, replace' in run.queue)
    tags = json.loads((du.ROOT / "assets" / "methods.json").read_text(encoding="utf-8"))
    check("whole run: and each version has the learning method of its own abstract",
          (tags["doi:10.2139/ssrn.6447087"], tags["doi:" + doi]) == ("rl", "dl"))
    check("whole run: which is asked once", whole_run(du, [], known).logged == [] and du.QUEUE.read_text(encoding="utf-8") == run.queue)
    du.README.write_text(readme().replace(listed, waiting), encoding="utf-8")  # a person says yes, and forgets the queue
    run = whole_run(du, [], known)
    check("whole run: once a person has replaced the line, the question is gone", waiting in readme() and run.problems == run.logged == []
          and doi not in run.queue and "swept-back" not in run.queue)
    reset()
    whole_run(du, [dict(title=old, arxiv="2611.32001", abstract=learned, **ARXIV)])
    run = whole_run(du, [dict(title=new, doi=doi, arxiv="2611.32002", abstract=learned, **JOURNAL)], known)
    check("whole run: two arXiv IDs settle it: a similar title is another paper", len(run.added) == 1 and doi in run.added[0])
    reset()

    old, new = "Fast Online Learning for Coil Control", "Fast Online Learning for Precise Coil Control"
    whole_run(du, [dict(title=old, arxiv="2611.32007", abstract="We steer magnetic microrobots with a neural network.", **ARXIV)])
    start = [(p, p.read_text(encoding="utf-8")) for p in (du.README, du.QUEUE, du.PROCESSED)]
    runs = [whole_run(du, [], {"10.1109/t.4": record(new)}, verdict="exclude") for day in range(2)]
    check("whole run: a new title without a robot in it, and no abstract, is a question for a person, asked once",
          [len(run.logged) for run in runs] == [1, 0] and [run.asked for run in runs] == [[], []] and f"[{old}]" in readme()
          and f"[{new}]" not in readme() and f'published version of the listed "{old}"' in runs[1].queue)
    for path, text in start:
        path.write_text(text, encoding="utf-8")
    du.PROCESSED.write_text(start[2][1] + f"exclude {new}\n", encoding="utf-8")
    check("whole run: unless a person has blocked its title", whole_run(du, [], {"10.1109/t.4": record(new)}).logged == [])
    du.PROCESSED.write_text(start[2][1], encoding="utf-8")
    other = "Extrusion Control with Deep Reinforcement Learning"
    whole_run(du, [dict(title="Ferrofluid Coil Control with Deep Reinforcement Learning", arxiv="2611.32008", **ARXIV)])
    for what, title, doi, more in (("a preprint", new, "10.2139/ssrn.77", dict(venue="SSRN", venue_type="preprint")),
                                   ("a title that is alike in common words only", other, "10.1109/t.5", JOURNAL)):
        run = whole_run(du, [dict(title=title, doi=doi, **more)], {doi: record(title, more["venue"])})
        check(f"whole run: nor is it {what}", run.asked == run.logged == [] and du.best_title_match(
            du.norm_title(title), [e["title"] for e in du.list_entries(du.README)], du.RENAMED)[0] is not None)
    reset()

    one, two = (f"{drl} swarms, Part {n}: Formation Control" for n in ("I", "II"))
    whole_run(du, [dict(title=one, arxiv="2611.32005", **ARXIV)])
    run = whole_run(du, [dict(title=two, doi="10.1109/t.3", arxiv="2611.32006", **JOURNAL)], {"10.1109/t.3": record(two)})
    check("whole run: a waiting paper with its own arXiv ID does not get the links of the other one", run.added == []
          and f"- [{two}](https://doi.org/10.1109/t.3) - IEEE RA-L 2026.11. [arXiv](https://arxiv.org/abs/2611.32006)" in run.queue.splitlines())
    reset()

    # --- papers that wait in NEW_PAPERS.md are known papers too
    one, two = (f"{drl} navigation through branching coronary vessels under {x} flow" for x in ("pulsatile", "fuzzy pulsatile"))
    known = {"10.1109/t.1": record(one), "10.1109/t.2": record(two)}
    whole_run(du, [dict(title=one, doi="10.1109/t.1", **JOURNAL)], known, verdict="maybe")
    run = whole_run(du, [dict(title=one, arxiv="2611.32003", **ARXIV), dict(title=two, arxiv="2611.32004", **ARXIV)])
    check("whole run: a paper like one that waits is queued with a hint, and the same paper is not queued again", run.added == []
          and f'nearly the same title as the waiting "{one}" (IEEE RA-L 2026.11)' in run.queue and "2611.32003" not in run.queue)
    reset()
    tumbling = "Tumbling Magnetic Microrobots for Biomedical Applications", "A Tumbling Magnetic Microrobot System for Biomedical Applications"
    check("titles: 'Microrobots' and 'Microrobot System' are different", not du.same_words(*map(du.norm_title, tumbling)))
    reset()
    titles = ("磁性微型机器人的强化学习", "微型游动机器人的视觉跟踪")
    about = "We train a deep reinforcement learning policy for magnetic microrobot navigation."
    runs = [whole_run(du, [dict(JOURNAL, title=t, doi=f"10.1109/z.{n}", abstract=about)], {f"10.1109/z.{n}": record(t)}) for n, t in enumerate(titles)]
    check("whole run: two papers whose titles have no Latin letters are two papers", [len(run.asked) for run in runs] == [1, 1])
    reset()


def model_checks(du, check, reset):
    """A language model that answers badly costs the paper it was asked about; one that does not answer stops the judging."""
    titles = [f"Deep reinforcement learning for magnetic microrobot {x}" for x in
              ("motion in the stomach", "biopsy inside a tooth", "drug release near the retina", "tracking under the skin", "docking at a stent")]
    papers = [dict(title=title, doi=f"10.1109/o.{n}", **JOURNAL) for n, title in enumerate(titles)]
    good = json.dumps({"results": [{"id": "c1", "decision": "include", "section": "Control and Navigation", "reason": "ok"}]})
    chat, refused = "I would rather not say.", RuntimeError("HTTP 400 from model.test: json_validate_failed")
    down, late = RuntimeError("HTTP 500 from model.test"), RuntimeError("no time left for model.test")
    for what, answers, asked, added in (
            ("one reply without JSON", [good, chat, good, good, good], 5, 4),
            ("one paper refused", [good, refused, good, good, good], 5, 4),
            ("bad replies now and then", [chat, refused, good, chat, chat], 5, 1),
            ("three bad replies in a row", [good, chat, refused, chat], 4, 1),
            ("a word that is not a decision", [good, good.replace("include", "accept"), good, good, good], 5, 4),
            ("an error of the server", [good, down], 2, 1), ("no time left", [good, late], 2, 1)):
        replies = iter(answers)

        def model(prompt):
            answer = next(replies)
            if isinstance(answer, Exception):
                raise answer
            return answer

        run = whole_run(du, papers, {p["doi"]: record(p["title"]) for p in papers}, model=model)
        check(f"model: {what}: {asked} papers asked, {added} added, the others wait", (len(run.asked), len(run.added)) == (asked, added)
              and sum(p["doi"] + ")" in run.queue for p in papers) == 5 - added and "language model" in run.report)
        reset()
    alone = json.loads(good)["results"][0]
    for what, reply in (("without the wrapper", alone), ("in a bare list", [alone]), ("with another id", {"results": [dict(alone, id="1")]})):
        run = whole_run(du, papers[:1], {papers[0]["doi"]: record(titles[0])}, model=lambda prompt: json.dumps(reply))
        check(f"model: a verdict {what} is a verdict", len(run.added) == 1 and run.notes == [])
        reset()


def by_hand_checks(du, us, check, reset):
    """What a person does to the files between two runs."""
    names = ("rolling in a stomach model", "biopsy inside a tooth", "drug release near the retina", "tracking under the skin")
    a, b, c, d = (f"Deep reinforcement learning for magnetic microrobot {x}" for x in names)
    known = {f"10.1109/q.{n}": record(title) for n, title in enumerate((a, b, c, d))}
    paper = {title: dict(title=title, doi=doi, **JOURNAL) for doi, title in zip(known, (a, b, c, d))}
    methods_file = du.ROOT / "assets" / "methods.json"

    def read(path):
        return path.read_text(encoding="utf-8")

    def judged(title, decision, **more):  # one paper from a results file that a person filled in
        return cand(**{**paper[title], "kind": "new", "decision": decision, "section": "Control and Navigation", **more})

    # --- decisions and section names typed by hand
    du.NOTES.clear()
    done = du.insert({"candidates": [judged(a, "Include ", section="control and navigation (41)"), judged(b, "EXCLUDE"), judged(c, "accept")]})
    check("by hand: 'Include ' and 'EXCLUDE' count, and so does a section name with its number", [len(done[k]) for k in
          ("added", "rejected", "queued")] == [1, 1, 0] and f"[{a}]" in read(du.README))
    check("by hand: an unknown decision is reported, and the paper is not logged as rejected",
          c not in read(du.PROCESSED) and any('"accept" is not a decision' in x for x in du.NOTES))
    du.NOTES.clear()
    du.insert({"candidates": [judged(a, "include")]})
    check("by hand: including a listed paper changes nothing, and says so", read(du.README).count(f"[{a}]") == 1
          and any("is in README.md already" in x for x in du.NOTES))
    reset()
    whole_run(du, [paper[a], paper[b]], known, verdict="maybe")
    du.insert({"candidates": [judged(a, "include"), judged(b, "exclude")]})
    check("by hand: papers that the bot has queued meanwhile leave the queue", f"[{a}]" in read(du.README)
          and f"[{b}]" not in read(du.README) and a not in read(du.QUEUE) and b not in read(du.QUEUE))
    reset()
    whole_run(du, [dict(title=a, arxiv="2611.33001", **ARXIV)])
    line = next(x for x in read(du.README).splitlines() if f"[{a}]" in x)
    renamed = dict(title="Autonomous gastric journeys of a tiny helix", doi="10.1109/q.5", arxiv="2611.33001", **JOURNAL)
    queue = whole_run(du, [renamed], {"10.1109/q.5": record(renamed["title"])}).queue
    want = f"- [{renamed['title']}](https://doi.org/10.1109/q.5) - IEEE RA-L 2026.11. [arXiv](https://arxiv.org/abs/2611.33001)"
    du.insert({"candidates": [cand(**dict(renamed, decision="upgrade", maybe_upgrade_of=line))]})
    check("by hand: 'upgrade' accepts a possible published version, and answers the question in the queue", want in queue.splitlines()
          and want in read(du.README).splitlines() and line not in read(du.README) and "10.1109/q.5" not in read(du.QUEUE))
    reset()
    whole_run(du, [paper[c]], known, verdict="maybe")
    du.insert({"candidates": [judged(c, "include", section="Controls")]})
    check("by hand: a section that does not exist keeps the paper in the queue", read(du.QUEUE).count(f"[{c}]") == 1
          and f"[{c}]" not in read(du.README))
    reset()
    results = du.ROOT / "results.json"
    results.write_text(json.dumps({"date": "", "days": 10, "sources": {}, "papers_seen": 1, "candidates": [judged(a, "include")]}), encoding="utf-8-sig")
    du.main(["insert", str(results)])
    check("by hand: a results file saved by Windows PowerShell (with a byte order mark) works", f"[{a}]" in read(du.README))
    reset()

    # --- a waiting paper copied into README: a star as its bullet, at the wrong place, the counts not refreshed
    def numbers():
        text = read(du.README)
        return [int(re.search(p, text, re.M)[1]) for p in (r"^> (\d+) core", r"^- \[Control and Navigation\]\(\S+ \((\d+)\)", r"^\| 2026\*? *\| *(\d+)")]

    whole_run(du, [paper[a]], known, verdict="maybe")
    line, before = next(x for x in read(du.QUEUE).splitlines() if x.startswith(f"- [{a}]")), numbers()
    lines = read(du.README).splitlines()
    heading = lines.index("## Control and Navigation")
    last = max(i for i, x in enumerate(lines[:next(i for i, x in enumerate(lines) if i > heading and x.startswith("## "))]) if x.startswith("- ["))
    lines.insert(last + 1, "* " + line[2:])
    du.README.write_text("\n".join(lines) + "\n", encoding="utf-8")
    run = whole_run(du, [dict(paper[a], doi="", arxiv="2611.33002")], known)  # the same paper turns up on arXiv
    check("by hand: a paper typed into README is sorted and counted by the next run", run.problems == [] and line in read(du.README).splitlines()
          and numbers() == [n + 1 for n in before] and "2611.33002" not in read(du.README))
    check("by hand: and it leaves the queue", a not in run.queue and "had been edited by hand" in run.report)
    after = read(du.README)
    check("by hand: the run after that changes nothing", whole_run(du, [], known).notes == [] and read(du.README) == after)
    du.README.write_text(after.replace(line + "\n", ""), encoding="utf-8")
    whole_run(du, [], known)
    check("by hand: a paper taken out of README is no longer counted", numbers() == before)
    lines = read(du.README).splitlines()
    oldest = next(i for i, x in enumerate(lines) if x.startswith("## Locomotion")) - 2  # the last entry of the section before it
    year = int(re.search(r" - .+? (\d{4})(?:\.\d\d)?\.", lines[oldest])[1])

    def in_table(y):
        return int(re.search(rf"^\| {y}\*? *\| *(\d+)", read(du.README), re.M)[1])

    counts = in_table(year), in_table(year - 1)
    lines[oldest] = re.sub(rf" {year}(?=(?:\.\d\d)?\.)", f" {year - 1}", lines[oldest])
    du.README.write_text("\n".join(lines) + "\n", encoding="utf-8")
    whole_run(du, [], known)
    check("by hand: a corrected year reaches the numbers table", (in_table(year), in_table(year - 1)) == (counts[0] - 1, counts[1] + 1))
    reset()

    # --- wherever in its section a person puts an entry, with or without its bullet, note and blank lines
    entries = [f"- [{x}](https://doi.org/10.1109/{x}) - {label}." for x, label in (("a", "X 2026.05"), ("b", "IROS 2026"), ("c", "X 2025.01"))]
    section, typed = ["## Some Section", "", "*Its description.*", "", *entries, "", "---", "", "## Next", "", "Text."], "[new](https://doi.org/10.1109/n) - X 2026.01."
    want, wrong = section[:5] + [f"- {typed}"] + section[5:], []
    for bullet, at, above, below, note in itertools.product(("- ", "* ", "+ ", " - ", "-", "– ", "• ", "1. ", ""), range(1, 9), ([], [""]), ([], [""]), (
            [], ["  - Found 2026-12-20 in arXiv. Suggested: Some Section. Why: ok (keyword rules)"])):
        lines = section[:at] + above + [bullet + typed] + note + below + section[at:]
        us.tidy(lines)
        if lines != want:
            wrong.append((bullet, at, above, below, note))
    check("by hand: an entry may be typed anywhere in its section", wrong == [])
    lines = section[:4] + [entries[2], "  - A remark.", "- [Cannot be read](https://doi.org/10.1109/x), 2026", entries[0], entries[1], ""]
    us.tidy(lines)
    check("by hand: a remark moves with its entry, and an entry that cannot be read keeps its place", lines == section[:4] + [
        entries[0], "- [Cannot be read](https://doi.org/10.1109/x), 2026", entries[1], entries[2], "  - A remark.", ""])
    for name, text in (("the README", read(du.README)), ("a section with a line in italics below it", "\n".join(section[:8] + ["*See also this.*", ""]))):
        lines = text.splitlines()
        us.tidy(lines)
        check(f"by hand: {name} stays as it is when it is in order", lines == text.splitlines())

    # --- forms that a person may use, and that the bot must understand
    def typed_in(*new, below="## Control and Navigation"):
        text = read(du.README)
        assert f"\n{below}\n" in text
        du.README.write_text(text.replace(f"\n{below}\n", "\n".join(["", below, "", *new, ""]), 1), encoding="utf-8")

    line = f"- [{a}](https://doi.org/10.1109/q.0) - IEEE RA-L 2026.11."
    for bullet in ("-", "– ", "* ", "• ", "1. "):
        typed_in(bullet + line[2:])
        run = whole_run(du, [dict(title=a, arxiv="2611.33002", **ARXIV), paper[a]], known)
        check(f"by hand: '{bullet}[' is an entry, so the paper is not new", run.logged == run.problems == [] and read(du.README).count(a) == 1
              and line in read(du.README).splitlines())
        reset()
    for link in ("https://doi.org/10.48550/arXiv.2611.33001", "https://arxiv.org/html/2611.33001v2", "https://arxiv.org/pdf/2611.33001"):
        typed_in(f"- [{a}]({link}) - arXiv 2026.11.")
        run = whole_run(du, [paper[a]], known)
        check(f"by hand: a preprint linked as {link[8:27]} is switched to its published version", read(du.README).count(a) == 1
              and f"{line} [arXiv](https://arxiv.org/abs/2611.33001)" in read(du.README).splitlines() and len(run.notes) == 1)
        reset()
    typed_in("## Safety", "", "### Theory", "", "- [T1](https://doi.org/10.1109/t1) - X 2023.05.", "- [T2](https://doi.org/10.1109/t2) - X 2026.05.", "",
             "### Practice", "", "- [P1](https://doi.org/10.1109/p1) - X 2022.05.", "- [P2](https://doi.org/10.1109/p2) - X 2026.08.", "", "## More", "")
    check("by hand: groups under '###' stay apart, each in order", whole_run(du, [], known).problems == [] and "\n".join([
        "#### Theory", "", "- [T2](https://doi.org/10.1109/t2) - X 2026.05.", "- [T1](https://doi.org/10.1109/t1) - X 2023.05.", "",
        "#### Practice", "", "- [P2](https://doi.org/10.1109/p2) - X 2026.08.", "- [P1](https://doi.org/10.1109/p1) - X 2022.05.", ""]) in read(du.README))
    reset()
    typed_in("## Safety", "", "### Theory", "", "- [T](https://doi.org/10.1109/t) - X 2023.05.", "",
             "### Practice", "", "- [P](https://doi.org/10.1109/p) - X 2026.08.", "", "## More", "")
    check("check: groups under '###' need no common order", du.check_readme() == [])
    reset()
    for what, about in (("with a plain description", ["Learning to avoid harm.", ""]), ("without a description", [])):
        typed_in("## Safety", "", *about, "- [One](https://doi.org/10.1109/one), X 2026.05.", "- [Two](https://doi.org/10.1109/two) - X 2026.04.",
                 "- [Two](https://doi.org/10.1109/two) - X 2026.04.", "", "## More", "")
        run = whole_run(du, [paper[a]], known, section="Safety")
        check(f"by hand: a new section {what} is checked like the others, and used", len(run.problems) == 2
              and f"- Safety: {about[0] if about else 'Papers.'}" in run.asked[0] and [s for s in du.readme_structure(read(du.README).splitlines())
              if s[0] == "Contents"] == [] and read(du.README).index("## Safety") < read(du.README).index(a) < read(du.README).index("## More"))
        reset()

    typed_in("## Safety", "", "*Learning to avoid harm.*", "", "- [See also](#contents)", line, "", "## More", "")
    run = whole_run(du, [paper[b]], known, section="Safety")
    check("by hand: a link to another section does not hide a section", len(run.problems) == 1 and "- Safety: Learning to" in run.asked[0]
          and read(du.README).index("## Safety") < read(du.README).index(b) < read(du.README).index("## More"))
    reset()

    typed_in("## Lectures and Other Lists", "", "- [Small-Scale Robotics](https://www.youtube.com/watch?v=abc) - ETH Zurich 2025.",
             "- [Awesome Soft Robotics](https://github.com/lab/awesome-soft-robotics)", "- [MARSS](https://marss-conference.org), every summer", "",
             "## News", "", f"- 2026-12-20: our paper [{b}](https://doi.org/10.1109/q.1) is out.",
             f"- [{c}](https://doi.org/10.1109/q.2) is out too.", "", "## More", "", below="## Surveys and Perspectives")
    run = whole_run(du, [paper[b], paper[c]], known)
    check("by hand: news and a list of other things are left alone, and a paper in the news is still new", run.problems == []
          and len(run.added) == 2 and not re.search("^- (Lectures|News)", run.asked[0], re.M))
    reset()

    # --- a group in a section whose other papers are in none
    for group, order in (("", (a, b, "#### Underwater", d)), ("underwater", (a, "#### Underwater", b, d))):
        typed_in(line, "", "### Underwater", "", f"- [{d}](https://doi.org/10.1109/q.3) - IEEE RA-L 2026.10.", "", "## More", "")
        run = whole_run(du, [paper[b]], known, model=lambda prompt: json.dumps({"results": [{"id": "c1", "decision": "include",
                        "section": "Control and Navigation", "subgroup": group, "reason": "ok"}]}))
        places = [read(du.README).index(x) for x in order]
        check(f"by hand: a new paper goes {'to a group that the judge names' if group else 'above the groups if the judge names none'}",
              places == sorted(places) and run.problems == [] and "Subgroups: Underwater; none of these." in run.asked[0])
        reset()
    typed_in(f"- [{a}](https://arxiv.org/abs/2611.33001) - arXiv 2026.10.", "", "### Underwater", "",
             f"- [{d}](https://doi.org/10.1109/q.3) - IEEE RA-L 2026.10.", "", "## More", "")
    whole_run(du, [paper[a]], known)
    check("by hand: a preprint in no group stays in none when its published version comes",
          read(du.README).index(f"[{a}](https://doi.org/10.1109/q.0)") < read(du.README).index("#### Underwater"))
    reset()

    # --- one paper twice, and two papers on one line
    typed_in(f"- [{a}](https://doi.org/10.1109/q.0) - IEEE RA-L 2026.11.", "", "## More", "", f"- [{a}](https://arxiv.org/abs/2611.33002) - arXiv 2026.10.")
    check("check: one title on two lines is reported", [x.partition(": ")[2] for x in du.check_readme() if a in x] == [
        f'"{a}" is also listed on line {read(du.README).splitlines().index(line) + 1}'])
    reset()
    typed_in("*Steering.*", "", f"- [{a.title()}](https://ieeexplore.ieee.org/document/1) - IEEE RA-L 2026.11.", "", "## More", "",
             f"- [{a}](https://arxiv.org/abs/2611.33001) - arXiv 2026.10.")
    shutil.copy(du.README, du.ROOT / "before.md")
    whole_run(du, [], {"10.1109/q.0": record(a.title())})
    check("by hand: nor does it hold up the update when the bot switches one of them and its title is spelled in another way",
          f"[{a.title()}](https://doi.org/10.1109/q.0)" in read(du.README) and len(du.check_readme()) == 1
          and du.check_readme(str(du.ROOT / "before.md")) == [])
    reset()
    for gap in (" ", ""):
        typed_in(f"{line}{gap}- [{b}](https://doi.org/10.1109/q.1) - IEEE RA-L 2026.10.")
        check(f"check: two entries on one line are reported, with {len(gap)} spaces between them", len(whole_run(du, [], known).problems) == 1
              and "two entries on one line" in du.check_readme()[0])
        reset()
        joined = f"- [{a}](https://arxiv.org/abs/2611.33001) - arXiv 2026.11.{gap}- [{b}](https://doi.org/10.1109/q.1) - IEEE RA-L 2026.10."
        typed_in(joined)
        run = whole_run(du, [paper[a], paper[b]], known)
        check("by hand: and neither is lost or listed again, also when one is published", joined in read(du.README).splitlines()
              and run.asked == run.logged == [] and [read(du.README).count(title) for title in (a, b)] == [1, 1])
        reset()
    typed_in(f"- [{a}](https://arxiv.org/abs/2611.33001) - arXiv 2026.13.", "", "## More", "", f"- [{a}](https://arxiv.org/abs/2611.33001) - arXiv 2026.11.")
    shutil.copy(du.README, du.ROOT / "before.md")
    whole_run(du, [paper[a]], known)
    check("by hand: a paper listed twice, once with month 13, does not hold up its published version",
          "(https://doi.org/10.1109/q.0)" in read(du.README) and du.check_readme(str(du.ROOT / "before.md")) == [])
    reset()
    for remark in (" - released in 2026", ", [project page](https://lab.org/x) - with a video."):
        typed_in(f"{line} [code](https://github.com/lab/code){remark} 🌟")
        check(f"check: but a remark behind a link is not a second entry, '{remark[-12:]}'", whole_run(du, [], known).problems == [])
        reset()

    # --- a remark below an entry in README
    whole_run(du, [dict(title=a, arxiv="2611.33001", **ARXIV)])
    before = next(x for x in read(du.README).splitlines() if f"[{a}]" in x)
    du.README.write_text(read(du.README).replace(before, f"{before}\n  - Ask the lab.\n    Its code is promised."), encoding="utf-8")
    whole_run(du, [paper[a]], known)
    check("by hand: a remark in README stays with its paper when the published version comes",
          f"{line} [arXiv](https://arxiv.org/abs/2611.33001)\n  - Ask the lab.\n    Its code is promised.\n- [" in read(du.README))
    reset()
    for remark in ("  - Ask the lab.", " - Ask the lab."):
        typed_in("## Safety", "", "*Learning to avoid harm.*", "", line, remark, "", "## More", "")
        run = whole_run(du, [paper[b]], known, section="Safety")
        check(f"by hand: a new paper does not come between an entry and its remark, '{remark[:4]}'",
              f"{line}\n{remark}\n- [{b}](" in read(du.README) and run.problems == [])
        reset()
    for remark in (f"  - [{b}](https://doi.org/10.1109/q.1)", f"  - See also [{b}](https://doi.org/10.1109/q.1), 2026.",
                   f"  - [{b}](https://doi.org/10.1109/q(26)2026-1)"):
        typed_in(line, remark)
        run = whole_run(du, [paper[b]], known)
        check(f"by hand: a paper that is only mentioned in a remark can still be added, '{remark[:7]}'",
              len(run.added) == 1 and run.problems == [])
        reset()
    for indent in ("  - ", "\t* ", " 1. ", "  "):
        typed_in(line, f"{indent}[{b}](https://doi.org/10.1109/q.1) - IEEE RA-L 2026,11.")
        run = whole_run(du, [paper[b]], known)
        check(f"by hand: an entry with a slip in it is reported, not listed again, after {indent!r}", not run.added and len(run.problems) == 1)
        reset()

    # --- slips in or near Contents, which has the counts in it, do not hold up the updates
    for what, old, new in (("a line in italics under Contents", "## Contents\n", "## Contents\n\n*Newest first.*\n"),
                           ("a space before a heading", "\n## Surveys and Perspectives\n", "\n ## Surveys and Perspectives\n")):
        du.README.write_text(read(du.README).replace(old, new, 1), encoding="utf-8")
        shutil.copy(du.README, du.ROOT / "before.md")
        run, problems = whole_run(du, [paper[a]], known), []
        with contextlib.suppress(SystemExit):
            du.main(["check", "--before", str(du.ROOT / "before.md")])
            problems = du.check_readme()
        check(f"by hand: {what} does not hold up the update", len(run.added) == 1 and run.problems == problems == []
              and "\n## Surveys and Perspectives\n" in read(du.README) and us.numbers_fit(read(du.README).splitlines()))
        reset()

    # --- a corrected learning method, on a day without news
    def methods_row():
        return re.search(r"^\| 2026\*? .*$", read(du.README), re.M)[0].split("|")[4:6]

    before, tags = methods_row(), json.loads(read(methods_file))
    key = next(k for x in du.list_entries(du.README) for k in us.entry_keys(x["line"]) if " 2026." in x["line"] and tags.get(k) == "rl")
    methods_file.write_text(json.dumps(dict(tags, **{key: "dl"})), encoding="utf-8")
    whole_run(du, [], known)
    after = [int(before[0]) - 1, int(before[1]) + 1]
    check("by hand: a corrected learning method reaches the numbers table", [int(n) for n in methods_row()] == after)
    row = re.search(r"^\| 2026\*? .*$", read(du.README), re.M)[0]
    for what, cell in (("deleted from", "  "), ("spoiled in", " 6x ")):
        du.README.write_text(read(du.README).replace(row, row.replace(row.split("|")[2], cell, 1)), encoding="utf-8")
        whole_run(du, [], known)
        check(f"by hand: a number {what} that table comes back", row in read(du.README).splitlines())
    reset()
    row = re.search(r"^\| 2026\*? .*$", read(du.README), re.M)[0]
    talks = "\n## Talks\n\n| Year | Talks |\n| ---- | ----: |\n| 2026 | 3 |\n\n## Surveys and Perspectives\n"
    for what, old, new in (("another table with years in it", "\n## Surveys and Perspectives\n", talks),
                           ("a numbers table without its end mark", f"{row}\n", f"{row.replace(row.split('|')[2], ' 7 ', 1)}\n")):
        text = read(du.README).replace(old, new)
        assert text != read(du.README)
        du.README.write_text(text if new == talks else text.replace(us.TABLE_END + "\n", ""), encoding="utf-8")
        whole_run(du, [], known)
        text = re.sub(r"Last updated: \S+", "Last updated: 2026-01-02.", read(du.README))
        du.README.write_text(text, encoding="utf-8")
        whole_run(du, [], known)
        check(f"by hand: {what} does not move the 'Last updated' date every day", read(du.README) == text)
        reset()

    # --- a waiting paper moved to README on a day without news, but its note forgotten
    du.QUEUE.write_text(f"{read(du.QUEUE).partition(chr(10) + '### ')[0].rstrip()}\n\n### Control and Navigation\n\n"
                        "  - Queued again on 2026-11-30. Suggested: Control and Navigation. Why: ok (manual review)\n", encoding="utf-8")
    typed_in(line)
    check("queue: a note whose paper was moved goes, and an empty section with it", whole_run(du, [], known).queue.endswith(f"\n\n{du.EMPTY_QUEUE}\n"))
    reset()

    du.QUEUE.write_text(f"{read(du.QUEUE).partition(chr(10) + '### ')[0].rstrip()}\n\n* {line[2:]}\nAsk the lab.\n", encoding="utf-8")
    check("queue: a paper typed above the first heading gets one", whole_run(du, [paper[a]], known).queue.endswith(
        f"\n\n### Unsorted\n\n{line}\nAsk the lab.\n") and du.EMPTY_QUEUE not in read(du.QUEUE))
    reset()

    # --- a long look-back while Crossref is down: the daily run would not find those papers again
    for days, said in ((60, True), (10, False)):
        run = whole_run(du, [paper[a]], known, outage=("10.1109/q.0",), days=days)
        check(f"run with days={days}: skipped papers {'need another such run' if said else 'come back by themselves'}",
              run.logged == [] and (f"Run the workflow with days={days} once more" in run.report) == said)
        reset()

    # --- a mistake that the bot cannot correct is reported, but does not hold up the updates
    wrong, earlier = "- [A Paper Typed by Hand](https://doi.org/10.1109/q.9), IEEE RA-L 2026.05.", du.ROOT / "before.md"
    text = read(du.README).replace("## Control and Navigation\n", f"## Control and Navigation\n\n{wrong}\n").replace(
        "\n\n## Locomotion", f"\n{wrong.replace('q.9', 'q.7')}\n\n## Locomotion")  # one at the top, one at the end
    du.README.write_text(text, encoding="utf-8")
    earlier.write_text(text, encoding="utf-8")

    def exit_code(*args):
        try:
            du.main(["check", *args])
        except SystemExit as e:
            return e.code

    run = whole_run(du, [paper[b]], known)
    check("by hand: a wrong line does not hold up the update", len(run.added) == 1 and exit_code("--before", str(earlier)) == 0)
    check("by hand: it is reported, and the plain check fails", run.report.count("README.md, line") == 2 and exit_code() == 1)
    typed = dict(title=c, doi="10.1109/q.9", **JOURNAL)
    run = whole_run(du, [typed], {"10.1109/q.9": record(c)})
    done = du.insert({"candidates": [cand(**dict(typed, kind="new", decision="include", section="Control and Navigation"))]})
    check("by hand: the paper on a line that cannot be read is not new", not run.added and "changed nothing" not in run.report)
    check("by hand: nor is it when a person judges it", done["added"] == done["queued"] == [] and f"[{c}]" not in read(du.README))
    text = read(du.README)
    for bullet in ("- ", "* ", " - ", "-", "• ", "1. ", ""):
        du.README.write_text(text.replace(wrong, f"{wrong}\n{bullet}{wrong[2:].replace('Typed', 'Written')}"), encoding="utf-8")
        check(f"check: a new mistake still stops the update, in a line that starts with '{bullet}['", exit_code("--before", str(earlier)) == 1)
    reset()

    # --- remarks in NEW_PAPERS.md stay with their papers
    whole_run(du, [paper[a], paper[b]], known, verdict="maybe")
    text = read(du.QUEUE)
    found = {t: next(x for x in text.splitlines() if x.startswith(f"- [{t}]")) for t in (a, b)}
    notes = {t: text.splitlines()[text.splitlines().index(x) + 1] for t, x in found.items()}
    head = text.partition("\n### ")[0]
    du.QUEUE.write_text(f"{head}\n### Control and Navigation\n\nAsk the lab first.\n\n{found[a]}\n{notes[a]}\n  - Read it: strong results.\n"
                        f"    See figure 3.\n\nIts code is promised for spring.\n{notes[b]}\n* {found[b][2:]}\nNot sure.\n", encoding="utf-8")
    whole_run(du, [paper[c]], known, verdict="maybe")
    body = read(du.QUEUE).partition("\n### ")[2]
    check("queue: remarks stay under their paper or at the top of the section, a note without its paper goes", body.startswith(
        "Control and Navigation\n\nAsk the lab first.\n\n") and f"{found[a]}\n{notes[a]}\n  - Read it: strong results.\n    See figure 3.\n"
        "\nIts code is promised for spring.\n" in body and f"{found[b]}\nNot sure.\n" in body and body.count(notes[b]) == body.count(notes[a]))
    check("queue: a paper typed with a star is a paper", {f"doi:{doi}" for doi in ("10.1109/q.0", "10.1109/q.1", "10.1109/q.2")}
          <= {k for e in du.list_entries(du.QUEUE) for k in e["ids"]})
    text, log = read(du.QUEUE), [x for x in read(du.PROCESSED).splitlines() if "10.1109/q.1" not in x]  # as if typed by a person
    du.PROCESSED.write_text("\n".join(log) + "\n", encoding="utf-8")
    for bullet in ("* ", "-", "– ", "• ", "1. ", ""):
        du.QUEUE.write_text(text.replace(found[b], bullet + found[b][2:]), encoding="utf-8")
        check(f"queue: a paper typed with '{bullet}[' is not new", whole_run(du, [paper[b]], known).logged == [] and read(du.QUEUE) == text)
    check("both scripts know the same bullets", (du.BULLET.pattern, du.ITEM.pattern) == (us.BULLET.pattern, us.ITEM.pattern))
    reset()

    # --- lines typed into the log
    text = read(du.PROCESSED)
    for typed in (f"2026-11-24 exclude 10.1109/Q.0 {a}", "2026-11-24  exclude  https://doi.org/10.1109/q.0", "exclude 10.1109/q.0", "10.1109/q.0",
                  "2026-11-24\texclude\t10.1109/q.0", f"2026-11-24 exclude {a}", f"exclude {a}", a, "2026-11-24  exclude  10.1109/q.8,10.1109/q.0",
                  line, f"2026-11-24  exclude  {line}", f"2026-11-24\t10.1109/q.0\t{a}"):
        du.PROCESSED.write_text(f"{text}{typed}\n", encoding="utf-8")
        check(f"log: '{typed[:62]}' blocks its paper, and no other", whole_run(du, [paper[a], paper[b]], known).added ==
              [f"- [{b}](https://doi.org/10.1109/q.1) - IEEE RA-L 2026.11."])
        reset()
    du.PROCESSED.write_text(f"{text}exclude https://arxiv.org/abs/2611.33003v2 {d}\n", encoding="utf-8")
    check("log: a link to arXiv counts", "arxiv:2611.33003" in du.load_processed()[0])
    for link in ("https://doi.org/10.48550/arXiv.2611.33003", "10.48550/arXiv.2611.33003", "https://arxiv.org/html/2611.33003v1"):
        check(f"log: and so does {link}", du.log_columns(f"exclude {link} {d}") == ({"arxiv:2611.33003"}, d))
    check("log: a copied entry gives its title, and so does a line without a decision", all(
        du.log_columns(typed) == ({"doi:10.1109/q.0"}, a) for typed in (line, f"2026-11-24\t10.1109/q.0\t{a}")))
    reset()

    # --- the methods file after an edit in Windows Notepad or PowerShell, and after a typo
    tags = read(methods_file)
    methods_file.write_text(tags, encoding="utf-8-sig")
    whole_run(du, [paper[a]], known)
    check("methods: a byte order mark does not wipe the file", json.loads(read(methods_file)).items() > json.loads(tags).items())
    reset()
    methods_file.write_text(tags.replace(",", ";", 1), encoding="utf-8")
    text = read(du.README)
    whole_run(du, [], known)
    check("methods: a file with a typo does not change the numbers on a day without news", read(du.README) == text)
    run = whole_run(du, [paper[a]], known)
    check("methods: a file with a typo is left alone and reported", read(methods_file) == tags.replace(",", ";", 1) and len(run.added) == 1
          and "methods.json cannot be read" in run.report and exit_code() == 1)
    reset()

    # --- a server that breaks off its error page
    class CutOff(io.BytesIO):
        def read(self, *args):
            raise IncompleteRead(b"")

    def urlopen(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, CutOff())

    real, urllib.request.urlopen = urllib.request.urlopen, urlopen
    try:
        du.http("https://broken.test/")
        said = ""
    except Exception as e:
        said = f"{type(e).__name__}: {e}"
    finally:
        urllib.request.urlopen = real
    check("http: an error page that breaks off is still that error", said.startswith("RuntimeError: HTTP 404"))


def slow_day_checks(du, check, reset):
    minutes, judged, _ = slow_day(du)
    check("slow day: on a normal day every paper is judged", judged == 25 and minutes < 10)
    reset()
    limit = 29  # the workflow stops the job after 30 minutes, and then nothing is committed
    for name, kwargs in (("Crossref hangs on every first try", dict(first_try_hangs=("crossref",))),
                         ("Crossref never answers", dict(dead=("crossref",))),
                         ("every answer takes 30 seconds", dict(answer=30)),
                         ("the language model hangs", dict(dead=("model.test",))),
                         ("OpenAlex and Crossref never answer", dict(dead=("openalex", "crossref")))):
        minutes, _, answered = slow_day(du, **kwargs)
        check(f"slow day: {name}: done in {limit} minutes, and every source gets its turn",
              minutes < limit and "export.arxiv.org" in answered)
        reset()
    check("slow day: Crossref hanging on first tries still leaves some papers judged", slow_day(du, first_try_hangs=("crossref",))[1] > 0)
    reset()

    # --- the time limit itself: a request near it is cut short, and later ones are not sent
    waits, real = [], urllib.request.urlopen
    urllib.request.urlopen = lambda req, timeout: waits.append(timeout) or io.BytesIO(b"ok")
    try:
        du._deadline = time.time() + 5
        du.http("https://limit.test/")
        du._deadline = time.time() - 5
        try:
            du.http("https://limit.test/")
            refused = False
        except RuntimeError as e:
            refused = "no time left" in str(e)
    finally:
        urllib.request.urlopen, du._deadline = real, None
    check("time limit: a request may not outlast it, and none is sent after it", refused and len(waits) == 1 and 0 < waits[0] <= 5)

    # --- Crossref refuses one look-up: the others still count
    pair = {"10.1109/n.0": "Deep reinforcement learning for magnetic microrobot steering in the inner ear",
            "10.1109/n.1": "Neural network tracking of nanorobots in blood vessels"}
    whole_run(du, [dict(title=title, arxiv=f"2611.4000{n}", **ARXIV) for n, title in enumerate(pair.values())])
    run = whole_run(du, [], {doi: record(title) for doi, title in pair.items()}, refused=[pair["10.1109/n.0"]])
    check("whole run: one refused look-up does not hide the others", len(run.added) == 1 and "10.1109/n.1" in run.added[0]
          and any("asks again" in x for x in run.notes))
    reset()


def main():
    verbose = "-v" in sys.argv[1:]
    out = sys.stdout
    with contextlib.suppress(AttributeError):
        out.reconfigure(encoding="utf-8", errors="replace")
    results = []

    def check(name, ok):
        results.append(bool(ok))
        if verbose or not ok:
            print(("PASS  " if ok else "FAIL  ") + name, file=out)

    blocked = []
    real_urlopen, real_sleep = urllib.request.urlopen, time.sleep

    def local_only(req, *args, **kwargs):
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        if urllib.parse.urlsplit(url).hostname not in ("127.0.0.1", "localhost"):
            blocked.append(url)
            raise OSError(f"the tests must not use the network: {url}")
        return real_urlopen(req, *args, **kwargs)

    urllib.request.urlopen, time.sleep = local_only, (lambda seconds: None)  # no network, no back-off waits
    try:
        # the scripts print their own progress; keep it out of the test report
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            run_checks(check)
    except (Exception, SystemExit):  # main() exits when every source fails
        traceback.print_exc()
        print("\nThe tests stopped with an error (see above).", file=out)
        return 2
    finally:
        urllib.request.urlopen, time.sleep = real_urlopen, real_sleep
    check("no request left this computer", not blocked)
    failed = results.count(False)
    print(f"{len(results) - failed} passed, {failed} failed", file=out)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
