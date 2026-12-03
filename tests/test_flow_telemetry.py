"""Telemetry tests: the event bus, SSE and JSON streams, /stats, /runs speed, the dashboard page.

Real server on port 0 with a fake catalog (no real tool is ever called).
"""

import dataclasses
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "src"))

from test_flow_api_edge import ALICE, BOB, LIM, PLAIN, TOKENS, Env, S, echo, fake_catalog, sleeper, spec  # noqa: E402

from proteinrouter.flow import server as srvmod  # noqa: E402
from proteinrouter.flow.catalog import Catalog, Result, StepError, Tool  # noqa: E402
from proteinrouter.flow.engine import RunStore  # noqa: E402
from proteinrouter.flow.events import EventBus  # noqa: E402
from proteinrouter.flow.server import FlowService, make_server  # noqa: E402

DASH = HERE.parent / "src" / "proteinrouter" / "flow" / "static" / "dashboard.html"
TLIM = dataclasses.replace(LIM, max_open_runs_per_token=12)


class Srv(Env):
    """Env on a directory the caller owns, so a second server can start on the same runs."""

    def __init__(self, root, limits=TLIM, workers=4, catalog=None, tokens=TOKENS):
        self.tmp = type("T", (), {"name": str(root), "cleanup": staticmethod(lambda: None)})()
        self.limits = limits
        self.store = RunStore(root, catalog or fake_catalog(), 5.0, limits)
        self.service = FlowService(self.store, workers=workers)
        self.service.start()
        self.httpd = make_server(self.service, tokens, "https://example.test", "127.0.0.1", 0, limits)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.port = self.httpd.server_address[1]

    def events(self, path="/events", **q):
        query = "&".join(f"{k}={v}" for k, v in q.items())
        r = self.req("GET", path + ("?" + query if query else ""), headers={"Accept": "application/json"})
        assert r.status == 200, r.text
        return r.json()


class SSE:
    """A minimal raw-socket SSE client that decodes chunked framing."""

    def __init__(self, port, path="/events", token=ALICE, headers=None, timeout=6):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        head = f"GET {path} HTTP/1.1\r\nHost: t\r\nAccept: text/event-stream\r\n"
        if token:
            head += f"Authorization: Bearer {token}\r\n"
        for k, v in (headers or {}).items():
            head += f"{k}: {v}\r\n"
        self.sock.sendall((head + "\r\n").encode())
        self.buf, self.text, self.comments, self.done = b"", "", [], False
        raw = self._until(b"\r\n\r\n")
        lines = raw.decode("latin-1").split("\r\n")
        self.status = int(lines[0].split()[1])
        self.headers = {l.split(":", 1)[0].strip().lower(): l.split(":", 1)[1].strip() for l in lines[1:] if ":" in l}
        self.body = b""
        if self.status != 200:
            n = int(self.headers.get("content-length", "0"))
            while len(self.buf) < n and self._fill():
                pass
            self.body = self.buf[:n]

    def _fill(self):
        try:
            data = self.sock.recv(65536)
        except (socket.timeout, TimeoutError):
            raise AssertionError("timed out waiting for the stream")
        if not data:
            self.done = True
            return False
        self.buf += data
        return True

    def _until(self, marker):
        while marker not in self.buf:
            if not self._fill():
                raise AssertionError("stream closed early")
        head, _, self.buf = self.buf.partition(marker)
        return head

    def _chunk(self):
        while b"\r\n" not in self.buf:
            if not self._fill():
                return None
        size_line, _, rest = self.buf.partition(b"\r\n")
        size = int(size_line, 16)
        while len(rest) < size + 2:
            self.buf = size_line + b"\r\n" + rest
            if not self._fill():
                return None
            size_line, _, rest = self.buf.partition(b"\r\n")
        self.buf = rest[size + 2:]
        if size == 0:
            self.done = True
            return None
        return rest[:size].decode("utf-8")

    def read(self, count=None, until=None, timeout=10):
        """Parsed events: wait for `count` of them, or until `until(events)` is true."""
        out, end = [], time.monotonic() + timeout
        while time.monotonic() < end:
            if (count is not None and len(out) >= count) or (until and until(out)):
                return out
            text = self._chunk()
            if text is None:
                break
            self.text += text
            while "\n\n" in self.text:
                block, _, self.text = self.text.partition("\n\n")
                ev_id, data = None, []
                for line in block.split("\n"):
                    if line.startswith(":"):
                        self.comments.append(line)
                    elif line.startswith("id: "):
                        ev_id = int(line[4:])
                    elif line.startswith("data: "):
                        data.append(line[6:])
                if data:
                    ev = json.loads("\n".join(data))
                    assert ev["seq"] == ev_id
                    out.append(ev)
        return out

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def types_of(events, run_id=None):
    return [e["type"] for e in events if run_id is None or e["run_id"] == run_id]


class EventsBase(unittest.TestCase):
    limits = TLIM

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "runs"
        self.env = Srv(self.root, self.limits)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.env.httpd.server_close)
        self.addCleanup(self.env.httpd.shutdown)


class LifecycleTest(EventsBase):
    def test_full_run_events_in_order(self):
        mixed = spec(
            echo("a"),
            {"id": "m", "tool": "t.boom", "map_over": ["x", "bad", "y"], "on_error": "continue", "args": {"value": "${item}"}, "needs": ["a"]},
            {"id": "c", "tool": "t.cost", "args": {"value": "z"}, "needs": ["m"]},
        )
        state = self.env.run(mixed)
        self.assertEqual(state["status"], "succeeded")
        self.assertAlmostEqual(state["steps"]["c"]["cost_usd"], 0.5)
        run_id = state["id"]
        evs = self.env.events(f"/runs/{run_id}/events")["events"]
        seqs = [e["seq"] for e in evs]
        self.assertEqual(seqs, sorted(set(seqs)))
        for e in evs:
            self.assertEqual(sorted(e), ["data", "item", "run_id", "seq", "step", "ts", "type"])
            self.assertEqual(e["run_id"], run_id)
            self.assertTrue(datetime.fromisoformat(e["ts"]).utcoffset().total_seconds() == 0)
        t = types_of(evs)
        self.assertEqual(t[:2], ["run.queued", "run.started"])
        self.assertEqual(evs[0]["data"]["name"], "edge")
        self.assertEqual(evs[0]["data"]["submitted_by"], "alice")

        def first(type_, step=None):
            return next(i for i, e in enumerate(evs) if e["type"] == type_ and (step is None or e["step"] == step))

        self.assertLess(first("step.started", "a"), first("step.finished", "a"))
        self.assertLess(first("step.finished", "a"), first("step.started", "m"))
        self.assertLess(first("step.started", "m"), first("item.done"))
        self.assertLess(first("step.finished", "m"), first("step.started", "c"))
        self.assertLess(first("step.started", "c"), first("spend"))
        self.assertLess(first("spend"), first("step.finished", "c"))
        self.assertLess(first("step.finished", "c"), first("run.finished"))
        done = sorted(e["item"] for e in evs if e["type"] == "item.done")
        failed = [e for e in evs if e["type"] == "item.failed"]
        self.assertEqual(done, [0, 2])
        self.assertEqual([e["item"] for e in failed], [1])
        self.assertIn("this one is bad", failed[0]["data"]["error"])
        progress = [e["data"] for e in evs if e["type"] == "step.progress"]
        self.assertEqual([p["items_done"] for p in progress], [0, 1, 2, 3])
        self.assertTrue(all(p["items_total"] == 3 and isinstance(p["message"], str) for p in progress))
        spend = next(e for e in evs if e["type"] == "spend")["data"]
        self.assertEqual((spend["spent_usd"], spend["delta"], spend["tool"]), (0.5, 0.5, "t.cost"))
        fin = next(e for e in evs if e["type"] == "run.finished")
        self.assertEqual(fin["data"]["status"], "succeeded")
        self.assertIn("duration_s", next(e for e in evs if e["type"] == "step.finished")["data"])
        logs = [e["data"]["message"] for e in evs if e["type"] == "log"]
        self.assertIn("run started", logs)
        self.assertIn("run succeeded", logs)

    def test_failure_cancel_and_approval_events(self):
        bad = self.env.run(spec({"id": "b", "tool": "t.boom", "args": {"value": "bad"}}))
        evs = self.env.events(f"/runs/{bad['id']}/events")["events"]
        self.assertIn("step.failed", types_of(evs))
        self.assertEqual(next(e for e in evs if e["type"] == "run.finished")["data"]["status"], "failed")
        self.assertIn("this one is bad", next(e for e in evs if e["type"] == "run.finished")["data"]["error"])
        waiting = self.env.run(spec({"id": "p", "tool": "t.approve", "args": {"value": "v"}}))
        self.assertEqual(waiting["status"], "waiting_approval")
        evs = self.env.events(f"/runs/{waiting['id']}/events")["events"]
        req = [e for e in evs if e["type"] == "approval.requested"]
        self.assertEqual([e["step"] for e in req], ["p"])
        self.env.req("POST", f"/runs/{waiting['id']}/cancel")
        evs = self.env.events(f"/runs/{waiting['id']}/events")["events"]
        self.assertEqual(next(e for e in evs if e["type"] == "run.finished")["data"]["status"], "cancelled")
        running = self.env.submit(spec(sleeper(seconds=5))).json()["id"]
        self.env.wait(running, until=("running",))
        time.sleep(0.2)
        self.env.req("POST", f"/runs/{running}/cancel")
        self.env.wait(running)
        evs = self.env.events(f"/runs/{running}/events")["events"]
        self.assertEqual(next(e for e in evs if e["type"] == "run.finished")["data"]["status"], "cancelled")

    def test_log_and_spec_endpoints(self):
        state = self.env.run(spec(echo("a"), echo("b", needs=["a"])))
        rid = state["id"]
        r = self.env.req("GET", f"/runs/{rid}/log?tail=3")
        self.assertEqual(r.status, 200)
        self.assertTrue(r.headers["content-type"].startswith("text/plain"))
        lines = r.text.splitlines()
        self.assertEqual(len(lines), 3)
        for line in lines:
            ts, _, msg = line.partition(" ")
            datetime.fromisoformat(ts)
            self.assertTrue(msg)
        self.assertTrue(lines[-1].endswith("run succeeded"))
        self.assertGreater(len(self.env.req("GET", f"/runs/{rid}/log").text.splitlines()), 3)
        self.assertEqual(self.env.req("GET", f"/runs/{rid}/log?tail=abc").status, 400)
        self.assertEqual(self.env.req("GET", f"/runs/{rid}/log?tail=99999999").status, 200)
        sp = self.env.req("GET", f"/runs/{rid}/spec")
        self.assertEqual(sp.json()["name"], "edge")
        self.assertEqual(self.env.req("GET", "/runs/r-000000000000/spec").status, 404)
        self.assertEqual(self.env.req("GET", "/runs/r-000000000000/log").status, 404)
        self.assertEqual(self.env.req("GET", f"/runs/{rid}/spec", token=None).status, 401)

    def test_runs_summary_has_progress(self):
        state = self.env.run(spec({"id": "m", "tool": "t.echo", "map_over": ["a", "b", "c"], "args": {"value": "${item}"}}, echo("z", needs=["m"])))
        row = self.env.req("GET", "/runs").json()["runs"][0]
        for key in ("id", "name", "status", "created", "finished", "spent_usd", "budget_usd", "error", "submitted_by", "items_done", "items_total", "steps_done", "steps_total"):
            self.assertIn(key, row)
        self.assertEqual((row["items_done"], row["items_total"], row["steps_done"], row["steps_total"]), (3, 3, 2, 2))
        self.assertEqual(self.env.req("GET", "/runs?limit=x").status, 400)
        self.assertEqual(len(self.env.req("GET", "/runs?limit=1").json()["runs"]), 1)
        st = self.env.req("GET", f"/runs/{state['id']}").json()
        self.assertEqual(st["steps"]["m"]["items_done"], 3)
        for key in ("submitted_by", "budget_usd", "est_cost_usd", "warnings", "approved"):
            self.assertIn(key, st)


class StreamTest(EventsBase):
    def test_sse_delivers_live_and_resumes(self):
        start = self.env.store.bus.last_seq
        sse = SSE(self.env.port, f"/events?after={start}")
        self.addCleanup(sse.close)
        self.assertEqual(sse.status, 200)
        h = sse.headers
        self.assertTrue(h["content-type"].startswith("text/event-stream"))
        self.assertEqual(h["cache-control"], "no-store")
        self.assertEqual(h["x-accel-buffering"], "no")
        self.assertEqual(h["connection"], "keep-alive")
        self.assertNotIn("content-encoding", h)
        rid = self.env.submit(spec(sleeper(seconds=1.2))).json()["id"]
        t0 = time.monotonic()
        got = sse.read(until=lambda evs: any(e["type"] == "step.started" for e in evs), timeout=5)
        self.assertLess(time.monotonic() - t0, 1.0)  # arrived while the step was still sleeping
        self.assertEqual(self.env.req("GET", f"/runs/{rid}").json()["status"], "running")
        got += sse.read(until=lambda evs: any(e["type"] == "run.finished" for e in evs), timeout=8)
        self.assertEqual(got[0]["type"], "run.queued")
        self.assertEqual([e["seq"] for e in got], list(range(start + 1, start + 1 + len(got))))
        last = got[-1]["seq"]
        sse.close()
        # more happens while disconnected; Last-Event-ID resumes without a gap or a repeat
        self.env.run(spec(echo("a")))
        again = SSE(self.env.port, "/events", headers={"Last-Event-ID": str(last)})
        self.addCleanup(again.close)
        evs = again.read(until=lambda e: any(x["type"] == "run.finished" for x in e), timeout=5)
        self.assertEqual(evs[0]["seq"], last + 1)
        self.assertEqual([e["seq"] for e in evs], list(range(last + 1, last + 1 + len(evs))))
        third = SSE(self.env.port, f"/events?after={last + 2}")
        self.addCleanup(third.close)
        self.assertEqual(third.read(count=1)[0]["seq"], last + 3)

    def test_json_polling_fallback(self):
        self.env.run(spec(echo("a")))
        top = self.env.store.bus.last_seq
        r = self.env.req("GET", "/events?after=0", headers={"Accept": "application/json"})
        self.assertTrue(r.headers["content-type"].startswith("application/json"))
        j = r.json()
        self.assertEqual(j["next"], top)
        self.assertEqual(j["events"][-1]["seq"], top)
        # page through with limit=3: no gaps, no repeats
        seen, after = [], 0
        first = self.env.events(after=top - 8, limit=3)
        self.assertEqual([e["seq"] for e in first["events"]], [top - 7, top - 6, top - 5])
        self.assertEqual(first["next"], top - 5)
        after = top - 8
        while True:
            page = self.env.events(after=after, limit=3)
            if not page["events"]:
                self.assertEqual(page["next"], max(after, top) if after >= top else page["next"])
                break
            seen += [e["seq"] for e in page["events"]]
            after = page["next"]
        self.assertEqual(seen, list(range(top - 7, top + 1)))
        self.assertEqual(self.env.events(after=top)["events"], [])
        self.assertEqual(self.env.req("GET", "/events?after=-1", headers={"Accept": "application/json"}).status, 400)
        self.assertEqual(self.env.req("GET", "/events?limit=x", headers={"Accept": "application/json"}).status, 400)
        self.assertEqual(self.env.req("GET", "/events", token=None, headers={"Accept": "application/json"}).status, 401)

    def test_replay_is_capped_and_polling_limit_is_bounded(self):
        bus = self.env.store.bus
        for i in range(700):
            bus.emit("r-aaaaaaaaaaaa", "log", message=f"m{i}")
        top = bus.last_seq
        j = self.env.events(after=0, limit=1000)
        self.assertEqual(len(j["events"]), 500)
        self.assertEqual((j["events"][0]["seq"], j["events"][-1]["seq"], j["next"]), (top - 499, top, top))
        j = self.env.events(after=1, limit=5000)
        self.assertEqual(len(j["events"]), 699)  # seq 2..700 exist, limit above 1000 is clamped (and 699 < 1000)
        self.assertLessEqual(len(self.env.events(after=0, limit=100000)["events"]), 500)
        sse = SSE(self.env.port, "/events?after=0")
        self.addCleanup(sse.close)
        evs = sse.read(count=500)
        self.assertEqual(len(evs), 500)
        self.assertEqual(evs[0]["seq"], top - 499)
        self.assertEqual(self.env.events(after=0, limit=2)["events"][0]["seq"], top - 1)

    def test_ring_is_bounded_and_old_events_come_from_disk(self):
        lim = dataclasses.replace(TLIM, events_ring=50)
        with tempfile.TemporaryDirectory() as d:
            env = Srv(Path(d), lim)
            try:
                bus = env.store.bus
                for i in range(120):
                    bus.emit("r-bbbbbbbbbbbb", "log", message=f"m{i}")
                self.assertLessEqual(len(bus._ring), 50)
                got = env.events(after=10, limit=1000)["events"]
                self.assertEqual([e["seq"] for e in got], list(range(11, 121)))
            finally:
                env.httpd.shutdown()
                env.httpd.server_close()

    def test_per_run_stream_only_has_that_run(self):
        a = self.env.submit(spec(sleeper("s", 0.5))).json()["id"]
        b = self.env.submit(spec(echo("a"), echo("b", needs=["a"]))).json()["id"]
        sse = SSE(self.env.port, f"/runs/{a}/events")
        self.addCleanup(sse.close)
        evs = sse.read(until=lambda e: any(x["type"] == "run.finished" for x in e), timeout=8)
        self.assertTrue(evs)
        self.assertEqual({e["run_id"] for e in evs}, {a})
        self.assertEqual(evs[0]["type"], "run.queued")
        self.env.wait(b)
        only_b = self.env.events(f"/runs/{b}/events")["events"]
        self.assertEqual({e["run_id"] for e in only_b}, {b})
        for path, token, want in (("/runs/r-000000000000/events", ALICE, 404), (f"/runs/{a}/events", None, 401)):
            probe = SSE(self.env.port, path, token=token)
            self.addCleanup(probe.close)
            self.assertEqual(probe.status, want)

    def test_keepalive_comment(self):
        with mock.patch.object(srvmod, "KEEPALIVE_S", 0.3):
            sse = SSE(self.env.port, f"/events?after={self.env.store.bus.last_seq}")
            self.addCleanup(sse.close)
            sse.read(until=lambda e: any("keepalive" in c for c in sse.comments), timeout=3)
            self.assertTrue(any("keepalive" in c for c in sse.comments))

    def test_shutdown_ends_streams_cleanly(self):
        sse = SSE(self.env.port, f"/events?after={self.env.store.bus.last_seq}")
        self.addCleanup(sse.close)
        threading.Thread(target=self.env.httpd.shutdown, daemon=True).start()
        sse.read(timeout=4)
        self.assertTrue(sse.done)  # terminal chunk seen, not a reset


class CapTest(EventsBase):
    limits = dataclasses.replace(TLIM, max_sse=2)

    def test_cap_returns_429_and_polling_still_works(self):
        one = SSE(self.env.port, "/events")
        two = SSE(self.env.port, "/runs/r-000000000000/events") if False else SSE(self.env.port, "/events")
        self.addCleanup(one.close)
        self.addCleanup(two.close)
        self.assertEqual((one.status, two.status), (200, 200))
        three = SSE(self.env.port, "/events")
        self.addCleanup(three.close)
        self.assertEqual(three.status, 429)
        self.assertEqual(three.headers.get("retry-after"), "5")
        self.assertEqual(self.env.events()["events"], [] if self.env.store.bus.last_seq == 0 else self.env.events()["events"])
        one.close()
        deadline, status = time.monotonic() + 6, 0
        while time.monotonic() < deadline and status != 200:  # the slot frees once the server notices the close
            probe = SSE(self.env.port, "/events")
            status = probe.status
            self.addCleanup(probe.close)
            if status != 200:
                time.sleep(0.3)
        self.assertEqual(status, 200)


class DisconnectTest(EventsBase):
    def test_disconnect_frees_the_thread(self):
        time.sleep(0.2)
        baseline = threading.active_count()
        clients = [SSE(self.env.port, "/events") for _ in range(5)]
        time.sleep(0.3)
        self.assertGreaterEqual(threading.active_count(), baseline + 5)
        for c in clients:
            c.sock.shutdown(socket.SHUT_RDWR)
            c.close()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and threading.active_count() > baseline:
            time.sleep(0.1)
        self.assertLessEqual(threading.active_count(), baseline)


class PersistenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "runs"

    def boot(self, limits=TLIM):
        env = Srv(self.root, limits)
        self.addCleanup(lambda: (env.httpd.shutdown(), env.httpd.server_close()))
        return env

    def test_seq_and_stats_survive_a_restart(self):
        one = self.boot()
        ok = one.run(spec(echo("a"), echo("b", needs=["a"])))
        bad = one.run(spec({"id": "x", "tool": "t.boom", "args": {"value": "bad"}}))
        last = one.store.bus.last_seq
        before = one.req("GET", "/stats").json()
        self.assertEqual(before["tools"]["t.echo"]["calls"], 2)
        one.httpd.shutdown()
        one.httpd.server_close()
        two = self.boot()
        self.assertEqual(two.store.bus.last_seq, last)
        after = two.req("GET", "/stats").json()
        for tool in ("t.echo", "t.boom"):
            for key in ("calls", "failures", "p50_s", "p95_s", "last_error", "last_used"):
                self.assertEqual(after["tools"][tool][key], before["tools"][tool][key], (tool, key))
        self.assertEqual(after["providers"]["t"], before["providers"]["t"])
        self.assertIn("this one is bad", after["tools"]["t.boom"]["last_error"])
        new = two.run(spec(echo("a")))
        evs = two.events(f"/runs/{new['id']}/events")["events"]
        self.assertGreater(evs[0]["seq"], last)
        self.assertEqual(two.req("GET", "/stats").json()["tools"]["t.echo"]["calls"], 3)
        old = two.events(f"/runs/{ok['id']}/events")["events"]
        self.assertEqual(old[-1]["type"], "log")
        self.assertIn("run.finished", types_of(old))
        self.assertTrue((self.root / bad["id"] / "events.jsonl").is_file())
        allv = two.events(after=0, limit=1000)["events"]
        seqs = [e["seq"] for e in allv]
        self.assertEqual(seqs, sorted(set(seqs)))

    def test_rotation_keeps_per_run_history_and_seq(self):
        lim = dataclasses.replace(TLIM, events_max_bytes=3000, events_ring=10)
        one = self.boot(lim)
        first = one.run(spec(echo("a")))
        one.run(spec(echo("a"), echo("b", needs=["a"])))
        last = one.store.bus.last_seq
        events_dir = self.root / "_events"
        self.assertTrue((events_dir / "events.jsonl.1").is_file())
        self.assertLessEqual((events_dir / "events.jsonl").stat().st_size, 3000)
        one.httpd.shutdown()
        one.httpd.server_close()
        two = self.boot(lim)
        self.assertEqual(two.store.bus.last_seq, last)
        evs = two.events(f"/runs/{first['id']}/events")["events"]
        self.assertEqual(evs[0]["type"], "run.queued")
        self.assertIn("run.finished", types_of(evs))
        # a cursor older than the ring (here: nothing in the ring is older) still resolves from disk
        self.assertEqual(two.events(after=3, limit=1000)["events"][0]["seq"], 4)

    def test_corrupt_lines_never_crash(self):
        one = self.boot()
        one.run(spec(echo("a")))
        last = one.store.bus.last_seq
        one.httpd.shutdown()
        one.httpd.server_close()
        log = self.root / "_events" / "events.jsonl"
        with log.open("ab") as fh:
            fh.write(b'not json\n{"seq": "x"}\n[1,2]\n\xff\xfe\n{"seq": 99999999, "type": "log", "run_id": "r-zzzzzzzzzzzz", "data": {}}\n{"seq": 5, "ty')
        rid = next(p.name for p in self.root.iterdir() if p.name.startswith("r-"))
        (self.root / rid / "events.jsonl").write_bytes(b"garbage\n")
        two = self.boot()
        self.assertEqual(two.store.bus.last_seq, 99999999)  # the one valid foreign line counts
        self.assertGreater(two.store.bus.last_seq, last)
        state = two.run(spec(echo("a")))
        self.assertEqual(state["status"], "succeeded")
        self.assertEqual(two.events(f"/runs/{rid}/events")["events"], [])
        self.assertTrue(two.events()["events"])
        self.assertEqual(two.req("GET", "/stats").status, 200)


class SecretsTest(EventsBase):
    def test_secrets_and_payloads_never_appear_in_events(self):
        secret = "sk-test-secret-value-0123456789"
        needle = "needle-argument-value-xyz"

        def leak(args, ctx):
            ctx.log("logging " + secret)
            raise StepError("upstream said: bad key " + secret)

        cat = fake_catalog()
        cat.tools["t.leak"] = Tool("t.leak", "leaks", "ok", (S("value"),), {}, handler=leak)
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"FLOW_TEST_API_KEY": secret}):
            env = Srv(Path(d), catalog=cat)
            try:
                ok = env.run(spec(echo("a", value=needle), {"id": "m", "tool": "t.echo", "map_over": [needle, needle], "args": {"value": "${item}"}, "needs": ["a"]}))
                self.assertEqual(ok["status"], "succeeded")
                bad = env.run(spec({"id": "l", "tool": "t.leak", "args": {"value": needle}}))
                self.assertEqual(bad["status"], "failed")
                blob = json.dumps(env.events(after=0, limit=1000)) + (Path(d) / bad["id"] / "events.jsonl").read_text()
                blob += (Path(d) / "_events" / "events.jsonl").read_text()
                blob += env.req("GET", "/stats").text
                self.assertNotIn(secret, blob)
                self.assertIn("[redacted]", blob)
                self.assertNotIn(needle, blob)  # arguments and outputs are never in events
                self.assertNotIn(ALICE, blob)
                for e in env.events(after=0, limit=1000)["events"]:
                    self.assertNotIn("args", e["data"])
                    self.assertNotIn("output", e["data"])
            finally:
                env.httpd.shutdown()
                env.httpd.server_close()

    def test_a_flooding_handler_is_capped(self):
        lim = dataclasses.replace(TLIM, max_log_events_per_run=30)

        def chatty(args, ctx):
            for i in range(200):
                ctx.log(f"line {i}")
            return Result({})

        cat = fake_catalog()
        cat.tools["t.chatty"] = Tool("t.chatty", "chatty", "ok", (), {}, handler=chatty)
        with tempfile.TemporaryDirectory() as d:
            env = Srv(Path(d), lim, catalog=cat)
            try:
                state = env.run(spec({"id": "c", "tool": "t.chatty"}))
                evs = env.events(f"/runs/{state['id']}/events", limit=1000)["events"]
                logs = [e for e in evs if e["type"] == "log"]
                self.assertLessEqual(len(logs), 31)
                self.assertIn("capped", logs[-1]["data"]["message"])
                self.assertIn("run.finished", types_of(evs))  # lifecycle events are never dropped
                self.assertGreaterEqual(len(env.req("GET", f"/runs/{state['id']}/log?tail=2000").text.splitlines()), 200)
            finally:
                env.httpd.shutdown()
                env.httpd.server_close()


class ConcurrencyTest(EventsBase):
    def test_ten_runs_three_clients_no_loss_no_duplicates(self):
        start = self.env.store.bus.last_seq
        clients = [SSE(self.env.port, f"/events?after={start}", timeout=20) for _ in range(3)]
        for c in clients:
            self.addCleanup(c.close)
        results: list = [None] * 3
        ids: set[str] = set()

        def finished(evs):
            return len({e["run_id"] for e in evs if e["type"] == "run.finished"}) >= 10

        def reader(i):
            results[i] = clients[i].read(until=finished, timeout=30)

        threads = [threading.Thread(target=reader, args=(i,)) for i in range(3)]
        for t in threads:
            t.start()
        owners = [ALICE] * 4 + [BOB] * 3 + [PLAIN] * 3
        for n, token in enumerate(owners):
            s = spec(echo("a"), {"id": "m", "tool": "t.echo", "map_over": ["p", "q", "r", "s"], "concurrency": 2, "args": {"value": "${item}"}, "needs": ["a"]})
            r = self.env.submit(s, token=token)
            self.assertEqual(r.status, 202, r.text)
            ids.add(r.json()["id"])
        for t in threads:
            t.join(40)
        truth = []
        after = start
        while True:
            page = self.env.events(after=after, limit=1000)
            truth += page["events"]
            if not page["events"]:
                break
            after = page["next"]
        truth_seqs = [e["seq"] for e in truth]
        self.assertEqual(truth_seqs, sorted(set(truth_seqs)))
        for evs in results:
            seqs = [e["seq"] for e in evs]
            self.assertEqual(seqs, sorted(set(seqs)))  # ordered, no duplicates
            self.assertEqual(seqs, truth_seqs[: len(seqs)])  # no loss in the middle
            self.assertGreaterEqual(len(seqs), len(truth_seqs) - 40)  # only the trailing log lines may still be in flight
            self.assertEqual({e["run_id"] for e in evs if e["type"] == "run.finished"}, ids)
        for rid in ids:
            mine = [e for e in truth if e["run_id"] == rid]
            self.assertEqual(mine[0]["type"], "run.queued")
            self.assertEqual(sum(1 for e in mine if e["type"] == "item.done"), 4)
            seqs = [e["seq"] for e in mine]
            self.assertEqual(seqs, sorted(seqs))
            counts = [e["data"]["items_done"] for e in mine if e["type"] == "step.progress"]
            self.assertEqual(counts, sorted(counts))
        self.assertEqual({e["data"]["submitted_by"] for e in truth if e["type"] == "run.queued"}, {"alice", "bob", "token-x"})

    def test_bus_is_thread_safe_on_its_own(self):
        bus = EventBus(None, ring=100)
        got = []

        def work(n):
            for i in range(300):
                got.append(bus.emit(f"r-{n:012d}", "log", message="x")["seq"])

        threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(got), list(range(1, 2401)))
        self.assertLessEqual(len(bus._ring), 100)


class StatsTest(EventsBase):
    def test_stats_match_reality_after_a_mix(self):
        e = self.env
        e.run(spec(echo("a")))
        e.run(spec(echo("a"), echo("b", needs=["a"])))
        e.run(spec({"id": "c", "tool": "t.cost", "args": {"value": "z"}}))
        e.run(spec({"id": "x", "tool": "t.boom", "args": {"value": "bad"}}))
        e.run(spec({"id": "p", "tool": "t.approve", "args": {"value": "v"}}))  # stays waiting_approval
        rid = e.submit(spec(sleeper(seconds=5))).json()["id"]
        e.wait(rid, until=("running",))
        time.sleep(0.2)
        e.req("POST", f"/runs/{rid}/cancel")
        e.wait(rid)
        time.sleep(0.4)
        st = e.req("GET", "/stats").json()
        self.assertEqual(st["runs"], {"queued": 0, "running": 0, "waiting_approval": 1, "succeeded": 3, "failed": 1, "cancelled": 1})
        self.assertAlmostEqual(st["spent_usd_total"], 0.5)
        self.assertAlmostEqual(st["spent_usd_today"], 0.5)
        self.assertEqual(st["queue_depth"], 0)
        self.assertEqual(st["workers"], {"total": 4, "busy": 0})
        self.assertGreaterEqual(st["uptime_s"], 0)
        datetime.fromisoformat(st["started"])
        t = st["tools"]
        self.assertEqual((t["t.echo"]["calls"], t["t.echo"]["failures"]), (3, 0))
        self.assertEqual((t["t.boom"]["calls"], t["t.boom"]["failures"]), (1, 1))
        self.assertIn("this one is bad", t["t.boom"]["last_error"])
        self.assertEqual((t["t.cost"]["calls"], t["t.cost"]["failures"]), (1, 0))
        self.assertNotIn("t.sleep", t)  # a cancelled call is neither a success nor a failure
        for name in ("t.echo", "t.boom", "t.cost"):
            self.assertGreaterEqual(t[name]["p95_s"], t[name]["p50_s"])
            self.assertTrue(t[name]["last_used"])
        self.assertEqual(st["providers"]["t"], {"calls": 5, "failures": 1, "last_error": t["t.boom"]["last_error"]})
        for p in ("nvidia", "sciai", "japanfold", "local"):
            self.assertEqual(st["providers"][p], {"calls": 0, "failures": 0, "last_error": None})
        self.assertEqual(e.req("GET", "/stats", token=None).status, 401)


class DashboardTest(EventsBase):
    def test_dashboard_is_public_with_strict_headers(self):
        for path in ("/", "/dashboard"):
            r = self.env.req("GET", path, token=None)
            self.assertEqual(r.status, 200, path)
            self.assertEqual(r.body, DASH.read_bytes())
            h = r.headers
            self.assertTrue(h["content-type"].startswith("text/html"))
            self.assertEqual(
                h["content-security-policy"],
                "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data: blob:; frame-ancestors 'none'",
            )
            self.assertEqual(h["x-content-type-options"], "nosniff")
            self.assertEqual(h["cache-control"], "no-store")
            self.assertEqual(h["referrer-policy"], "no-referrer")
            self.assertEqual(h["x-frame-options"], "DENY")
        self.assertEqual(self.env.req("HEAD", "/", token=None).status, 200)
        self.assertEqual(self.env.req("POST", "/", {}, token=None).status, 405)
        self.assertEqual(self.env.req("GET", "/dashboard/x", token=None).status, 401)
        self.assertNotIn(ALICE.encode(), self.env.req("GET", "/", token=None).body)

    def test_about_is_public_with_strict_headers(self):
        from proteinrouter.flow.server import ABOUT, ABOUT_CSP

        r = self.env.req("GET", "/about", token=None)
        self.assertEqual(r.status, 200)
        self.assertEqual(r.body, ABOUT.read_bytes())
        h = r.headers
        self.assertTrue(h["content-type"].startswith("text/html"))
        self.assertEqual(h["content-security-policy"], ABOUT_CSP)
        self.assertEqual(h["x-content-type-options"], "nosniff")
        self.assertEqual(h["cache-control"], "no-store")
        self.assertEqual(h["referrer-policy"], "no-referrer")
        self.assertEqual(h["x-frame-options"], "DENY")
        self.assertEqual(self.env.req("HEAD", "/about", token=None).status, 200)
        self.assertEqual(self.env.req("POST", "/about", {}, token=None).status, 405)
        self.assertNotIn(ALICE.encode(), r.body)


class ScaleTest(unittest.TestCase):
    def test_runs_list_is_fast_with_a_thousand_runs(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for i in range(1000):
                rid = "r-%012x" % (0xabc000000000 + i)
                (root / rid).mkdir()
                steps = {"a": {"status": "done", "tool": "t.echo", "map": False}, "m": {"status": "done", "tool": "t.echo", "map": True, "items_done": 5, "items_total": 5}}
                state = {
                    "id": rid, "name": f"run-{i}", "status": ("succeeded", "failed")[i % 2], "submitted_by": "alice",
                    "created": f"2026-11-27T10:{i // 60 % 60:02d}:{i % 60:02d}+00:00", "finished": None, "error": None,
                    "spent_usd": 0.01, "budget_usd": 1.0, "steps": steps, "approved": [], "warnings": [],
                }
                (root / rid / "state.json").write_text(json.dumps(state))
            env = Srv(root)
            try:
                cold = time.perf_counter()
                r = env.req("GET", "/runs?limit=1000")
                cold = time.perf_counter() - cold
                self.assertEqual(len(r.json()["runs"]), 1000)
                self.assertEqual(r.json()["runs"][0]["items_total"], 5)
                worst = 0.0
                for _ in range(5):
                    t0 = time.perf_counter()
                    r = env.req("GET", "/runs?limit=1000")
                    worst = max(worst, time.perf_counter() - t0)
                self.assertLess(worst, 0.3, f"warm /runs took {worst:.3f}s (cold {cold:.3f}s)")
                t0 = time.perf_counter()
                st = env.req("GET", "/stats").json()
                self.assertLess(time.perf_counter() - t0, 0.3)
                self.assertEqual(st["runs"]["succeeded"] + st["runs"]["failed"], 1000)
                self.assertEqual(len(env.req("GET", "/runs").json()["runs"]), 200)
            finally:
                env.httpd.shutdown()
                env.httpd.server_close()


if __name__ == "__main__":
    unittest.main()
