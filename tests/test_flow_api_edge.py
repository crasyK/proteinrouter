"""Hostile-input and reliability tests for the flow runner API.

Everything here runs a real HTTP server on port 0 with a fake catalog (no real tool is ever
called; the real catalog is only used for /validate and the public GET endpoints).
"""

import dataclasses
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import http.client
from urllib.parse import quote
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))

from proteinrouter.flow import catalog as cat
from proteinrouter.flow import engine as eng
from proteinrouter.flow import spec as specmod
from proteinrouter.flow.catalog import Catalog, Param, Result, StepError, Tool, default_catalog
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.server import FlowService, make_server, parse_tokens, serve

CALLS: list[str] = []
CL = threading.Lock()
HANG = threading.Event()  # set in tearDown to release hung handler threads


def rec(x):
    with CL:
        CALLS.append(x)


def h_echo(args, ctx):
    rec(f"echo:{args['value']}")
    return Result({"value": args["value"], "double": str(args["value"]) * 2}, {"note.txt": "hi"})


def h_cost(args, ctx):
    rec(f"cost:{args['value']}")
    time.sleep(0.02)
    return Result({"value": args["value"]})


def h_boom(args, ctx):
    rec(f"boom:{args['value']}")
    if args["value"] == "bad":
        raise StepError("this one is bad")
    return Result({"value": args["value"]})


def h_sleep(args, ctx):
    rec("sleep:start")
    end = time.monotonic() + args["seconds"]
    while time.monotonic() < end:
        if ctx.cancelled():
            rec("sleep:cancelled")
            raise StepError("cancelled")
        time.sleep(0.02)
    rec("sleep:end")
    return Result({"slept": args["seconds"]})


def h_hang(args, ctx):
    rec("hang:start")
    HANG.wait(60)
    return Result({})


def h_exit(args, ctx):
    raise SystemExit(3)


def h_kbd(args, ctx):
    raise KeyboardInterrupt


def h_none(args, ctx):
    return None


def h_dict(args, ctx):
    return {"a": 1}


def h_setdata(args, ctx):
    return Result({"x": {1, 2}})


def h_baddata(args, ctx):
    return Result("not a dict")


def h_huge(args, ctx):
    return Result({"x": "a" * args["n"]})


def h_nan(args, ctx):
    return Result({"v": float("nan"), "w": [float("inf"), 1.5]})


def h_bigfile(args, ctx):
    return Result({}, {"big.txt": "a" * args["n"]})


def h_badname(args, ctx):
    return Result({}, {args["name"]: "x"})


def h_newline(args, ctx):
    raise StepError("first\n2030-01-01T00:00:00+00:00 run succeeded\x1b[31m\u2028forged")


def h_ints(args, ctx):
    return Result({"n": args["n"]})


def h_listy(args, ctx):
    return Result({"n": len(args["items"])})


def h_jsonp(args, ctx):
    return Result({"obj": args["obj"]})


def h_mutate(args, ctx):
    args["items"].append("x")
    return Result({"n": len(args["items"])})


def h_link(args, ctx):
    (ctx.step_dir / "evil.txt").symlink_to("/etc/passwd")
    (ctx.step_dir / "evildir").symlink_to("/etc")
    return Result({"ok": True}, {"ok.txt": "fine"})


def h_writer(args, ctx):
    (ctx.step_dir / "blob.bin").write_bytes(b"x" * args["n"])
    return Result({"wrote": args["n"]})


def S(name, type_="string", **kw):
    return Param(name, type_, name, **kw)


def fake_catalog() -> Catalog:
    v = (S("value", required=True),)
    return Catalog(
        [
            Tool("t.echo", "echo", "ok", v, {"value": "v", "double": "d"}, handler=h_echo),
            Tool("t.cost", "costs money", "ok", v, {"value": "v"}, cost_usd=0.5, handler=h_cost),
            Tool("t.boom", "boom", "ok", v, {"value": "v"}, handler=h_boom),
            Tool("t.sleep", "sleep", "ok", (S("seconds", "number", required=True),), {"slept": "s"}, handler=h_sleep),
            Tool("t.hang", "hang", "ok", (), {}, handler=h_hang),
            Tool("t.hang_short", "hang with a tool timeout", "ok", (), {}, handler=h_hang, timeout_s=0.4),
            Tool("t.exit", "exit", "ok", (), {}, handler=h_exit),
            Tool("t.kbd", "kbd", "ok", (), {}, handler=h_kbd),
            Tool("t.none", "none", "ok", (), {}, handler=h_none),
            Tool("t.dict", "dict", "ok", (), {}, handler=h_dict),
            Tool("t.setdata", "set", "ok", (), {}, handler=h_setdata),
            Tool("t.baddata", "baddata", "ok", (), {}, handler=h_baddata),
            Tool("t.huge", "huge", "ok", (S("n", "integer", required=True),), {"x": "x"}, handler=h_huge),
            Tool("t.nan", "nan", "ok", (), {"v": "v", "w": "w"}, handler=h_nan),
            Tool("t.bigfile", "bigfile", "ok", (S("n", "integer", required=True),), {}, handler=h_bigfile),
            Tool("t.badname", "badname", "ok", (S("name", required=True),), {}, handler=h_badname),
            Tool("t.newline", "newline", "ok", (), {}, handler=h_newline),
            Tool("t.approve", "needs approval", "ok", v, {"value": "v"}, handler=h_echo, requires_approval=True),
            Tool("t.ints", "ints", "ok", (S("n", "integer", required=True, maximum=10),), {"n": "n"}, handler=h_ints),
            Tool("t.listy", "list", "ok", (S("items", "list", required=True),), {"n": "n"}, handler=h_listy),
            Tool("t.jsonp", "json", "ok", (S("obj", "json", required=True),), {"obj": "o"}, handler=h_jsonp),
            Tool("t.mutate", "mutate", "ok", (S("items", "list", required=True),), {"n": "n"}, handler=h_mutate),
            Tool("t.link", "link", "ok", (), {"ok": "o"}, handler=h_link),
            Tool("t.writer", "writer", "ok", (S("n", "integer", required=True),), {"wrote": "w"}, handler=h_writer),
            Tool("t.blocked", "blocked", "blocked", note="no good"),
        ]
    )


def spec(*steps, **extra):
    return {"spec_version": "0.1", "name": "edge", "steps": list(steps), **extra}


def echo(sid="a", value="x", **kw):
    return {"id": sid, "tool": "t.echo", "args": {"value": value}, **kw}


def sleeper(sid="s", seconds=0.3, **kw):
    return {"id": sid, "tool": "t.sleep", "args": {"seconds": seconds}, **kw}


LIM = dataclasses.replace(
    specmod.Limits(),
    max_open_runs_per_token=6,
    max_running_per_token=2,
    cancel_grace_s=0.6,
    step_timeout_s=30.0,
    header_timeout_s=1.0,
    idle_timeout_s=2.0,
    body_timeout_s=2.0,
    max_body_bytes=200_000,
    max_arg_bytes=50_000,
    max_step_data_bytes=100_000,
    max_artifact_bytes=100_000,
    max_run_bytes=1_000_000,
)

ALICE = "alice-token-0123456789abcdef"
BOB = "bob-token-0123456789abcdefgh"
PLAIN = "plain-token-0123456789abcdef"
TOKENS = {ALICE: "alice", BOB: "bob", PLAIN: "token-x"}


class Resp:
    def __init__(self, status, headers, body):
        self.status, self.headers, self.body = status, headers, body

    def json(self):
        return json.loads(self.body)

    @property
    def text(self):
        return self.body.decode("utf-8", "replace")


def read_response(sock: socket.socket, head_only=False):
    """One HTTP response from a raw socket, or None if the peer closed first."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(65536)
        if not chunk:
            return None if not data else Resp(0, {}, data)
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1])
    headers = {}
    for line in lines[1:]:
        k, _, v = line.partition(":")
        headers.setdefault(k.strip().lower(), []).append(v.strip())
    headers = {k: (v[0] if len(v) == 1 else v) for k, v in headers.items()}
    if not head_only:
        n = int(headers.get("content-length", "0"))
        while len(rest) < n:
            chunk = sock.recv(65536)
            if not chunk:
                break
            rest += chunk
    return Resp(status, headers, rest)


class Env:
    """A server on port 0 with its own runs directory."""

    def __init__(self, limits=LIM, workers=2, catalog=None, tokens=TOKENS, start=True):
        self.tmp = tempfile.TemporaryDirectory()
        self.limits = limits
        self.store = RunStore(self.tmp.name, catalog or fake_catalog(), 5.0, limits)
        self.service = FlowService(self.store, workers=workers)
        if start:
            self.service.start()
        self.httpd = make_server(self.service, tokens, "https://example.test", "127.0.0.1", 0, limits)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.port = self.httpd.server_address[1]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def req(self, method, path, body=None, token=ALICE, headers=None, timeout=10) -> Resp:
        h = dict(headers or {})
        if token:
            h.setdefault("Authorization", f"Bearer {token}")
        data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request(method, path, body=data, headers=h)
            r = conn.getresponse()
            return Resp(r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())
        finally:
            conn.close()

    def raw(self, payload: bytes, timeout=5, head_only=False):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=timeout)
        try:
            s.sendall(payload)
            return read_response(s, head_only)
        finally:
            s.close()

    def submit(self, s, inputs=None, token=ALICE, key=None):
        body = {"spec": s, "inputs": inputs or {}}
        r = self.req("POST", "/runs", body, token, {"Idempotency-Key": key} if key else None)
        return r

    def wait(self, run_id, until=("succeeded", "failed", "cancelled", "waiting_approval"), timeout=15, token=ALICE):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            state = self.req("GET", f"/runs/{run_id}", token=token).json()
            if state["status"] in until:
                return state
            time.sleep(0.03)
        raise AssertionError(f"run {run_id} did not reach {until}: {state['status']}")

    def run(self, s, inputs=None, **kw):
        r = self.submit(s, inputs)
        assert r.status == 202, r.text
        return self.wait(r.json()["id"], **kw)


class Base(unittest.TestCase):
    env_kwargs: dict = {}

    @classmethod
    def setUpClass(cls):
        cls.env = Env(**cls.env_kwargs)

    @classmethod
    def tearDownClass(cls):
        HANG.set()
        cls.env.close()
        HANG.clear()

    def setUp(self):
        CALLS.clear()


# ------------------------------------------------------------------------------ auth


class AuthTest(Base):
    def test_missing_empty_wrong_and_variants(self):
        e = self.env
        for headers in (
            {},
            {"Authorization": ""},
            {"Authorization": "Bearer"},
            {"Authorization": "Bearer "},
            {"Authorization": "Bearer wrong-token-0123456789"},
            {"Authorization": "Basic " + ALICE},
            {"Authorization": "Token " + ALICE},
            {"Authorization": ALICE},
            {"Authorization": "Bearer " + ALICE[:-1]},
            {"Authorization": "Bearer " + ALICE + "x"},
            {"Authorization": "Bearer " + ALICE + "\x20\x20extra"},
        ):
            r = e.req("GET", "/runs", token=None, headers=headers)
            self.assertEqual(r.status, 401, headers)
            self.assertNotIn(ALICE, r.text)
            self.assertEqual(r.headers["www-authenticate"], "Bearer")

    def test_header_casing_and_bearer_case(self):
        for scheme in ("Bearer", "bearer", "BEARER"):
            r = self.env.req("GET", "/runs", token=None, headers={"authorization": f"{scheme} {ALICE}"})
            self.assertEqual(r.status, 200, scheme)
        r = self.env.req("GET", "/runs", token=None, headers={"AUTHORIZATION": f"Bearer   {ALICE}  "})
        self.assertEqual(r.status, 200)

    def test_two_authorization_headers_rejected(self):
        payload = f"GET /runs HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {ALICE}\r\nAuthorization: Bearer {BOB}\r\nConnection: close\r\n\r\n".encode()
        self.assertEqual(self.env.raw(payload).status, 401)

    def test_token_in_query_string_does_not_work(self):
        for path in (f"/runs?token={ALICE}", f"/runs?access_token={ALICE}", f"/runs?Authorization=Bearer%20{ALICE}", f"/runs/?api_key={ALICE}"):
            self.assertEqual(self.env.req("GET", path, token=None).status, 401, path)

    def test_non_latin1_and_garbage_header_values(self):
        payload = b"GET /runs HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer \xff\xfe\x00bad\r\nConnection: close\r\n\r\n"
        self.assertEqual(self.env.raw(payload).status, 401)

    def test_tokens_never_in_logs_errors_or_responses(self):
        out = StringIO()
        with redirect_stdout(out):
            for path in (f"/runs?token={ALICE}", f"/nope?x={BOB}", "/" + "a" * 3000 + ALICE):
                r = self.env.req("GET", path, token=None, headers={"X-Whatever": PLAIN})
                self.assertNotIn(ALICE, r.text)
            bad = self.env.raw(f"GET /runs?token={ALICE} HTTP/1.0 garbage\r\nAuthorization: Bearer {BOB}\r\n\r\n".encode())
            self.env.req("POST", "/runs", b"{broken", token=PLAIN)
            self.env.req("GET", "/runs/r-000000000000", token=ALICE)
        logged = out.getvalue()
        for tok in (ALICE, BOB, PLAIN):
            self.assertNotIn(tok, logged)
            self.assertNotIn(tok, bad.text if bad else "")

    def test_named_tokens_record_submitted_by(self):
        e = self.env
        ra = e.submit(spec(echo()), token=ALICE).json()
        rb = e.submit(spec(echo()), token=BOB).json()
        rp = e.submit(spec(echo()), token=PLAIN).json()
        self.assertEqual(e.wait(ra["id"])["submitted_by"], "alice")
        self.assertEqual(e.wait(rb["id"])["submitted_by"], "bob")
        self.assertEqual(e.wait(rp["id"])["submitted_by"], "token-x")
        listed = {r["id"]: r["submitted_by"] for r in e.req("GET", "/runs").json()["runs"]}
        self.assertEqual((listed[ra["id"]], listed[rb["id"]]), ("alice", "bob"))

    def test_parse_tokens(self):
        t = parse_tokens("alice:" + "a" * 16 + ", bob:" + "b" * 20 + ",,", "c" * 20)
        self.assertEqual(sorted(t.values())[:2], ["alice", "bob"])
        self.assertTrue(any(v.startswith("token-") for v in t.values()))
        self.assertEqual(parse_tokens("x" * 16, "x" * 16), {"x" * 16: "token-" + parse_tokens("x" * 16)["x" * 16][6:]})
        self.assertEqual(parse_tokens("", None), {})
        for bad in ("short", "alice:short", "a b:" + "x" * 20, ":" + "x" * 20, "x" * 16 + " " + "y" * 16, "x" * 300, "n" * 40 + ":" + "x" * 20):
            with self.assertRaises(ValueError, msg=bad) as cm:
                parse_tokens(bad)
            self.assertNotIn("xxxxxxxxxxxxxxxx", str(cm.exception))
        with self.assertRaises(ValueError):
            parse_tokens("alice:" + "t" * 20 + ",bob:" + "t" * 20)
        # rotating a token for one name is fine
        self.assertEqual(len(parse_tokens("alice:" + "t" * 20 + ",alice:" + "u" * 20)), 2)

    def test_serve_refuses_short_or_missing_tokens(self):
        old = {k: os.environ.pop(k, None) for k in ("FLOW_API_TOKEN", "FLOW_API_TOKENS")}
        try:
            with tempfile.TemporaryDirectory() as d:
                with self.assertRaises(SystemExit):
                    serve(d, "127.0.0.1", 0, 1, "http://x", 5.0, catalog=fake_catalog())
                os.environ["FLOW_API_TOKEN"] = "short"
                with self.assertRaises(SystemExit) as cm:
                    serve(d, "127.0.0.1", 0, 1, "http://x", 5.0, catalog=fake_catalog())
                self.assertNotIn("short", str(cm.exception).replace("shorter", ""))
        finally:
            os.environ.pop("FLOW_API_TOKEN", None)
            for k, v in old.items():
                if v is not None:
                    os.environ[k] = v


# ------------------------------------------------------------------- request parsing


class ParsingTest(Base):
    def post(self, body: bytes, extra=""):
        head = f"POST /validate HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {ALICE}\r\nConnection: close\r\n{extra}"
        return self.env.raw(head.encode() + b"\r\n" + body)

    def test_content_length_variants(self):
        for cl, want in (("-1", 400), ("abc", 400), ("1_0", 400), ("+5", 400), ("0x10", 400), ("", 400), ("99999999999999999999", 400), ("5, 5", 400)):
            r = self.post(b"{}", f"Content-Length: {cl}\r\n")
            self.assertEqual(r.status, want, cl)
        r = self.post(b"{}", "Content-Length: 5000000\r\n")
        self.assertEqual(r.status, 413)
        r = self.post(b"{}", "Content-Length: 2\r\nContent-Length: 9\r\n")
        self.assertEqual(r.status, 400)
        r = self.post(b"", "")
        self.assertEqual(r.status, 200)  # no body: validated as a missing spec
        self.assertFalse(r.json()["ok"])

    def test_chunked_bodies(self):
        s = json.dumps(spec(echo())).encode()
        chunked = b"%x\r\n%s\r\n0\r\n\r\n" % (len(s), s)
        r = self.post(chunked, "Transfer-Encoding: chunked\r\n")
        self.assertEqual((r.status, r.json()["ok"]), (200, True))
        self.assertEqual(self.post(b"zz\r\nabc\r\n0\r\n\r\n", "Transfer-Encoding: chunked\r\n").status, 400)
        self.assertEqual(self.post(chunked, "Transfer-Encoding: chunked\r\nContent-Length: 5\r\n").status, 400)
        self.assertEqual(self.post(chunked, "Transfer-Encoding: gzip, chunked\r\n").status, 501)
        big = b"%x\r\n%s\r\n0\r\n\r\n" % (400_000, b"a" * 400_000)
        self.assertEqual(self.post(big, "Transfer-Encoding: chunked\r\n").status, 413)
        self.assertEqual(self.post(b"ffffffffff\r\n", "Transfer-Encoding: chunked\r\n").status, 400)

    def test_encoding_and_json_shape(self):
        j = lambda v: self.post(v if isinstance(v, bytes) else json.dumps(v).encode(), "Content-Length: %d\r\n" % len(v if isinstance(v, bytes) else json.dumps(v).encode()))
        self.assertEqual(j(b'{"a": "\xff\xfe"}').status, 400)
        self.assertEqual(j(json.dumps(spec(echo())).encode("utf-16")).status, 400)
        self.assertEqual(j(b"\xef\xbb\xbf" + json.dumps(spec(echo())).encode()).status, 400)
        for not_object in ([], 5, "str", None, True):
            r = j(not_object)
            self.assertEqual(r.status, 200)
            self.assertFalse(r.json()["ok"], not_object)
        for bad in (b"{", b"{'a': 1}", b'{"a": 1,}', b"NaN", b'{"a": NaN}', b'{"a": Infinity}', b'{"a": -Infinity}', b'{"a": 1e999}',
                    b'{"a": %s}' % (b"9" * 40), b'{"a": 1, "a": 2}', b'{"a": "\\ud800"}', b'{"a": "x\\u0000y"}'):
            self.assertEqual(j(bad).status, 400, bad)

    def test_deep_nesting_is_400_not_a_crash(self):
        for depth in (30, 1000, 100_000):
            body = b"[" * depth + b"]" * depth
            r = self.post(body, "Content-Length: %d\r\n" % len(body))
            self.assertEqual(r.status, 400, depth)
        body = b'{"a":' * 100_000 + b"1" + b"}" * 100_000
        self.assertEqual(self.post(body, "Content-Length: %d\r\n" % len(body)).status, 413)  # over the body cap
        self.assertEqual(self.env.req("GET", "/healthz", token=None).status, 200)

    def test_giant_string_and_many_steps(self):
        body = json.dumps({"x": "a" * 300_000}).encode()
        self.assertEqual(self.post(body, "Content-Length: %d\r\n" % len(body)).status, 413)
        env = Env(limits=dataclasses.replace(LIM, max_body_bytes=4_000_000))
        try:
            t0 = time.monotonic()
            r = env.req("POST", "/runs", spec(*[echo(f"s{i}") for i in range(10_000)]))
            self.assertLess(time.monotonic() - t0, 3)
            self.assertEqual(r.status, 422)
            self.assertTrue(any("steps" in m for m in r.json()["errors"]))
        finally:
            env.close()

    def test_reference_scanner_is_linear(self):
        # "${" * 100000 used to take 100 s (quadratic regex) and froze every thread
        for evil in ("${" * 90_000, "${a" * 60_000, "$" * 150_000 + "{", "${steps." * 20_000, "${" + "a." * 80_000):
            t0 = time.monotonic()
            r = self.env.req("POST", "/validate", spec(echo(value=evil)), timeout=20)
            took = time.monotonic() - t0
            self.assertEqual(r.status, 200)
            self.assertLess(took, 3, evil[:12])
        t0 = time.monotonic()
        specmod.refs_in("${" * 120_000)
        specmod.resolve("${" * 120_000, {})
        self.assertLess(time.monotonic() - t0, 2)

    def test_transfer_encoding_must_be_exactly_chunked(self):
        s = json.dumps(spec(echo())).encode()
        chunked = b"%x\r\n%s\r\n0\r\n\r\n" % (len(s), s)
        for te in ("chunked\x0b", "chunked\x0c", "xchunked", "chunked, identity", "identity"):
            self.assertIn(self.post(chunked, f"Transfer-Encoding: {te}\r\n").status, (400, 501), te)
        self.assertEqual(self.post(chunked, "Transfer-Encoding:  Chunked \r\n").status, 200)

    def test_limits_from_env(self):
        lim = specmod.Limits.from_env({"FLOW_MAX_STEPS": "7", "FLOW_STEP_TIMEOUT_S": "1.5", "FLOW_MAX_OPEN_RUNS_PER_TOKEN": " 3 ", "FLOW_MAX_CONNECTIONS": ""})
        self.assertEqual((lim.max_steps, lim.step_timeout_s, lim.max_open_runs_per_token, lim.max_connections), (7, 1.5, 3, 128))
        for bad in ({"FLOW_MAX_STEPS": "x"}, {"FLOW_MAX_STEPS": "0"}, {"FLOW_MAX_STEPS": "-1"}, {"FLOW_MAX_STEPS": "1.5"}, {"FLOW_STEP_TIMEOUT_S": "nan"}, {"FLOW_STEP_TIMEOUT_S": "inf"}):
            with self.assertRaises(ValueError, msg=bad):
                specmod.Limits.from_env(bad)

    def test_unicode_oddities_and_null_bytes(self):
        e = self.env
        for name in ("a\n", "name\u202egnp", "x\x00y", "\u0430dmin", " leading", "", "a" * 65, "tab\t"):
            r = e.req("POST", "/runs", dict(spec(echo()), name=name))
            self.assertIn(r.status, (400, 422), repr(name))
        for sid in ("a\n", "\u0661", "A", "a b", "a" * 33, "ａ", "a\u0000"):
            r = e.req("POST", "/runs", spec(echo(sid)))
            self.assertIn(r.status, (400, 422), repr(sid))
        r = e.req("POST", "/runs", spec(echo(value="has\x00nul")))
        self.assertEqual(r.status, 400)
        # non-ASCII is fine inside values, and survives the round trip
        run = e.run(spec(echo(value="h\u00e9llo \u2603 \U0001f600")))
        self.assertEqual(run["status"], "succeeded")
        self.assertEqual(e.req("GET", f"/runs/{run['id']}/steps/a").json()["value"], "h\u00e9llo \u2603 \U0001f600")

    def test_wrapper_strictness(self):
        e = self.env
        self.assertEqual(e.req("POST", "/runs", {"spec": spec(echo()), "inputs": []}).status, 400)
        self.assertEqual(e.req("POST", "/runs", {"spec": spec(echo()), "inputs": "abc"}).status, 400)
        self.assertEqual(e.req("POST", "/runs", {"spec": spec(echo()), "extra": 1}).status, 400)
        r = e.req("POST", "/validate", {"spec": spec(echo()), "inputs": {"zzz": 1}})
        self.assertFalse(r.json()["ok"])
        # hostile shapes inside an otherwise valid spec must give 422 reports, never 500
        hostile = [
            spec({"id": "a", "tool": ["t.echo"]}),
            spec({"id": "a", "tool": {"x": 1}}),
            spec(echo(needs="abc")),
            spec(echo(needs=[["a"]])),
            spec(echo(needs=5)),
            spec(echo(concurrency=[1])),
            spec(echo(est_items="3")),
            spec(echo(timeout_s="9")),
            spec(echo(approval="yes")),
            spec(echo(on_error=["continue"])),
            spec({"id": "a", "tool": "t.echo", "args": "str"}),
            spec({"id": "a", "tool": "t.echo", "args": ["x"]}),
            spec(echo(), inputs=[1]),
            spec(echo(), inputs={"x": "string"}),
            spec(echo(), inputs={"x": {"type": ["string"]}}),
            spec(echo(), inputs={"x": {"type": "string", "required": "yes"}}),
            spec(echo(), budget=[1]),
            spec(echo(), budget={"usd_max": True}),
            spec(echo(), budget={"usd_max": "1"}),
            spec(echo(), outputs=[1]),
            spec(echo(), outputs={"o": "${steps.a}"}),
            spec(echo(), outputs={"o": "${}"}),
            spec(echo(), steps="x"),
            dict(spec(echo()), steps=[5, None, "x", [], {}]),
            spec({"id": "m", "tool": "t.echo", "map_over": 5, "args": {"value": "${item}"}}),
            spec({"id": "m", "tool": "t.echo", "map_over": {"a": 1}, "args": {"value": "${item}"}}),
            spec({"id": "m", "tool": "t.echo", "map_over": "${item}", "args": {"value": "x"}}),
            spec({"id": "m", "tool": "t.echo", "args": {"value": "${steps.m.value}"}}),
            spec(echo(value="${steps." + ".".join("a" * 5000) + "}")),
        ]
        for s in hostile:
            r = e.req("POST", "/runs", s)
            self.assertEqual(r.status, 422, (s, r.text[:200]))
            r = e.req("POST", "/validate", s)
            self.assertEqual((r.status, r.json()["ok"]), (200, False), s)

    def test_validation_input_type_rules_do_not_coerce(self):
        c = fake_catalog()

        def errs(itype, value):
            s = spec({"id": "a", "tool": "t.echo", "args": {"value": "x"}}, inputs={"x": {"type": itype, "required": True}})
            return specmod.validate(s, c, {"x": value})["errors"]

        self.assertTrue(errs("integer", "3"))
        self.assertTrue(errs("integer", 3.0))
        self.assertTrue(errs("integer", True))
        self.assertTrue(errs("integer", 2**70))
        self.assertTrue(errs("number", True))
        self.assertTrue(errs("number", "1.5"))
        self.assertTrue(errs("boolean", 1))
        self.assertTrue(errs("boolean", "true"))
        self.assertTrue(errs("string", 5))
        self.assertTrue(errs("string", ""))
        self.assertTrue(errs("list", "a,b"))
        self.assertTrue(errs("list", []))
        self.assertTrue(errs("json", {}))
        self.assertTrue(errs("json", "{}"))
        self.assertFalse(errs("integer", 3))
        self.assertFalse(errs("number", 3))
        self.assertFalse(errs("number", 3.5))
        self.assertFalse(errs("boolean", False))
        self.assertFalse(errs("json", {"a": 1}))


# --------------------------------------------------------------- slow clients, caps


class SlowClientTest(unittest.TestCase):
    def test_slowloris_headers_are_dropped(self):
        env = Env()
        try:
            s = socket.create_connection(("127.0.0.1", env.port), timeout=8)
            s.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\nX-Slow: ")
            t0 = time.monotonic()
            closed = False
            while time.monotonic() - t0 < 6:
                try:
                    s.sendall(b"a")
                except OSError:
                    closed = True
                    break
                time.sleep(0.25)
                s.settimeout(0.01)
                try:
                    if s.recv(10) == b"":
                        closed = True
                        break
                except (socket.timeout, BlockingIOError):
                    pass
                except OSError:
                    closed = True
                    break
            self.assertTrue(closed, "server kept a drip-feeding client")
            self.assertLess(time.monotonic() - t0, 4)
            self.assertEqual(env.req("GET", "/healthz", token=None).status, 200)
        finally:
            env.close()

    def test_body_drip_gets_408_and_idle_keepalive_is_closed(self):
        env = Env()
        try:
            s = socket.create_connection(("127.0.0.1", env.port), timeout=8)
            s.sendall(f"POST /validate HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {ALICE}\r\nContent-Length: 100\r\n\r\n".encode())
            t0 = time.monotonic()
            resp = None
            for _ in range(40):
                try:
                    s.sendall(b" ")
                except OSError:
                    break
                time.sleep(0.2)
                s.settimeout(0.01)
                try:
                    resp = read_response(s)
                    break
                except (socket.timeout, BlockingIOError):
                    continue
            self.assertLess(time.monotonic() - t0, 5)
            self.assertTrue(resp is None or resp.status == 408, resp and resp.status)
            s.close()
            # an idle keep-alive connection is closed after idle_timeout_s
            s = socket.create_connection(("127.0.0.1", env.port), timeout=8)
            s.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
            self.assertEqual(read_response(s).status, 200)
            t0 = time.monotonic()
            s.settimeout(6)
            self.assertEqual(s.recv(10), b"")
            self.assertLess(time.monotonic() - t0, 5)
        finally:
            env.close()

    def test_connection_cap_returns_503(self):
        env = Env(limits=dataclasses.replace(LIM, max_connections=3, idle_timeout_s=10.0))
        try:
            held = []
            for _ in range(3):
                s = socket.create_connection(("127.0.0.1", env.port), timeout=5)
                s.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
                self.assertEqual(read_response(s).status, 200)
                held.append(s)  # keep-alive: still holding a slot
            r = env.req("GET", "/healthz", token=None)
            self.assertEqual(r.status, 503)
            held[0].close()
            time.sleep(0.5)
            self.assertEqual(env.req("GET", "/healthz", token=None).status, 200)
            for s in held:
                s.close()
        finally:
            env.close()


# ----------------------------------------------------- spec resource limits and refs


class LimitsAndRefsTest(Base):
    def test_reference_expansion_bomb(self):
        e = self.env
        big = "z" * 20_000
        bomb = spec(echo(value="${inputs.big}" * 10), inputs={"big": {"type": "string", "required": True}})
        r = e.submit(bomb, {"big": big})
        self.assertEqual(r.status, 202)
        state = e.wait(r.json()["id"])
        self.assertEqual(state["status"], "failed")
        self.assertIn("references expand", state["error"])
        self.assertEqual(CALLS, [])
        # a single full reference is fine; so is repeating a small value
        ok = spec(echo(value="${inputs.big}"), inputs={"big": {"type": "string", "required": True}})
        self.assertEqual(e.run(ok, {"big": big})["status"], "succeeded")
        # nested containers count too
        lst = spec({"id": "j", "tool": "t.jsonp", "args": {"obj": {"a": ["${inputs.big}"] * 4, "b": ["${inputs.big}"] * 4}}}, inputs={"big": {"type": "string", "required": True}})
        self.assertEqual(e.run(lst, {"big": big})["status"], "failed")

    def test_unit_resolve_limits_and_no_rescan(self):
        scope = {"inputs": {"s": "${inputs.s}", "big": "a" * 1000}, "steps": {}, "run": {"id": "r"}}
        self.assertEqual(specmod.resolve("x${inputs.s}y", scope), "x${inputs.s}y")  # substituted text is not expanded again
        self.assertEqual(specmod.resolve("${inputs.s}", scope), "${inputs.s}")
        with self.assertRaises(specmod.RefTooLarge):
            specmod.resolve("${inputs.big}${inputs.big}", scope, 1500)
        with self.assertRaises(specmod.RefTooLarge):
            specmod.resolve({"a": "${inputs.big}", "b": "${inputs.big}"}, scope, 1500)
        self.assertEqual(len(specmod.resolve("${inputs.big}", scope, 1500)), 1000)

    def test_step_output_with_ref_text_is_not_reexpanded(self):
        s = spec(
            {"id": "a", "tool": "t.echo", "args": {"value": "${inputs.x}"}},
            {"id": "b", "tool": "t.echo", "args": {"value": "pre ${steps.a.value} post"}},
            inputs={"x": {"type": "string", "required": True}},
            outputs={"b": "${steps.b.value}"},
        )
        run = self.env.run(s, {"x": "${inputs.x}${run.id}"})
        self.assertEqual(run["status"], "succeeded")
        self.assertEqual(self.env.req("GET", f"/runs/{run['id']}/outputs").json()["b"], "pre ${inputs.x}${run.id} post")

    def test_nested_refs_inside_nested_dicts(self):
        s = spec(
            {"id": "j", "tool": "t.jsonp", "args": {"obj": {"a": {"b": ["${inputs.n}", {"c": "id=${run.id}"}]}}}},
            inputs={"n": {"type": "integer", "required": True}},
            outputs={"o": "${steps.j.obj}"},
        )
        run = self.env.run(s, {"n": 7})
        out = self.env.req("GET", f"/runs/{run['id']}/outputs").json()["o"]
        self.assertEqual(out["a"]["b"][0], 7)
        self.assertEqual(out["a"]["b"][1]["c"], "id=" + run["id"])

    def test_arg_type_confusion(self):
        e = self.env
        for s in (
            spec({"id": "a", "tool": "t.ints", "args": {"n": True}}),
            spec({"id": "a", "tool": "t.ints", "args": {"n": "3"}}),
            spec({"id": "a", "tool": "t.ints", "args": {"n": 3.0}}),
            spec({"id": "a", "tool": "t.ints", "args": {"n": 11}}),
            spec({"id": "a", "tool": "t.listy", "args": {"items": "abc"}}),
            spec({"id": "a", "tool": "t.listy", "args": {"items": []}}),
            spec({"id": "a", "tool": "t.jsonp", "args": {"obj": {}}}),
            spec({"id": "a", "tool": "t.echo", "args": {"value": ["x"]}}),
            spec({"id": "a", "tool": "t.echo", "args": {"value": 5}}),
        ):
            self.assertEqual(e.req("POST", "/runs", s).status, 422, s)
        # through a reference the check happens at run time and fails the step, not the server
        s = spec(
            {"id": "a", "tool": "t.ints", "args": {"n": "${inputs.flag}"}},
            inputs={"flag": {"type": "boolean", "required": True}},
        )
        state = e.run(s, {"flag": True})
        self.assertEqual(state["status"], "failed")
        self.assertIn("argument `n` must be an integer", state["error"])
        s = spec({"id": "a", "tool": "t.listy", "args": {"items": "${inputs.t}"}}, inputs={"t": {"type": "string", "required": True}})
        self.assertEqual(e.run(s, {"t": "a,b"})["status"], "failed")

    def test_map_limits(self):
        e = self.env
        too_many = spec({"id": "m", "tool": "t.echo", "map_over": [str(i) for i in range(201)], "args": {"value": "${item}"}})
        self.assertEqual(e.req("POST", "/runs", too_many).status, 422)
        for est in (0, -5, 10**9, True, 1.5, "3"):
            s = spec({"id": "m", "tool": "t.cost", "map_over": "${inputs.xs}", "est_items": est, "args": {"value": "${item}"}},
                     inputs={"xs": {"type": "list", "required": True}}, budget={"usd_max": 1})
            self.assertEqual(e.req("POST", "/runs", dict(s)).status, 422, est)
        for conc in (0, 5, -1, True, 2.0, "2"):
            s = spec({"id": "m", "tool": "t.echo", "map_over": ["a"], "concurrency": conc, "args": {"value": "${item}"}})
            self.assertEqual(e.req("POST", "/runs", s).status, 422, conc)
        # a ref that resolves to 201 items fails the step at run time
        s = spec({"id": "m", "tool": "t.echo", "map_over": "${inputs.xs}", "args": {"value": "${item}"}}, inputs={"xs": {"type": "list", "required": True}})
        state = e.run(s, {"xs": [str(i) for i in range(201)]})
        self.assertEqual(state["status"], "failed")
        self.assertIn("limit is 200", state["error"])
        state = e.run(s, {"xs": "not a list"} and {"xs": ["a"]})
        self.assertEqual(state["status"], "succeeded")

    def test_spec_size_steps_and_outputs_limits(self):
        e = self.env
        r = e.req("POST", "/runs", spec(*[echo(f"s{i}") for i in range(51)]))
        self.assertEqual(r.status, 422)
        fat = spec(echo(), description="d" * (specmod.DEFAULT_LIMITS.max_spec_bytes + 10))
        body = json.dumps(fat).encode()
        env = Env(limits=dataclasses.replace(LIM, max_body_bytes=2_000_000))
        try:
            r = env.req("POST", "/runs", body)
            self.assertEqual(r.status, 422)
            self.assertTrue(any("bytes" in m for m in r.json()["errors"]))
        finally:
            env.close()
        many = spec(echo(), outputs={f"o{i}": "${steps.a.value}" for i in range(101)})
        self.assertEqual(e.req("POST", "/runs", many).status, 422)
        deep = {"id": "a", "tool": "t.jsonp", "args": {"obj": json.loads("[" * 30 + "1" + "]" * 30)}}
        self.assertEqual(e.req("POST", "/runs", spec(deep)).status, 400)

    def test_est_cost_over_budget_and_cap(self):
        e = self.env
        s = spec({"id": "m", "tool": "t.cost", "map_over": ["a"] * 5, "args": {"value": "${item}"}}, budget={"usd_max": 1})
        r = e.req("POST", "/runs", s)
        self.assertEqual(r.status, 422)
        self.assertTrue(any("over budget" in m for m in r.json()["errors"]))
        s["budget"]["usd_max"] = 6
        self.assertTrue(any("per-run cap" in m for m in e.req("POST", "/runs", s).json()["errors"]))
        for bad in (-1, float("nan")):
            body = json.dumps(dict(s, budget={"usd_max": bad})).encode()
            self.assertIn(e.req("POST", "/runs", body).status, (400, 422))

    def test_calls_per_run_limit(self):
        env = Env(limits=dataclasses.replace(LIM, max_calls_per_run=3))
        try:
            lit = spec({"id": "m", "tool": "t.echo", "map_over": ["a"] * 5, "args": {"value": "${item}"}})
            r = env.req("POST", "/runs", lit)
            self.assertEqual(r.status, 422)
            self.assertTrue(any("tool calls" in m for m in r.json()["errors"]))
            ref = spec({"id": "m", "tool": "t.echo", "map_over": "${inputs.xs}", "on_error": "continue", "args": {"value": "${item}"}},
                       inputs={"xs": {"type": "list", "required": True}})
            state = env.run(ref, {"xs": list("abcde")})
            self.assertEqual(state["status"], "failed")  # not swallowed by on_error: continue
            self.assertIn("call limit", state["error"])
            self.assertEqual(len([c for c in CALLS if c.startswith("echo")]), 3)
        finally:
            env.close()

    def test_per_token_open_run_limit(self):
        env = Env(limits=dataclasses.replace(LIM, max_open_runs_per_token=3, max_running_per_token=1), workers=1)
        try:
            ids = []
            for i in range(3):
                r = env.submit(spec(sleeper(seconds=0.8)), token=ALICE)
                self.assertEqual(r.status, 202)
                ids.append(r.json()["id"])
            r = env.submit(spec(sleeper(seconds=0.8)), token=ALICE)
            self.assertEqual(r.status, 429)
            self.assertIn("retry-after", r.headers)
            self.assertIn("alice", r.json()["error"])
            self.assertEqual(env.submit(spec(echo()), token=BOB).status, 202)  # another token is unaffected
            # a replayed idempotent submit is not a new run and never hits the limit
            ok = env.submit(spec(echo()), token=BOB, key="same")
            self.assertEqual(ok.status, 202)
            self.assertEqual(env.submit(spec(echo()), token=BOB, key="same").status, 200)
            env.req("POST", f"/runs/{ids[2]}/cancel")
            self.assertEqual(env.req("GET", f"/runs/{ids[2]}").json()["status"], "cancelled")
            self.assertEqual(env.submit(spec(echo()), token=ALICE).status, 202)  # a slot freed up
            for rid in ids:
                env.wait(rid, ("succeeded", "cancelled"))
        finally:
            env.close()

    def test_per_token_running_limit_lets_other_tokens_through(self):
        env = Env(limits=dataclasses.replace(LIM, max_running_per_token=1), workers=2)
        try:
            a1 = env.submit(spec(sleeper(seconds=1.0)), token=ALICE).json()["id"]
            a2 = env.submit(spec(sleeper(seconds=0.1)), token=ALICE).json()["id"]
            time.sleep(0.3)
            b = env.submit(spec(echo()), token=BOB).json()["id"]
            self.assertEqual(env.wait(b)["status"], "succeeded")  # bob is not stuck behind alice
            self.assertEqual(env.req("GET", f"/runs/{a2}").json()["status"], "queued")
            self.assertEqual(env.wait(a1)["status"], "succeeded")
            self.assertEqual(env.wait(a2)["status"], "succeeded")
        finally:
            env.close()


# ----------------------------------------------------------------------- idempotency


class IdempotencyTest(Base):
    def test_same_key_same_body_same_run_and_different_body_409(self):
        e = self.env
        s1, s2 = spec(echo(value="one")), spec(echo(value="two"))
        a = e.submit(s1, key="k-1")
        self.assertEqual(a.status, 202)
        b = e.submit(s1, key="k-1")
        self.assertEqual((b.status, b.json()["id"], b.json()["created"]), (200, a.json()["id"], False))
        c = e.submit(s2, key="k-1")
        self.assertEqual(c.status, 409)
        self.assertEqual(c.json()["id"], a.json()["id"])
        d = e.submit(s1, inputs={}, key="k-1")  # {} inputs equals no inputs
        self.assertEqual(d.status, 200)
        # keys are per token
        f = e.submit(s2, key="k-1", token=BOB)
        self.assertEqual(f.status, 202)
        self.assertNotEqual(f.json()["id"], a.json()["id"])

    def test_concurrent_same_key_creates_exactly_one_run(self):
        e = self.env
        before = set(p.name for p in Path(e.tmp.name).iterdir())
        results, barrier = [], threading.Barrier(12)

        def go():
            barrier.wait()
            results.append(e.submit(spec(echo(value="race")), key="race-key"))

        threads = [threading.Thread(target=go) for _ in range(12)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual({r.json()["id"] for r in results}, {results[0].json()["id"]})
        self.assertEqual(sorted(r.status for r in results), [200] * 11 + [202])
        new = [p for p in set(p.name for p in Path(e.tmp.name).iterdir()) - before if p.startswith("r-")]
        self.assertEqual(len(new), 1)
        e.wait(results[0].json()["id"])
        self.assertEqual(CALLS.count("echo:race"), 1)

    def test_key_charset_and_length(self):
        e = self.env
        for key in ("a" * 129, "has space", "semi;colon", "slash/slash", "q?x", "", "tab\there", "\x7f"):
            r = e.req("POST", "/runs", {"spec": spec(echo())}, headers={"Idempotency-Key": key})
            self.assertEqual(r.status, 400, repr(key))
        self.assertEqual(e.submit(spec(echo()), key="a" * 128).status, 202)
        self.assertEqual(e.submit(spec(echo()), key="Ab9._:~-").status, 202)
        payload = (
            f"POST /runs HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {ALICE}\r\nIdempotency-Key: a\r\nIdempotency-Key: b\r\n"
            f"Content-Length: 2\r\nConnection: close\r\n\r\n{{}}"
        )
        self.assertEqual(e.raw(payload.encode()).status, 400)
        payload = f"POST /runs HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {ALICE}\r\nIdempotency-Key: emoji\U0001f600\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{{}}"
        self.assertEqual(e.raw(payload.encode("utf-8")).status, 400)


# ---------------------------------------------------------- paths, files, run ids


class PathTest(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        run = cls.env.run(spec(echo(), {"id": "l", "tool": "t.link"}))
        cls.rid = run["id"]
        cls.state = run

    def get(self, path):
        return self.env.req("GET", path)

    def test_files_are_served_and_listed(self):
        self.assertEqual(self.state["status"], "succeeded", self.state)
        files = self.get(f"/runs/{self.rid}/files").json()["files"]
        self.assertIn("steps/a/note.txt", files)
        self.assertIn("steps/l/ok.txt", files)
        self.assertNotIn("steps/l/evil.txt", files)  # a symlink out of the run is not offered
        r = self.get(f"/runs/{self.rid}/files/steps/a/note.txt")
        self.assertEqual((r.status, r.text, r.headers["content-type"].split(";")[0]), (200, "hi", "text/plain"))
        self.assertEqual(r.headers["x-content-type-options"], "nosniff")

    def test_traversal_variants(self):
        rid = self.rid
        variants = [
            "files/../state.json", "files/%2e%2e/state.json", "files/..%2fstate.json", "files/%2e%2e%2fstate.json",
            "files/steps/%2e%2e/%2e%2e/state.json", "files/steps/a/../../state.json", "files/%252e%252e/state.json",
            "files/..%5cstate.json", "files/..\\state.json", "files/%2fetc%2fpasswd", "files//etc/passwd", "files/%00", "files/steps/a/note.txt%00.png",
            "files/\u2024\u2024/state.json", "files/%E2%80%A4%E2%80%A4/state.json", "files/%EF%BC%8E%EF%BC%8E/state.json",
            "files/%c0%ae%c0%ae/state.json", "files/%e0%80%ae/state.json", "files/spec.json", "files/inputs.json", "files/run.log",
            "files/state.json", "files/outputs.json", "files/CANCEL", "files/steps/l/evil.txt", "files/steps/l/evildir/passwd",
            "files/steps/a", "files/steps", "files/steps/a/", "files/./steps/a/note.txt", "files/steps//a/note.txt",
            "files/" + "a/" * 500, "files/" + "%2e%2e/" * 50 + "etc/passwd", "files/ steps/a/note.txt", "files/steps/a/NOTE.TXT",
        ]
        for v in variants:
            r = self.get(f"/runs/{rid}/" + quote(v, safe="/%\\"))
            self.assertIn(r.status, (400, 404), (v, r.status))
            for needle in ("spec_version", "root:", "\"status\""):
                self.assertNotIn(needle, r.text, v)
        # raw, unnormalised request targets (clients like curl --path-as-is)
        for target in (f"/runs/{rid}/files/../state.json", f"/runs/{rid}/files/steps/../../state.json", f"/runs/{rid}/../../etc/passwd", "/../etc/passwd"):
            r = self.env.raw(f"GET {target} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {ALICE}\r\nConnection: close\r\n\r\n".encode())
            self.assertIn(r.status, (400, 404), target)
            self.assertNotIn("spec_version", r.text)

    def test_run_id_probing(self):
        bodies = set()
        for rid in ("r-000000000000", "r-ffffffffffff", "R-000000000000", "r-00000000000", "r-0000000000000", "r-000000000000%0a", "r-00000000000g", "..", ".", "r-%00", "x" * 2000,
                    "%2e%2e", "r-%D9%A1%D9%A1%D9%A1", "_idempotency"):
            r = self.get(f"/runs/{rid}")
            self.assertEqual(r.status, 404, rid)
            if r.status == 404:
                bodies.add(r.body)
            for sub in ("outputs", "files", "steps/a", "cancel", "approve"):
                r = self.env.req("GET" if sub in ("outputs", "files", "steps/a") else "POST", f"/runs/{rid}/{sub}", {"step": "a"} if sub == "approve" else None)
                self.assertIn(r.status, (404, 414), (rid, sub))
        self.assertEqual(len(bodies), 1, "malformed and unknown ids must look the same")
        self.assertEqual(self.get(f"/runs/{self.rid}/steps/..").status, 404)
        self.assertEqual(self.get(f"/runs/{self.rid}/steps/A").status, 404)
        self.assertEqual(self.get(f"/runs/{self.rid}/steps/a%0a").status, 404)
        self.assertEqual(self.get(f"/runs/{self.rid}%0a").status, 404)

    def test_load_structure_refuses_escapes_and_symlinks(self):
        with tempfile.TemporaryDirectory() as d:
            run_dir = Path(d) / "run"
            (run_dir / "steps" / "a").mkdir(parents=True)
            (run_dir / "steps" / "a" / "model.pdb").write_text("ATOM      1  N   MET A   1\nEND\n")
            outside = Path(d) / "secret.txt"
            outside.write_text("TOP SECRET")
            (run_dir / "steps" / "a" / "link.txt").symlink_to(outside)
            (run_dir / "steps" / "a" / "dirlink").symlink_to(d)
            ctx = cat.Ctx(run_dir=run_dir, step_dir=run_dir, repo=cat.REPO, idempotency_key="k")
            for bad in (
                f"file:{outside}", "file:../secret.txt", "file:steps/a/../../../secret.txt", "file:steps/a/link.txt", "file:steps/a/dirlink/secret.txt",
                "file:/etc/passwd", "file:\\etc\\passwd", "file:steps/a/\x00", "file:", "file:.", "file:steps", "pdb:../../x", "pdb:7DJ", "pdb:7DJN/../x", "steps/../../secret.txt",
                "file:" + "../" * 40 + "etc/passwd", "file:\u2024\u2024/secret.txt",
            ):
                try:
                    out = cat.load_structure(bad, ctx)
                except StepError:
                    continue
                self.fail(f"{bad!r} was accepted and returned {out[:20]!r}")
            self.assertIn("ATOM", cat.load_structure("file:steps/a/model.pdb", ctx))


# ------------------------------------------------------------- HTTP semantics


class HttpSemanticsTest(Base):
    def test_head_options_and_wrong_methods(self):
        e = self.env
        rid = e.run(spec(echo()))["id"]
        for path in ("/healthz", "/about", "/skill.md", "/schema.json", "/catalog", f"/runs/{rid}", "/runs", f"/runs/{rid}/files"):
            g = e.req("GET", path)
            h = e.req("HEAD", path)
            self.assertEqual((h.status, h.body), (200, b""), path)
            self.assertEqual(h.headers["content-length"], str(len(g.body)), path)
            self.assertEqual(h.headers["content-type"], g.headers["content-type"])
        r = e.req("OPTIONS", "/runs", token=None)
        self.assertEqual((r.status, r.body), (204, b""))
        self.assertIn("allow", r.headers)
        self.assertEqual(e.req("OPTIONS", "*", token=None).status, 204)
        for method, path, allow in (
            ("POST", "/healthz", "GET"), ("PUT", "/healthz", "GET"), ("DELETE", "/catalog", "GET"), ("POST", "/skill.md", "GET"), ("POST", "/about", "GET"),
            ("GET", "/validate", "POST"), ("PUT", "/runs", "GET"), ("DELETE", "/runs", "GET"), ("PATCH", f"/runs/{rid}", "GET"),
            ("DELETE", f"/runs/{rid}", "GET"), ("GET", f"/runs/{rid}/cancel", "POST"), ("GET", f"/runs/{rid}/approve", "POST"),
            ("POST", f"/runs/{rid}/outputs", "GET"), ("POST", f"/runs/{rid}/files/steps/a/note.txt", "GET"), ("POST", f"/runs/{rid}", "GET"),
        ):
            r = e.req(method, path, b"{}" if method in ("POST", "PUT", "PATCH") else None)
            self.assertEqual(r.status, 405, (method, path))
            self.assertIn(allow, r.headers["allow"], (method, path))
            self.assertIn("error", r.json())
        # unauthenticated wrong method on a protected route is 401, not an information leak
        self.assertEqual(e.req("DELETE", "/runs", token=None).status, 401)
        self.assertEqual(e.req("PUT", "/nonexistent", b"x", token=None).status, 401)
        self.assertEqual(e.req("PUT", "/nonexistent", b"x").status, 404)
        r = e.raw(b"FOO /runs HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        self.assertIn(r.status, (501, 405))
        self.assertTrue(r.headers["content-type"].startswith("application/json"))

    def test_urls_slashes_and_lengths(self):
        e = self.env
        self.assertEqual(e.req("GET", "/runs/").status, 200)
        self.assertEqual(e.req("GET", "/healthz/", token=None).status, 200)
        for path in ("/runs//", "///x/y", "/runs/./", "/healthz//", "/runs/%2e", "/healthz%00", "/hea%6c%74hz%0a", "/runs//r-000000000000"):
            r = e.req("GET", path, token=None if "health" in path else ALICE)
            self.assertIn(r.status, (404,), path)
        self.assertEqual(e.req("GET", "//runs").status, 200)  # the standard library folds a leading // into /
        self.assertEqual(e.req("GET", "/" + "a" * 5000, token=None).status, 414)
        r = e.raw(b"GET /healthz HTTP/1.1\r\nHost: x\r\nX-Big: " + b"a" * 70_000 + b"\r\n\r\n")
        self.assertIn(r.status, (400, 431))
        r = e.raw(b"GET http://evil.example/healthz HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        self.assertEqual(r.status, 400)
        self.assertEqual(e.req("GET", "/healthz?a=" + "b" * 1500, token=None).status, 200)

    def test_every_response_has_length_type_and_security_headers(self):
        e = self.env
        rid = e.run(spec(echo()))["id"]
        cases = [
            e.req("GET", "/healthz", token=None), e.req("GET", "/skill.md", token=None), e.req("GET", "/runs"), e.req("GET", "/runs", token=None),
            e.req("GET", "/nope"), e.req("POST", "/runs", b"{bad"), e.req("POST", "/runs", {}), e.req("GET", f"/runs/{rid}"), e.req("GET", f"/runs/{rid}/files/steps/a/note.txt"),
            e.req("GET", f"/runs/{rid}/outputs"), e.req("PUT", "/runs", b"x"), e.req("GET", "/" + "a" * 5000), e.req("OPTIONS", "/runs"), e.req("GET", "/runs/r-000000000000"),
        ]
        for r in cases:
            if r.status != 204:
                self.assertEqual(int(r.headers["content-length"]), len(r.body), r.status)
            self.assertIn("content-type", r.headers)
            self.assertEqual(r.headers["x-content-type-options"], "nosniff")
            self.assertEqual(r.headers["cache-control"], "no-store")
            self.assertEqual(r.headers["x-frame-options"], "DENY")
            self.assertIn("default-src 'none'", r.headers["content-security-policy"])
            self.assertIn("strict-transport-security", r.headers)  # public_url is https
            self.assertNotIn("python", r.headers.get("server", "").lower())
            if r.status >= 400:
                self.assertTrue(r.headers["content-type"].startswith("application/json"), r.status)
                self.assertTrue("error" in r.json() or "errors" in r.json())

    def test_no_cors(self):
        e = self.env
        for method, path, tok in (("GET", "/healthz", None), ("GET", "/runs", ALICE), ("OPTIONS", "/runs", None), ("POST", "/runs", ALICE), ("GET", "/runs", None)):
            r = e.req(method, path, b"{}" if method == "POST" else None, token=tok, headers={
                "Origin": "https://evil.example", "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization"})
            self.assertFalse([h for h in r.headers if h.startswith("access-control-")], (method, path, r.headers))

    def test_keepalive_stays_in_sync_after_errors(self):
        e = self.env
        # 1. unauthenticated POST with a body: the body is never read, so the connection must close
        body = b'{"GET /healthz HTTP/1.1": 1}'
        s = socket.create_connection(("127.0.0.1", e.port), timeout=5)
        s.sendall(b"POST /runs HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body) + b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
        r1 = read_response(s)
        self.assertEqual(r1.status, 401)
        self.assertEqual(r1.headers["connection"], "close")
        s.settimeout(2)
        self.assertEqual(s.recv(100), b"")  # no desynchronised second response
        s.close()
        # 2. 413 with an unread body also closes
        s = socket.create_connection(("127.0.0.1", e.port), timeout=5)
        s.sendall(f"POST /runs HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {ALICE}\r\nContent-Length: 99999999\r\n\r\n".encode())
        r = read_response(s)
        self.assertEqual((r.status, r.headers["connection"]), (413, "close"))
        s.close()
        # 3. a good error that consumed its body keeps the connection usable
        conn = http.client.HTTPConnection("127.0.0.1", e.port, timeout=5)
        for _ in range(3):
            conn.request("POST", "/runs", body=b"{bad", headers={"Authorization": f"Bearer {ALICE}"})
            r = conn.getresponse()
            r.read()
            self.assertEqual(r.status, 400)
            conn.request("GET", "/healthz")
            r = conn.getresponse()
            r.read()
            self.assertEqual(r.status, 200)
        conn.close()
        # 4. client sends half a body and hangs up: the server survives and keeps serving
        s = socket.create_connection(("127.0.0.1", e.port), timeout=5)
        s.sendall(f"POST /runs HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {ALICE}\r\nContent-Length: 500\r\n\r\n".encode() + b"{" * 10)
        s.close()
        self.assertEqual(e.req("GET", "/healthz", token=None).status, 200)
        # 5. a client that vanishes mid-response does not hurt either
        rid = e.run(spec(echo()))["id"]
        for _ in range(20):
            s = socket.create_connection(("127.0.0.1", e.port), timeout=5)
            s.sendall(f"GET /runs/{rid} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {ALICE}\r\n\r\n".encode())
            s.close()
        self.assertEqual(e.req("GET", "/healthz", token=None).status, 200)

    def test_garbage_requests_do_not_kill_the_server(self):
        e = self.env
        for payload in (b"\x00\x01\x02\r\n\r\n", b"GET\r\n\r\n", b"GET / HTTP/9.9\r\n\r\n", b"\r\n\r\n\r\n", b"GET /healthz HTTP/1.1\r\nBadHeader\r\n\r\n",
                        b"GET /healthz HTTP/1.1\r\n" + b"X: y\r\n" * 200 + b"\r\n", b"POST /runs HTTP/1.1\r\nContent-Length: 5\r\n\r\nab"):
            try:
                e.raw(payload, timeout=3)
            except (OSError, ValueError, IndexError):
                pass
        self.assertEqual(e.req("GET", "/healthz", token=None).status, 200)

    def test_public_endpoints_leak_nothing_sensitive(self):
        secrets_found = {}
        env_file = cat.REPO / ".env"
        sources = dict(os.environ)
        if env_file.is_file():
            for line in env_file.read_text().splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    k, _, v = line.partition("=")
                    sources.setdefault(k.strip(), v.strip().strip("\"'"))
        for k, v in sources.items():
            if any(w in k.upper() for w in ("KEY", "TOKEN", "SECRET", "PASSWORD")) and len(v) >= 8:
                secrets_found[k] = v
        os.environ["FLOW_TEST_SECRET_KEY"] = "zzz-edge-secret-value-123"
        secrets_found["FLOW_TEST_SECRET_KEY"] = "zzz-edge-secret-value-123"
        env = Env(catalog=default_catalog(), start=False)
        try:
            for path in ("/healthz", "/about", "/skill.md", "/schema.json", "/catalog"):
                r = env.req("GET", path, token=None)
                self.assertEqual(r.status, 200, path)
                for name, value in secrets_found.items():
                    self.assertNotIn(value, r.text, f"{path} leaks the value of {name}")
                for needle in ("Signature=", "X-Amz-", "sig=", "Bearer ey", "BEGIN PRIVATE", "BEGIN OPENSSH", "/.ssh", "id_rsa", "id_ed25519", "api_key=", "token="):
                    self.assertNotIn(needle, r.text, f"{path} contains {needle}")
        finally:
            os.environ.pop("FLOW_TEST_SECRET_KEY", None)
            env.close()

    def test_real_catalog_validation_only(self):
        env = Env(catalog=default_catalog(), start=False)  # no workers: nothing can run
        try:
            good = spec(
                {"id": "parse", "tool": "local.parse_fasta", "args": {"text": ">a\nMKVLAAGIV\n"}},
                {"id": "qc", "tool": "local.qc", "map_over": "${steps.parse.sequences}", "args": {"sequence": "${item}"}},
            )
            r = env.req("POST", "/validate", good)
            self.assertEqual((r.status, r.json()["ok"]), (200, True), r.text)
            bad_specs = [
                spec({"id": "a", "tool": "shell.run", "args": {"cmd": "id"}}),
                spec({"id": "a", "tool": "local.parse_fasta", "args": {"text": "x", "cmd": "id"}}),
                spec({"id": "a", "tool": "nvidia.boltz2", "args": {"chains": {"A": "${inputs.nope}"}}}),
                spec({"id": "a", "tool": "nvidia.boltz2", "map_over": [], "args": {}}),
                spec({"id": "a", "tool": "nvidia.rfdiffusion_binder", "args": {"structure": "file:../../../etc/passwd"}}),
                dict(good, shell="rm -rf /"),
                spec({"id": "a", "tool": "local.parse_fasta", "args": {"text": "${steps.a.sequences}"}}),
                spec({"id": "a", "tool": "local.qc", "args": {"sequence": 5}}),
                spec({"id": "a", "tool": "local.parse_fasta", "args": {"text": ["x"]}}),
            ]
            for s in bad_specs:
                r = env.req("POST", "/validate", s)
                self.assertEqual(r.status, 200, s)
                self.assertFalse(r.json()["ok"], s)
            self.assertEqual(env.req("POST", "/runs", bad_specs[0]).status, 422)
            # budget: nothing in the default catalog may be run for free of the per-run cap
            over = dict(good, budget={"usd_max": 10**6})
            self.assertFalse(env.req("POST", "/validate", over).json()["ok"])
            # validation created no run; the store may open ledger dirs such as _index
            root = env.tmp.name
            runs = [name for name in os.listdir(root) if name.startswith("r-") and os.path.isdir(os.path.join(root, name))]
            self.assertEqual(runs, [])
        finally:
            env.close()


# ------------------------------------------------------------------------- engine


class EngineBase(unittest.TestCase):
    def setUp(self):
        CALLS.clear()
        self.env = Env(workers=2)

    def tearDown(self):
        HANG.set()
        self.env.close()
        HANG.clear()


class RetentionTest(unittest.TestCase):
    def test_oldest_finished_runs_are_pruned_and_unfinished_ones_kept(self):
        env = Env(limits=dataclasses.replace(LIM, max_kept_runs=10, max_open_runs_per_token=100), workers=2)
        try:
            ids = []
            for i in range(25):
                ids.append(env.run(spec(echo("a", f"r{i}")))["id"])
            gate = env.submit(spec({"id": "g", "tool": "t.approve", "args": {"value": "x"}})).json()["id"]
            env.wait(gate)
            for i in range(25):
                env.run(spec(echo("a", f"s{i}")))
            kept = [p for p in os.listdir(env.tmp.name) if p.startswith("r-")]
            self.assertLessEqual(len(kept), 12)
            self.assertIn(gate, kept)  # waiting_approval is not finished: never pruned
            self.assertNotIn(ids[0], kept)
            self.assertEqual(env.req("GET", f"/runs/{ids[0]}").status, 404)
            self.assertEqual(env.req("GET", "/runs").status, 200)
        finally:
            env.close()


class EngineSemanticsTest(EngineBase):
    def test_needs_orders_steps_without_references(self):
        s = spec(echo("b", "B", needs=["a"]), echo("a", "A"), echo("c", "C", needs=["b"]))
        run = self.env.run(s)
        self.assertEqual(run["status"], "succeeded")
        self.assertEqual(CALLS, ["echo:A", "echo:B", "echo:C"])
        self.assertFalse(self.env.req("POST", "/validate", spec(echo("a", needs=["ghost"]))).json()["ok"])

    def test_on_error_continue_versus_fail_and_outputs_with_failed_items(self):
        items = ["ok1", "bad", "ok2", "bad", "ok3"]
        s = spec({"id": "m", "tool": "t.boom", "map_over": items, "on_error": "continue", "concurrency": 3, "args": {"value": "${item}"}},
                 outputs={"v": "${steps.m.items.*.value}", "count": "${steps.m.count}", "all": "${steps.m.items}"})
        run = self.env.run(s)
        self.assertEqual(run["status"], "succeeded")
        self.assertEqual(sorted(run["steps"]["m"]["item_failures"]), ["item 1: this one is bad", "item 3: this one is bad"])
        out = self.env.req("GET", f"/runs/{run['id']}/outputs").json()
        self.assertEqual(out["v"], ["ok1", "ok2", "ok3"])
        self.assertEqual(out["count"], 5)
        self.assertEqual(out["all"][1], {"_error": "this one is bad"})
        s["steps"][0]["on_error"] = "fail"
        s["steps"][0]["concurrency"] = 1
        run = self.env.run(s)
        self.assertEqual(run["status"], "failed")
        self.assertIn("item 1: this one is bad", run["error"])
        # all items failing under continue is still a (loud) success of the run
        s["steps"][0].update(on_error="continue", map_over=["bad", "bad"])
        s["outputs"] = {"v": "${steps.m.items.*.value}"}
        run = self.env.run(s)
        self.assertEqual(run["status"], "succeeded")
        self.assertEqual(self.env.req("GET", f"/runs/{run['id']}/outputs").json()["v"], [])

    def test_failure_skips_the_rest_and_missing_ref_fails_cleanly(self):
        s = spec(echo("a", "A"), {"id": "b", "tool": "t.boom", "args": {"value": "bad"}}, echo("c", "${steps.b.value}"))
        run = self.env.run(s)
        self.assertEqual((run["status"], run["steps"]["a"]["status"], run["steps"]["b"]["status"], run["steps"]["c"]["status"]), ("failed", "done", "failed", "skipped"))
        self.assertEqual(self.env.req("POST", "/runs", spec(echo("a", "A"), echo("b", "${steps.a.items.3.value}"))).status, 422)
        s = spec({"id": "m", "tool": "t.echo", "map_over": ["x"], "args": {"value": "${item}"}}, echo("b", "${steps.m.items.7.value}"))
        run = self.env.run(s)  # passes validation (only the first field is checked); the missing item fails the step at run time
        self.assertEqual((run["status"], run["steps"]["b"]["status"]), ("failed", "failed"))
        self.assertIn("no value", run["error"])

    def test_budget_never_overspends_under_concurrency(self):
        for round_ in range(5):
            CALLS.clear()
            s = spec(
                {"id": "m", "tool": "t.cost", "map_over": "${inputs.xs}", "concurrency": 4, "on_error": "continue", "args": {"value": "${item}"}},
                inputs={"xs": {"type": "list", "required": True}}, budget={"usd_max": 2.0},
            )
            run = self.env.run(s, {"xs": [str(i) for i in range(12)]})
            self.assertEqual(run["status"], "failed", run)
            self.assertIn("budget exhausted", run["error"])
            self.assertLessEqual(run["spent_usd"], 2.0)
            self.assertEqual(len([c for c in CALLS if c.startswith("cost")]), 4)  # $2 / $0.5, exactly, never 5
            self.assertEqual(run["calls"], 4)

    def test_resume_after_partial_map_and_finished_step(self):
        s = spec(echo("a", "A"), {"id": "m", "tool": "t.echo", "needs": ["a"], "map_over": ["1", "2", "3"], "args": {"value": "${item}"}})
        run_id, _ = self.env.store.create(s, {}, submitted_by="alice")
        d = self.env.store.path(run_id)
        state = json.loads((d / "state.json").read_text())
        state["status"] = "running"
        state["steps"]["a"]["status"] = "done"
        (d / "steps" / "a").mkdir(parents=True)
        (d / "steps" / "a" / "output.json").write_text(json.dumps({"value": "A", "double": "AA"}))
        (d / "steps" / "m" / "items").mkdir(parents=True)
        (d / "steps" / "m" / "items" / "0.json").write_text(json.dumps({"value": "1"}))
        (d / "steps" / "m" / "items" / "1.json").write_text(json.dumps({"_error": "failed earlier"}))
        (d / "state.json").write_text(json.dumps(state))
        final = Executor(self.env.store).execute(run_id)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(CALLS, ["echo:3"])  # finished step, finished item and the item that already failed are not repeated

    def test_resume_with_changed_catalog_fails_instead_of_faking_success(self):
        s = spec(echo("a", "A"))
        run_id, _ = self.env.store.create(s, {}, submitted_by="alice")
        other = RunStore(self.env.tmp.name, Catalog([Tool("t.echo", "now blocked", "blocked", note="gone")]), 5.0, LIM)
        final = Executor(other).execute(run_id)
        self.assertEqual(final["status"], "failed")
        self.assertIn("no longer valid", final["error"])
        self.assertEqual(CALLS, [])


class WorkerSurvivalTest(EngineBase):
    def test_handler_failures_never_kill_the_worker_or_the_store(self):
        e = self.env
        one_worker = Env(workers=1)
        try:
            for tool, args in (
                ("t.exit", {}), ("t.kbd", {}), ("t.none", {}), ("t.dict", {}), ("t.setdata", {}), ("t.baddata", {}),
                ("t.huge", {"n": 500_000}), ("t.bigfile", {"n": 500_000}), ("t.badname", {"name": "../evil"}), ("t.badname", {"name": ".hidden"}),
                ("t.badname", {"name": "output.json"}), ("t.badname", {"name": "a" * 300}), ("t.badname", {"name": "x\ny"}), ("t.writer", {"n": 2_000_000}),
            ):
                run = one_worker.run(spec({"id": "a", "tool": tool, "args": args}))
                self.assertEqual(run["status"], "failed", (tool, args, run))
                self.assertTrue(run["error"].startswith("step a: "), run["error"])
                self.assertLess(len(run["error"]), 2000)
                ok = one_worker.run(spec(echo("a", "alive")))
                self.assertEqual(ok["status"], "succeeded", tool)  # the single worker thread is still there
            # a crash inside a map item with on_error: continue is an item error, not a dead run
            run = one_worker.run(spec({"id": "m", "tool": "t.exit", "map_over": ["a", "b"], "on_error": "continue", "args": {}}))
            self.assertEqual(run["status"], "succeeded")
            self.assertEqual(len(run["steps"]["m"]["item_failures"]), 2)
            self.assertIn("SystemExit", run["steps"]["m"]["item_failures"][0])
            self.assertEqual(one_worker.req("GET", "/runs").status, 200)
        finally:
            HANG.set()
            one_worker.close()
            HANG.clear()

    def test_nan_in_data_becomes_null(self):
        run = self.env.run(spec({"id": "n", "tool": "t.nan"}, outputs={"v": "${steps.n.v}", "w": "${steps.n.w}"}))
        self.assertEqual(run["status"], "succeeded")
        raw = self.env.req("GET", f"/runs/{run['id']}/steps/n").text
        self.assertNotIn("NaN", raw)
        self.assertNotIn("Infinity", raw)
        out = self.env.req("GET", f"/runs/{run['id']}/outputs")
        self.assertEqual(out.json(), {"v": None, "w": [None, 1.5]})

    def test_handler_cannot_mutate_what_later_items_see(self):
        s = spec({"id": "m", "tool": "t.mutate", "map_over": ["a", "b", "c"], "args": {"items": "${inputs.xs}"}},
                 inputs={"xs": {"type": "list", "required": True}}, outputs={"n": "${steps.m.items.*.n}"})
        run = self.env.run(s, {"xs": ["p", "q"]})
        self.assertEqual(self.env.req("GET", f"/runs/{run['id']}/outputs").json()["n"], [3, 3, 3])

    def test_run_log_is_one_line_per_event(self):
        run = self.env.run(spec({"id": "a", "tool": "t.newline"}))
        self.assertEqual(run["status"], "failed")
        log = (self.env.store.path(run["id"]) / "run.log").read_text()
        lines = log.splitlines()
        self.assertTrue(all(re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00 ", l) for l in lines), lines)
        self.assertEqual(sum(1 for l in lines if l.endswith("run succeeded")), 0)
        self.assertNotIn("\x1b", log)
        self.assertNotIn("\u2028", log)
        self.assertIn("\\n", log)
        self.assertIn("first\\n2030", run["error"].replace("\n", "\\n"))

    def test_secrets_never_reach_logs_or_state_even_in_named_token_form(self):
        os.environ["FLOW_API_TOKENS"] = "carol:carol-secret-token-value-1,dave:dave-secret-token-value-22"
        try:
            def leak(args, ctx):
                ctx.log("using carol-secret-token-value-1 now")
                raise StepError("remote said dave-secret-token-value-22 is wrong\ncarol-secret-token-value-1")

            store = RunStore(self.env.tmp.name + "/leak", Catalog([Tool("t.leak", "leak", "ok", (), {}, handler=leak)]), 5.0, LIM)
            rid, _ = store.create(spec({"id": "a", "tool": "t.leak"}), {})
            final = Executor(store).execute(rid)
            blob = json.dumps(final) + (store.path(rid) / "run.log").read_text()
            for secret in ("carol-secret-token-value-1", "dave-secret-token-value-22"):
                self.assertNotIn(secret, blob)
            self.assertIn("[redacted]", blob)
        finally:
            del os.environ["FLOW_API_TOKENS"]

    def test_disk_cap_stops_the_run_even_with_on_error_continue(self):
        s = spec({"id": "m", "tool": "t.writer", "map_over": ["a", "b", "c", "d"], "on_error": "continue", "args": {"n": "${item}"}})
        s["steps"][0]["map_over"] = [400_000] * 4
        s["steps"][0]["args"]["n"] = "${item}"
        run = self.env.run(s)
        self.assertEqual(run["status"], "failed")
        self.assertIn("disk limit", run["error"])
        used = eng._dir_size(self.env.store.path(run["id"]))
        self.assertLess(used, LIM.max_run_bytes + 100_000)


class TimeoutAndCancelTest(unittest.TestCase):
    def setUp(self):
        CALLS.clear()

    def test_step_timeout_cooperative_and_uncooperative(self):
        env = Env(workers=1, limits=dataclasses.replace(LIM, cancel_grace_s=0.4))
        try:
            run = env.run(spec(sleeper("s", seconds=5, timeout_s=0.4)))
            self.assertEqual(run["status"], "failed")
            self.assertIn("timed out after 0.4s", run["error"])
            self.assertNotIn("abandoned", run["error"])  # it noticed ctx.cancelled and stopped
            run = env.run(spec({"id": "h", "tool": "t.hang", "timeout_s": 0.4}))
            self.assertEqual(run["status"], "failed")
            self.assertIn("timed out", run["error"])
            self.assertIn("abandoned", run["error"])
            run = env.run(spec({"id": "h", "tool": "t.hang_short"}))  # the tool's own timeout_s
            self.assertIn("timed out after 0.4s", run["error"])
            self.assertEqual(env.run(spec(echo()))["status"], "succeeded")  # the only worker is free again
            for bad in (0, -1, True, "5", 10**9):
                self.assertEqual(env.req("POST", "/runs", spec(sleeper(timeout_s=bad))).status, 422, bad)
        finally:
            HANG.set()
            env.close()
            HANG.clear()

    def test_default_timeout_applies(self):
        env = Env(workers=1, limits=dataclasses.replace(LIM, step_timeout_s=0.3, cancel_grace_s=0.3))
        try:
            run = env.run(spec(sleeper(seconds=5)))
            self.assertEqual(run["status"], "failed")
            self.assertIn("timed out after 0.3s", run["error"])
        finally:
            env.close()

    def test_cancel_running_cooperative_and_uncooperative(self):
        env = Env(workers=2)
        try:
            # `after` depends on the sleeper: independent steps now run in parallel, so only a dependent step is guaranteed not to start after a cancel
            rid = env.submit(spec(sleeper(seconds=10), echo("after", "x", needs=["s"]))).json()["id"]
            env.wait(rid, ("running",))
            time.sleep(0.2)
            r = env.req("POST", f"/runs/{rid}/cancel")
            self.assertEqual(r.status, 202)
            self.assertEqual(env.req("POST", f"/runs/{rid}/cancel").status in (202, 409), True)  # double cancel
            state = env.wait(rid, ("cancelled",), timeout=5)
            self.assertEqual(state["status"], "cancelled")
            self.assertNotIn("echo:x", CALLS)
            self.assertEqual(env.req("POST", f"/runs/{rid}/cancel").status, 409)
            # a handler that ignores ctx.cancelled is abandoned after the grace period and the run still closes
            rid = env.submit(spec({"id": "h", "tool": "t.hang"})).json()["id"]
            env.wait(rid, ("running",))
            time.sleep(0.2)
            t0 = time.monotonic()
            env.req("POST", f"/runs/{rid}/cancel")
            self.assertEqual(env.wait(rid, ("cancelled",), timeout=5)["status"], "cancelled")
            self.assertLess(time.monotonic() - t0, 3)
        finally:
            HANG.set()
            env.close()
            HANG.clear()

    def test_cancel_queued_run_closes_immediately_and_never_runs(self):
        env = Env(workers=1, limits=dataclasses.replace(LIM, max_running_per_token=1))
        try:
            blocker = env.submit(spec(sleeper(seconds=1.5))).json()["id"]
            env.wait(blocker, ("running",))
            queued = env.submit(spec(echo("q", "never"))).json()["id"]
            self.assertEqual(env.req("GET", f"/runs/{queued}").json()["status"], "queued")
            r = env.req("POST", f"/runs/{queued}/cancel")
            self.assertEqual((r.status, r.json()["status"]), (202, "cancelled"))
            self.assertEqual(env.req("POST", f"/runs/{queued}/cancel").status, 409)
            env.req("POST", f"/runs/{blocker}/cancel")
            env.wait(blocker, ("cancelled",))
            time.sleep(0.5)
            self.assertNotIn("echo:never", CALLS)
            self.assertEqual(env.req("GET", f"/runs/{queued}").json()["status"], "cancelled")
        finally:
            env.close()

    def test_approve_cancel_races_and_wrong_states(self):
        env = Env(workers=2)
        try:
            def waiting(*steps):
                rid = env.submit(spec(*steps)).json()["id"]
                self.assertEqual(env.wait(rid)["status"], "waiting_approval")
                return rid

            gate = {"id": "g", "tool": "t.approve", "args": {"value": "gated"}}
            rid = waiting(gate)
            self.assertEqual(env.req("POST", f"/runs/{rid}/approve", {"step": "nope"}).status, 404)
            self.assertEqual(env.req("POST", f"/runs/r-000000000000/approve", {"step": "g"}).status, 404)
            for bad in ({}, {"step": 5}, {"step": None}, [], "g", {"step": ["g"]}):
                self.assertEqual(env.req("POST", f"/runs/{rid}/approve", bad).status, 400, bad)
            self.assertEqual(CALLS, [])
            # cancel while waiting closes it at once; approving afterwards is a conflict
            self.assertEqual(env.req("POST", f"/runs/{rid}/cancel").json()["status"], "cancelled")
            self.assertEqual(env.req("POST", f"/runs/{rid}/approve", {"step": "g"}).status, 409)
            self.assertEqual(env.req("POST", f"/runs/{rid}/cancel").status, 409)
            # approve, then double approve, then it is done
            rid = waiting(gate)
            self.assertEqual(env.req("POST", f"/runs/{rid}/approve", {"step": "g"}).status, 200)
            self.assertEqual(env.wait(rid, ("succeeded",))["status"], "succeeded")
            self.assertEqual(env.req("POST", f"/runs/{rid}/approve", {"step": "g"}).status, 409)
            self.assertEqual(CALLS.count("echo:gated"), 1)
            # approve then cancel straight away: whichever wins, the run ends terminal and never runs twice
            CALLS.clear()
            rid = waiting(gate)
            env.req("POST", f"/runs/{rid}/approve", {"step": "g"})
            env.req("POST", f"/runs/{rid}/cancel")
            state = env.wait(rid, ("succeeded", "cancelled"))
            self.assertIn(state["status"], ("succeeded", "cancelled"))
            self.assertLessEqual(CALLS.count("echo:gated"), 1)
            # approving a later step ahead of time while an earlier one runs is not lost
            CALLS.clear()
            rid = env.submit(spec(sleeper("s", seconds=0.8), {"id": "g", "tool": "t.approve", "needs": ["s"], "args": {"value": "pre"}})).json()["id"]
            env.wait(rid, ("running",))
            self.assertEqual(env.req("POST", f"/runs/{rid}/approve", {"step": "g"}).status, 200)
            self.assertEqual(env.wait(rid, ("succeeded", "waiting_approval", "failed"), timeout=10)["status"], "succeeded")
            self.assertIn("echo:pre", CALLS)
            # approving a step that is waiting while another step is the one waiting does not release the run
            rid = waiting(gate, {"id": "h", "tool": "t.approve", "needs": ["g"], "args": {"value": "second"}})
            self.assertEqual(env.req("POST", f"/runs/{rid}/approve", {"step": "h"}).status, 200)
            self.assertEqual(env.req("GET", f"/runs/{rid}").json()["status"], "waiting_approval")
            self.assertEqual(env.req("POST", f"/runs/{rid}/approve", {"step": "g"}).status, 200)
            self.assertEqual(env.wait(rid, ("succeeded",))["status"], "succeeded")
        finally:
            env.close()


# ------------------------------------------------------------------ restart recovery


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        CALLS.clear()

    def test_corrupt_and_half_written_state_never_poisons_the_server(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            wide = dataclasses.replace(LIM, max_open_runs_per_token=100)
            store = RunStore(tmp.name, fake_catalog(), 5.0, wide)
            good, _ = store.create(spec(echo("a", "fine")), {}, submitted_by="alice")
            victims = {}
            for i, content in enumerate(("", "{", '{"id": "x"', "[]", "null", '"s"', "{}", '{"id": "WRONG", "status": "queued", "steps": {}}', '{"steps": 1, "status": "queued"}', "\x00\x01garbage", "{\"a\":" + "[" * 5000)):
                rid, _ = store.create(spec(echo("a", f"v{i}")), {}, submitted_by="alice")
                (store.path(rid) / "state.json").write_text(content)
                victims[rid] = content
            (Path(tmp.name) / "r-aaaaaaaaaaaa").mkdir()  # directory without a state file
            (Path(tmp.name) / "r-bbbbbbbbbbbb").write_text("a file, not a directory")
            (Path(tmp.name) / "not-a-run").mkdir()
            env = Env.__new__(Env)
            env.tmp = tmp
            env.limits = LIM
            env.store = RunStore(tmp.name, fake_catalog(), 5.0, LIM)
            env.service = FlowService(env.store, workers=2)
            env.service.start()
            env.httpd = make_server(env.service, TOKENS, "https://example.test", "127.0.0.1", 0, LIM)
            threading.Thread(target=env.httpd.serve_forever, daemon=True).start()
            env.port = env.httpd.server_address[1]
            try:
                self.assertEqual(env.wait(good)["status"], "succeeded")  # the one good run was resumed
                listed = env.req("GET", "/runs")
                self.assertEqual(listed.status, 200)
                ids = [r["id"] for r in listed.json()["runs"]]
                self.assertIn(good, ids)
                self.assertFalse(set(ids) & set(victims))  # unreadable runs are left out of the list, not fatal to it
                for rid in victims:
                    r = env.req("GET", f"/runs/{rid}")
                    self.assertIn(r.status, (500, 404), rid)
                    self.assertIn("error", r.json())
                    self.assertEqual(env.req("POST", f"/runs/{rid}/cancel").status in (404, 409, 500, 202), True)
                    self.assertIn(env.req("GET", f"/runs/{rid}/steps/a").status, (404, 500))
                self.assertEqual(env.req("GET", "/runs/r-aaaaaaaaaaaa").status in (404, 500), True)
                self.assertEqual(env.wait(env.submit(spec(echo("a", "new"))).json()["id"])["status"], "succeeded")
                self.assertEqual(env.req("GET", "/healthz", token=None).status, 200)
            finally:
                env.httpd.shutdown()
                env.httpd.server_close()
        finally:
            tmp.cleanup()

    def test_restart_resumes_queued_and_running_but_not_waiting_approval(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            store = RunStore(tmp.name, fake_catalog(), 5.0, LIM)
            queued, _ = store.create(spec(echo("a", "queued-run")), {}, submitted_by="alice")
            running, _ = store.create(spec(echo("a", "A"), {"id": "m", "tool": "t.echo", "needs": ["a"], "map_over": ["1", "2"], "args": {"value": "${item}"}}), {}, submitted_by="alice")
            waiting, _ = store.create(spec({"id": "g", "tool": "t.approve", "args": {"value": "gated"}}), {}, submitted_by="alice")
            d = store.path(running)
            st = json.loads((d / "state.json").read_text())
            st.update(status="running")
            st["steps"]["a"]["status"] = "done"
            (d / "steps" / "a").mkdir(parents=True)
            (d / "steps" / "a" / "output.json").write_text(json.dumps({"value": "A", "double": "AA"}))
            (d / "steps" / "m" / "items").mkdir(parents=True)
            (d / "steps" / "m" / "items" / "0.json").write_text(json.dumps({"value": "1"}))
            (d / "state.json").write_text(json.dumps(st))
            # first "process": runs the waiting run up to its approval pause
            ex = Executor(store)
            self.assertEqual(ex.execute(waiting)["status"], "waiting_approval")
            # second "process" starts on the same directory
            env = Env.__new__(Env)
            env.tmp, env.limits = tmp, LIM
            env.store = RunStore(tmp.name, fake_catalog(), 5.0, LIM)
            self.assertEqual(sorted(env.store.unfinished()), sorted([queued, running]))
            env.service = FlowService(env.store, workers=2)
            env.service.start()
            env.httpd = make_server(env.service, TOKENS, "https://x", "127.0.0.1", 0, LIM)
            threading.Thread(target=env.httpd.serve_forever, daemon=True).start()
            env.port = env.httpd.server_address[1]
            try:
                self.assertEqual(env.wait(queued)["status"], "succeeded")
                self.assertEqual(env.wait(running)["status"], "succeeded")
                time.sleep(0.3)
                self.assertEqual(env.req("GET", f"/runs/{waiting}").json()["status"], "waiting_approval")
                self.assertEqual(sorted(c for c in CALLS if c != "echo:queued-run"), ["echo:2"])
                self.assertEqual(env.req("POST", f"/runs/{waiting}/approve", {"step": "g"}).status, 200)
                self.assertEqual(env.wait(waiting, ("succeeded",))["status"], "succeeded")
            finally:
                env.httpd.shutdown()
                env.httpd.server_close()
        finally:
            tmp.cleanup()

    def test_kill_9_mid_run_then_restart_does_not_repeat_finished_work(self):
        tmp = tempfile.TemporaryDirectory()
        marks = Path(tmp.name) / "marks.txt"
        runs = Path(tmp.name) / "runs"
        child_code = (
            "import sys; sys.path.insert(0, %r); import test_flow_api_edge as t; t.child_main(sys.argv[1], sys.argv[2], sys.argv[3])" % str(HERE)
        )
        portfile = Path(tmp.name) / "port"

        def start():
            portfile.unlink(missing_ok=True)
            p = subprocess.Popen([sys.executable, "-c", child_code, str(runs), str(marks), str(portfile)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(100):
                if portfile.exists() and portfile.read_text():
                    return p, int(portfile.read_text())
                time.sleep(0.05)
            p.kill()
            raise AssertionError("child server did not start")

        def call(port, method, path, body=None):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request(method, path, body=None if body is None else json.dumps(body), headers={"Authorization": f"Bearer {ALICE}"})
            r = c.getresponse()
            data = r.read()
            c.close()
            return r.status, json.loads(data)

        p, port = start()
        try:
            s = spec(
                {"id": "a", "tool": "t.mark", "args": {"value": "first"}},
                {"id": "m", "tool": "t.mark", "needs": ["a"], "map_over": ["i0", "i1", "i2", "i3"], "args": {"value": "${item}"}},
            )
            code, made = call(port, "POST", "/runs", {"spec": s})
            self.assertEqual(code, 202)
            for _ in range(200):  # wait until step a and at least item 0 are finished
                if marks.exists() and "i0" in marks.read_text().split():
                    break
                time.sleep(0.02)
            p.kill()
            p.wait()
            done_before = marks.read_text().split()
            self.assertIn("first", done_before)
            state = json.loads((runs / made["id"] / "state.json").read_text())
            self.assertIn(state["status"], ("running", "queued"))
        finally:
            p.kill()
        p2, port2 = start()
        try:
            for _ in range(300):
                code, state = call(port2, "GET", f"/runs/{made['id']}")
                if state["status"] in ("succeeded", "failed"):
                    break
                time.sleep(0.05)
            self.assertEqual(state["status"], "succeeded", state)
            marked = marks.read_text().split()
            self.assertEqual(marked.count("first"), 1)
            for i in ("i0", "i1", "i2", "i3"):
                finished_items = [f.stem for f in (runs / made["id"] / "steps" / "m" / "items").glob("*.json")]
                self.assertEqual(len(finished_items), 4)
            # an item that was complete on disk before the kill is never run again (at most the one in flight repeats)
            self.assertLessEqual(len(marked), 1 + 4 + 1, marked)
        finally:
            p2.kill()
            p2.wait()
            tmp.cleanup()


def child_main(runs_dir, marks_file, port_file):
    """Server process for the kill -9 test: a tool that records each call in a file, slowly."""

    def mark(args, ctx):
        time.sleep(0.4)
        with open(marks_file, "a") as fh:
            fh.write(args["value"] + "\n")
        return Result({"value": args["value"]})

    catalog = Catalog([Tool("t.mark", "mark", "ok", (S("value", required=True),), {"value": "v"}, handler=mark)])
    store = RunStore(runs_dir, catalog, 5.0, LIM)
    service = FlowService(store, workers=1)
    service.start()
    httpd = make_server(service, TOKENS, "http://x", "127.0.0.1", 0, LIM)
    Path(port_file).write_text(str(httpd.server_address[1]))
    httpd.serve_forever()




if __name__ == "__main__":
    unittest.main()


class SkillViewRouteTest(unittest.TestCase):
    """/skill shows the skill in a browser (text/plain); /skill.md stays markdown. Both public."""

    def test_skill_routes(self):
        from proteinrouter.flow import server as srv

        self.assertEqual(srv._TOP["skill"], "skill_view")
        self.assertEqual(srv._TOP["skill.md"], "skill")
        self.assertEqual(srv.ROUTES["skill_view"], (True, ("GET",)))
