"""Pipe complete binary conversations to the isolated CLI."""
import io
import json
import subprocess
from unittest import mock

from test_core_and_registry import Sandbox, core
from test_portability_and_privacy import COMMAND
from shared_brain import adapters, mcp_server as mcp


def request(method, params=None, ident=0, version=mcp.VERSIONS[0]):
    params = dict(params or {})
    if version:
        params["_meta"] = {mcp.VERSION: version, mcp.CAPS: {}}
    obj = dict(jsonrpc="2.0", method=method, params=params)
    if ident is not None:
        obj["id"] = ident
    return obj


def call(name, **args):
    return request("tools/call", dict(name="brain_" + name, arguments=args))


class Conversations(Sandbox):
    def exchange(self, *frames, flags=()):
        data = b"".join((msg if isinstance(msg, bytes) else json.dumps(msg).encode()) + b"\r\n"
                        for msg in frames)
        proc = subprocess.run([*COMMAND, "mcp", "--root", self.root, *flags], input=data,
                              capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(proc.stderr)
        return [json.loads(line) for line in proc.stdout.splitlines()]

    def test_modern(self):
        discover, tools, context, report, bad, ping = self.exchange(
            request("server/discover"), request("tools/list"), call("context", project="Example"),
            call("check", text="x" * 4100, kind="handoff"), call("checkpoint"), request("ping"))
        self.assertEqual(discover["id"], 0)
        self.assertEqual(discover["result"]["supportedVersions"], mcp.VERSIONS)
        self.assertEqual(discover["result"]["cacheScope"], "public")
        self.assertEqual(tools["result"]["resultType"], "complete")
        self.assertIn(mcp.PREFIX + "serverInfo", tools["result"]["_meta"])
        self.assertEqual([t["name"] for t in tools["result"]["tools"]],
                         ["brain_context", "brain_resume", "brain_status", "brain_check"])
        self.assertTrue(context["result"]["content"][0]["text"].startswith(adapters.WARNING))
        self.assertFalse(report["result"]["isError"])
        self.assertFalse(report["result"]["structuredContent"]["ok"])
        self.assertEqual(bad["error"]["code"], -32602)
        self.assertEqual(ping["error"]["code"], -32601)

    def test_legacy(self):
        for version in mcp.VERSIONS[1:] + ["future"]:
            init, ping, status, missing = self.exchange(
                request("initialize", dict(protocolVersion=version, capabilities={},
                                           clientInfo={"name": "test", "version": "1"}), version=None),
                request("notifications/initialized", ident=None, version=None),
                request("ping", ident="ping", version=None),
                request("tools/call", dict(name="brain_status"), version=None),
                request("resources/read", dict(uri="brain://unknown"), version=None))
            expected = mcp.VERSIONS[1] if version == "future" else version
            self.assertEqual(init["result"]["protocolVersion"], expected)
            self.assertEqual(ping, {"id": "ping", "jsonrpc": "2.0", "result": {}})
            self.assertEqual(status["result"]["structuredContent"],
                             json.loads(status["result"]["content"][0]["text"]))
            self.assertEqual(missing["error"]["code"], -32002)

    def test_errors_and_recovery(self):
        missing = request("tools/list")
        del missing["params"]["_meta"][mcp.CAPS]
        replies = self.exchange(b"{", b"[]", b"null", b"NaN", b"1e999", b"\xff",
                                b"x" * (mcp.LIMIT * 2 + 1), request("ping", ident=True),
                                request("ping", ident=None), request("tools/list", version="future"),
                                missing, request("tools/list", version=None), call("check", path="a"),
                                call("check", text="hello"), call("check"))
        self.assertEqual([r["error"]["code"] for r in replies[:-1]],
                         [-32700, -32600, -32600, -32700, -32700, -32700, -32700, -32600,
                          -32022, -32602, -32602, -32602, -32602])
        self.assertTrue(replies[-1]["result"]["structuredContent"]["ok"])

    def test_scope_and_resources(self):
        core.add(self.root, "Other", None, "write", "head")
        secret = "sk-" + "x" * 24
        self.file.write_bytes(secret.encode())
        listing, read, bad, other, index, templates = self.exchange(
            request("resources/list"), request("resources/read", dict(uri="brain://project/Example/handoff")),
            request("resources/read", dict(uri="brain://project/../handoff")),
            call("context", project="Other"), request("resources/read", dict(uri="brain://index")),
            request("resources/templates/list"), flags=("--project", "Example"))
        self.assertEqual(len(listing["result"]["resources"]), 3)
        self.assertNotIn("Other", str(index))
        self.assertEqual(read["result"]["contents"][0]["text"], adapters.WARNING + "[REDACTED]")
        self.assertEqual(bad["error"]["code"], -32602)
        self.assertEqual(other["result"]["structuredContent"]["code"], "ACCESS")
        self.assertEqual(templates["result"]["resourceTemplates"], [])

    def test_guarded_checkpoint(self):
        before = b"## Gates\n- Hold\n"
        self.file.write_bytes(before)
        args = dict(project="Example", status="ok", gates=[], if_match=core.digest(before))
        flags = ("--allow-write",)
        tools, resume, drop, override = self.exchange(
            request("tools/list"), call("resume", project="Example"), call("checkpoint", **args),
            call("checkpoint", **args, replace_gates=True), flags=flags)
        self.assertTrue(tools["result"]["tools"][-1]["annotations"]["destructiveHint"])
        self.assertIn(core.digest(before), str(resume))
        self.assertTrue(drop["result"]["isError"])
        self.assertEqual(drop["result"]["structuredContent"]["code"], "GATE_LOSS")
        self.assertEqual(override["error"]["code"], -32602)
        self.assertEqual(self.file.read_bytes(), before)
        args["gates"] = ["Hold"]
        success, conflict = self.exchange(call("checkpoint", **args), call("checkpoint", **args), flags=flags)
        self.assertEqual(success["result"]["structuredContent"]["sha256"], core.digest(self.file.read_bytes()))
        self.assertEqual(conflict["result"]["structuredContent"]["code"], "CONFLICT")

    def test_registry_reloaded(self):
        server = mcp.Server(self.root)
        frame = json.dumps(request("resources/list")).encode()
        self.assertEqual(len(server.respond(frame)["result"]["resources"]), 3)
        core.add(self.root, "New", None, "write", "head")
        self.assertEqual(len(server.respond(frame)["result"]["resources"]), 5)

    def test_stdout_guard(self):
        source = io.BytesIO(json.dumps(request("tools/list")).encode() + b"\n")
        sink = io.BytesIO()

        def noisy(*args):
            print("stray")
            raise RuntimeError("private")

        with mock.patch.object(mcp.Server, "handle", noisy), mock.patch("sys.stderr", io.StringIO()) as log:
            mcp.serve(self.root, source, sink)
        self.assertNotIn("private", log.getvalue())
        self.assertEqual(json.loads(sink.getvalue())["error"]["code"], -32603)

    def test_full_resume_dry_run_and_brain_check(self):
        before = b"## Status\n- " + b"x" * 2000 + b" end-of-detail\n"
        self.file.write_bytes(before)
        short, full, preview, valid, invalid = self.exchange(
            call("resume", project="Example"), call("resume", project="Example", full=True),
            call("checkpoint", project="Example", status="Preview", gates=[], dry_run=True,
                 if_match=core.digest(before)),
            call("check", text=self.reg.raw, kind="brain"),
            call("check", text="[", kind="brain"), flags=("--allow-write",))
        self.assertIn("TRUNCATED", short["result"]["content"][0]["text"])
        self.assertIn("end-of-detail", full["result"]["content"][0]["text"])
        self.assertTrue(preview["result"]["structuredContent"]["dry_run"])
        self.assertEqual(self.file.read_bytes(), before)
        self.assertTrue(valid["result"]["structuredContent"]["ok"])
        self.assertEqual(invalid["result"]["structuredContent"]["diagnostics"][0]["code"], "PARSE")

    def test_deleted_resource(self):
        self.file.unlink()
        params = dict(uri="brain://project/Example/handoff")
        modern, = self.exchange(request("resources/read", params))
        self.assertEqual(modern["error"]["code"], -32602)
        for version in mcp.VERSIONS[1:]:
            _, legacy = self.exchange(
                request("initialize", dict(protocolVersion=version, capabilities={},
                                           clientInfo={"name": "test", "version": "1"}), version=None),
                request("notifications/initialized", ident=None, version=None),
                request("resources/read", params, version=None))
            self.assertEqual(legacy["error"]["code"], -32002)
