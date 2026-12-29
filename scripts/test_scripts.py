"""Offline tests for the two update scripts, daily_update.py and update_stats.py.

Run them after changing either script:

    python scripts/test_scripts.py

The tests work on a temporary copy of the repository, so README.md and the other files here are never
changed. They need only the Python standard library and no network: a small local server stands in
for the language model, and any other web request fails the run. Add -v to list every check.
"""
import contextlib
import importlib.util
import io
import json
import pathlib
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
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
              unregistered=(), link_ok=lambda url: True):
    """One complete daily run, main(["run"]), with only the outside world faked: the search returns `found`,
    Crossref answers from `crossref` (DOI -> record), fails for the DOIs in `outage` and refuses to look up the
    titles in `refused`, the DOIs in `unregistered` do not resolve, and the judge gives every paper the same verdict.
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
            return {"message": {"items": [m for m in crossref.values() if du.norm_title(m["title"][0]) == title]}}
        doi = urllib.parse.unquote(path.split("/works/")[1]).lower()
        run.lookups.append(doi)
        if doi in outage or doi not in crossref:
            raise RuntimeError(f"HTTP {503 if doi in outage else 404} from api.crossref.org")
        return {"message": crossref[doi]}

    def chat(system, prompt):
        run.asked.append(prompt)
        return json.dumps({"results": [{"id": "c1", "decision": verdict, "section": section, "subgroup": "",
                                        "reason": "ok"}]})

    before = [p.read_text(encoding="utf-8").splitlines() for p in (du.README, du.PROCESSED)]
    real = du.SOURCES, du.get_json, du.link_ok, du.LLM.__dict__["from_env"]
    du.SOURCES = (("test", lambda days: [du.rec(**{"source": "test", **paper}) for paper in found]),)
    du.get_json, du.link_ok = get_json, link_ok
    du.LLM.from_env = staticmethod(lambda: SimpleNamespace(chat=chat, label=lambda: "test judge"))
    du._crossref_failures = 0
    du.NOTES.clear()
    try:
        du.main(["run"])
    finally:
        du.SOURCES, du.get_json, du.link_ok, du.LLM.from_env = real
    readme, log = (p.read_text(encoding="utf-8").splitlines() for p in (du.README, du.PROCESSED))
    run.added = [x for x in readme if x.startswith("- [") and "](#" not in x and x not in before[0]]
    run.logged = [x for x in log if x not in before[1]]
    run.queue, run.notes, run.problems = du.QUEUE.read_text(encoding="utf-8"), list(du.NOTES), du.check_readme()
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
            reply = {"message": next(x for x in items if url.endswith(x["DOI"]))}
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
    }
    topics = iter(("steering in branching vessels", "cargo release under pulsatile flow", "rolling on rough tissue",
                   "docking at a moving target", "crossing a mucus barrier", "gradient climbing in brain ventricles",
                   "retrieval after ophthalmic delivery", "clot removal", "cell sorting on a chip", "biopsy in the bile duct",
                   "lung airway mapping", "tooth canal disinfection", "obstacle avoidance beside electrodes",
                   "stent inspection", "embryo handling", "kidney stone removal", "nerve stimulation", "sperm transport",
                   "wound closure", "tremor compensation", "plaque ablation", "bladder dosing", "retina patching", "bone repair"))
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
                          ("GaN coils for magnetic microrobots", False), ("RL circuit design for magnetic microrobots", False),
                          ("Author Correction: Deep learning for magnetic microrobots", False),
                          ("Publisher Correction: Deep learning for magnetic microrobots", False),
                          ("Notice of Removal: Deep learning for magnetic microrobots", False),
                          ("Notice of Violation of IEEE Publication Principles: Deep learning for microrobots", False)):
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

    # --- a conference paper published before its meeting, in January, waits instead of getting a wrong year
    sii = f"{du.TODAY.year + 1} IEEE/SICE International Symposium on System Integration (SII)"
    today = (du.TODAY.year, du.TODAY.month, du.TODAY.day)
    run = whole_run(du, [dict(title=long_title, doi="10.1109/k.12", venue=sii, venue_type="conference")],
                    {"10.1109/k.12": record(long_title, sii, "proceedings-article", today)})
    check("whole run: next year's meeting keeps its year and does not break README", run.added == [] and run.problems == []
          and f"- SII {du.TODAY.year + 1}." in run.queue)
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
    drl = "Deep reinforcement learning for magnetic microrobot"
    pair = {f"10.1109/n.{n}": f"{drl} {x}" for n, x in enumerate(("steering in the inner ear", "biopsy of a lung nodule"))}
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
