"""Tests for the plugin list checker. They use no network beyond this computer."""

import contextlib
import copy
import http.client
import http.server
import io
import itertools
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

import check_plugins
from check_plugins import CHANGED, OK, UNCHECKED, Reply

REMOVED = object()


def changed(entry, **fields):
    merged = {**entry, **fields}
    return {key: value for key, value in merged.items() if value is not REMOVED}


HOSTED = {
    "slug": "example",
    "name": "Example",
    "publisher": "Example Inc",
    "description": "Does example things.",
    "docs_url": "https://docs.example.com/mcp",
    "url": "https://mcp.example.com/mcp",
    "auth_type": "none",
}
SIGN_IN = changed(HOSTED, slug="sign-in", auth_type="oauth", scopes=["read"])
LOCAL_NPX = changed(
    HOSTED, url=REMOVED, slug="local-npx", command="npx", args=["-y", "@example/mcp@1.2.3"]
)
LOCAL_UVX = changed(LOCAL_NPX, slug="local-uvx", command="uvx", args=["example-mcp@1.2.3"])


def listing(*entries, **top):
    return {"version": 1, "plugins": [copy.deepcopy(entry) for entry in entries], **top}


class OfflineRules(unittest.TestCase):
    def test_a_correct_list_has_no_problems(self):
        allowed = [
            HOSTED,
            SIGN_IN,
            LOCAL_NPX,
            LOCAL_UVX,
            changed(HOSTED, slug="with_note-2", note="Good to know."),
            changed(
                HOSTED, slug="with-options", url="https://mcp.example.com/mcp?tools=read,write"
            ),
            changed(LOCAL_NPX, slug="npx-more", args=["-y", "example@1.2.3-beta.1", "--headless"]),
            changed(LOCAL_UVX, slug="uvx-rc", args=["example@1.2.3rc1"]),
            changed(HOSTED, slug="a" * 32),
        ]
        self.assertEqual(check_plugins.list_problems(listing(*allowed)), [])

    def test_each_broken_rule_is_reported_for_its_entry(self):
        rows = [
            (HOSTED, {"docs_url": REMOVED}, "is missing docs_url"),
            (HOSTED, {"name": REMOVED}, "is missing name"),
            (HOSTED, {"logo": "x"}, "unknown field"),
            (HOSTED, {"name": ""}, "name must be"),
            (HOSTED, {"name": 7}, "name must be"),
            (HOSTED, {"name": "n" * 61}, "name must be"),
            (HOSTED, {"description": "two\nlines"}, "description must be"),
            (HOSTED, {"note": " padded"}, "note must be"),
            (HOSTED, {"note": "n" * 201}, "note must be"),
            (HOSTED, {"slug": "github"}, "slug is reserved"),
            (HOSTED, {"slug": "deepwiki"}, "slug is reserved"),
            (HOSTED, {"url": "http://mcp.example.com/mcp"}, "url must be a plain https address"),
            (
                HOSTED,
                {"url": "https://me:pw@mcp.example.com/mcp"},
                "url must be a plain https address",
            ),
            (HOSTED, {"url": "https://mcp.example.com/mcp#x"}, "url must be a plain https address"),
            (
                HOSTED,
                {"url": "https://mcp.example.com:8443/mcp"},
                "url must be a plain https address",
            ),
            (HOSTED, {"url": "https://127.0.0.1/mcp"}, "url must be a plain https address"),
            (
                HOSTED,
                {"docs_url": "http://docs.example.com"},
                "docs_url must be a plain https address",
            ),
            (HOSTED, {"url": "https://mcp.example.com/mcp?api_key=abc"}, "looks like a secret"),
            (HOSTED, {"url": "https://localhost/mcp"}, "url must be a plain https address"),
            (HOSTED, {"url": "https://mcp.example.com/s/sk-abc/mcp"}, "looks like a secret"),
            (HOSTED, {"url": f"https://mcp.example.com/{'a1' * 16}/mcp"}, "looks like a secret"),
            (HOSTED, {"url": REMOVED}, "exactly one of url or command"),
            (
                HOSTED,
                {"command": "npx", "args": ["-y", "a@1.2.3"]},
                "exactly one of url or command",
            ),
            (HOSTED, {"args": ["-y"]}, "args needs a command"),
            (HOSTED, {"auth_type": "token"}, "auth_type must be"),
            (HOSTED, {"scopes": ["read"]}, "scopes is only for"),
            (SIGN_IN, {"scopes": REMOVED}, "needs scopes"),
            (SIGN_IN, {"scopes": []}, "needs scopes"),
            (SIGN_IN, {"scopes": "read"}, "scopes must be"),
            (SIGN_IN, {"scopes": ["read write"]}, "scopes must be"),
            (LOCAL_NPX, {"auth_type": "oauth", "scopes": ["read"]}, "a command cannot use oauth"),
            (LOCAL_NPX, {"command": "node"}, "command must be npx or uvx"),
            (LOCAL_NPX, {"command": ["npx"]}, "command must be npx or uvx"),
            (LOCAL_NPX, {"args": REMOVED}, "exact version"),
            (LOCAL_NPX, {"args": "-y"}, "args must be"),
            (LOCAL_NPX, {"args": ["-y", 5]}, "args must be"),
            (LOCAL_NPX, {"args": ["-y"]}, "exact version"),
            (LOCAL_NPX, {"args": ["@example/mcp@1.2.3"]}, "exact version"),
            (LOCAL_NPX, {"args": ["--yes", "@example/mcp@1.2.3"]}, "exact version"),
            (LOCAL_NPX, {"args": ["-y", "a@1.2.3", *["x"] * 29]}, "args must be"),
            (LOCAL_NPX, {"args": ["-y", "a@1.2.3", "x " * 100 + "x"]}, "args must be"),
            (LOCAL_NPX, {"args": ["-y", "@example/mcp"]}, "exact version"),
            (LOCAL_NPX, {"args": ["-y", "@example/mcp@latest"]}, "exact version"),
            (LOCAL_NPX, {"args": ["-y", "@example/mcp@^1.2.3"]}, "exact version"),
            (LOCAL_NPX, {"args": ["-y", "@example/mcp@1.2"]}, "exact version"),
            (
                LOCAL_NPX,
                {"args": ["-y", "--registry=https://x.example", "a@1.2.3"]},
                "exact version",
            ),
            (LOCAL_UVX, {"args": ["example-mcp"]}, "exact version"),
            (LOCAL_UVX, {"args": ["--from", "other", "example-mcp@1.2.3"]}, "exact version"),
            (LOCAL_UVX, {"args": ["example-mcp@1.2.3.x"]}, "exact version"),
            (LOCAL_NPX, {"args": ["-y", "a@1.2.3", "--token=abc"]}, "looks like a secret"),
            *(
                (LOCAL_NPX, {"args": ["-y", "a@1.2.3", text]}, "looks like a secret")
                for text in (
                    "--client-secret=x",
                    "--PASSWORD=x",
                    "Bearer x",
                    "--credentials=x",
                    "ghp_abc",
                    "gho_abc",
                    "github_pat_abc",
                    "hf_abc",
                    "xoxb-abc",
                )
            ),
            (LOCAL_NPX, {"args": ["-y", "a@1.2.3", "a1" * 16]}, "looks like a secret"),
        ]
        for base, change, expected in rows:
            entry = changed(base, **change)
            with self.subTest(change=change):
                problems = check_plugins.list_problems(listing(LOCAL_UVX | {"slug": "fine"}, entry))
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith(f"{entry['slug']}: "), problems)
                self.assertIn(expected, problems[0])

    def test_every_text_field_is_required_and_has_a_limit(self):
        required = ("name", "publisher", "description", "docs_url")
        for field in required:
            with self.subTest(missing=field):
                problems = check_plugins.list_problems(listing(changed(HOSTED, **{field: REMOVED})))
                self.assertEqual(problems, [f"example: is missing {field}"])
        limits = {"name": 60, "publisher": 60, "description": 200, "note": 200}
        limits |= {"docs_url": 300, "url": 300}
        for field, limit in limits.items():
            start = "https://docs.example.com/" if field.endswith("url") else ""
            # Dots, because a long run of letters would look like a key.
            longest = start + "a." * limit
            for length, expected in [(limit, 0), (limit + 1, 1)]:
                with self.subTest(field=field, length=length):
                    entry = changed(HOSTED, **{field: longest[:length]})
                    self.assertEqual(len(check_plugins.list_problems(listing(entry))), expected)

    def test_an_unusable_slug_is_named_by_position(self):
        for slug in ["", "Upper", "-a", "a-", "a--b", "a_-b", "a b", "a" * 33, "a\n", None, 4]:
            with self.subTest(slug=slug):
                problems = check_plugins.list_problems(listing(HOSTED, changed(HOSTED, slug=slug)))
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith("entry 2: slug must be"), problems)

    def test_an_entry_that_is_not_an_object_is_named_by_position(self):
        self.assertEqual(
            check_plugins.list_problems(listing(HOSTED) | {"plugins": [HOSTED, "x"]}),
            ["entry 2: is not an object"],
        )

    def test_a_repeated_slug_is_reported(self):
        problems = check_plugins.list_problems(listing(HOSTED, SIGN_IN, HOSTED))
        self.assertEqual(problems, ["example: slug is used more than once"])

    def test_the_file_itself_must_have_the_known_shape(self):
        rows = [
            (listing(HOSTED, version=2), "version must be 1"),
            (listing(HOSTED, version=True), "version must be 1"),
            (listing(HOSTED, version="1"), "version must be 1"),
            ({"plugins": [HOSTED]}, "version must be 1"),
            ({"version": 1}, "plugins must be a list"),
            ({"version": 1, "plugins": []}, "plugins must be a list"),
            (listing(HOSTED, updated="today"), "unknown field"),
            ([HOSTED], "must be an object"),
        ]
        for document, expected in rows:
            with self.subTest(expected=expected, document=document):
                problems = check_plugins.list_problems(document)
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith("file: "), problems)
                self.assertIn(expected, problems[0])

    def test_a_docs_address_may_have_long_or_secret_sounding_words(self):
        page = "https://docs.example.com/api-keys/how-to-connect-your-own-mcp-client-here"
        self.assertEqual(check_plugins.list_problems(listing(changed(HOSTED, docs_url=page))), [])


class ShippedList(unittest.TestCase):
    def test_the_published_list_is_valid_and_keeps_the_first_plugins(self):
        document = json.loads(Path(__file__).with_name("plugins.json").read_text("utf-8"))
        self.assertEqual(check_plugins.list_problems(document), [])
        self.assertGreaterEqual(
            {entry["slug"] for entry in document["plugins"]},
            {"hugging-face", "context7", "cloudflare-docs", "microsoft-learn", "playwright"},
        )


NO_ANSWER = Reply(None)
#: Statuses that say nothing about the entry, whatever was asked.
UNCLEAR = [400, 403, 407, 408, 429, 500, 502, 503, 504]


def as_json(value, status=200):
    return Reply(status, json.dumps(value).encode())


class FakeNetwork:
    """Answers from a table of addresses, and refuses any address not in it."""

    def __init__(self, replies):
        self.replies = replies
        self.calls = []

    def __call__(self, url, *, payload=None, until=None, follow_redirects=False):
        self.calls.append((url, payload, follow_redirects))
        if url not in self.replies:
            raise AssertionError(f"unexpected request to {url}")
        return self.replies[url]

    def installed(self):
        return mock.patch.object(check_plugins, "fetch", self)


class McpReplies(unittest.TestCase):
    URL = "https://mcp.example.com/mcp"
    RESULT = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}

    def state(self, reply):
        network = FakeNetwork({self.URL: reply})
        with network.installed():
            finding = check_plugins.check_server(self.URL)
        self.assertEqual(
            network.calls, [(self.URL, check_plugins.INITIALIZE, False)], "redirects stay off"
        )
        return finding.state

    def stream(self, *messages, complete=True):
        body = "".join(f"event: message\r\ndata: {json.dumps(m)}\r\n\r\n" for m in messages)
        return Reply(200, body.encode(), is_stream=True, complete=complete)

    def test_it_asks_to_initialize_and_reads_until_the_answer(self):
        self.assertEqual(
            check_plugins.INITIALIZE,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "plugin-list-check", "version": "1"},
                },
            },
        )
        with mock.patch.object(check_plugins, "fetch", return_value=NO_ANSWER) as fetch:
            check_plugins.check_server(self.URL)
        answered = fetch.call_args.kwargs["until"]
        body = self.stream(self.RESULT).body
        self.assertFalse(answered(body[:-10]))
        self.assertTrue(answered(body))

    def test_an_initialize_result_is_ok(self):
        notice = {"jsonrpc": "2.0", "method": "notifications/message"}
        for reply in [
            as_json(self.RESULT),
            self.stream(self.RESULT),
            self.stream(notice, self.RESULT),
            Reply(200, b"data:" + json.dumps(self.RESULT).encode() + b"\n\n", is_stream=True),
            self.stream({"jsonrpc": "2.0", "id": 1, "method": "ping"}, self.RESULT),
        ]:
            with self.subTest(reply=reply):
                self.assertEqual(self.state(reply), OK)

    def test_replies_that_mean_the_entry_is_wrong(self):
        wrong = [Reply(status) for status in (301, 302, 307, 308, 401, 404, 405, 410)]
        wrong += [
            Reply(200, b"<html>Welcome</html>"),
            Reply(200, b"[1]"),
            Reply(200, b"[" * 100_000),
            as_json({"result": {"protocolVersion": "2025-06-18"}}),
            as_json({**self.RESULT, "id": 2}),
            as_json({**self.RESULT, "result": {}}),
        ]
        for reply in wrong:
            with self.subTest(reply=reply):
                self.assertEqual(self.state(reply), CHANGED)

    def test_replies_that_say_nothing_about_the_entry(self):
        unclear = [NO_ANSWER, *(Reply(status) for status in [*UNCLEAR, 406])]
        unclear += [
            as_json({"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "no"}}),
            as_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": "busy"}}),
            self.stream(),
            self.stream({**self.RESULT, "id": 2}, complete=False),
            Reply(200, b'{"jsonrpc"', complete=False),
        ]
        for reply in unclear:
            with self.subTest(reply=reply):
                self.assertEqual(self.state(reply), UNCHECKED)


class SignInAddressReplies(unittest.TestCase):
    """The server's own address, for an entry that needs a sign-in."""

    def test_each_reply(self):
        url = "https://mcp.example.com/mcp?read_only=true"
        rows = [
            (Reply(401), OK),
            (Reply(200), OK),
            *((Reply(status), CHANGED) for status in (301, 302, 307, 308, 404, 405, 410)),
            *((Reply(status), UNCHECKED) for status in [*UNCLEAR, 406]),
            (NO_ANSWER, UNCHECKED),
        ]
        for reply, expected in rows:
            network = FakeNetwork({url: reply})
            with self.subTest(reply=reply), network.installed():
                self.assertEqual(check_plugins.check_sign_in_address(url).state, expected)
                self.assertEqual(network.calls, [(url, check_plugins.INITIALIZE, False)])


class DocsReplies(unittest.TestCase):
    PAGE = "https://docs.example.com/mcp"

    def state(self, reply, entry=HOSTED):
        network = FakeNetwork({self.PAGE: reply})
        with network.installed():
            finding = check_plugins.check_docs(entry)
        self.assertEqual([call[2] for call in network.calls], [True], "docs pages may move")
        return finding.state

    def test_each_reply(self):
        rows = [
            (Reply(200, b"Use https://mcp.example.com/mcp today"), OK),
            (Reply(200, b"Nothing here"), CHANGED),
            (Reply(404), CHANGED),
            (Reply(410), CHANGED),
            (Reply(200, b"Nothing so far", complete=False), UNCHECKED),
            (Reply(302), UNCHECKED),
            (Reply(401), UNCHECKED),
            (NO_ANSWER, UNCHECKED),
            *((Reply(status), UNCHECKED) for status in UNCLEAR),
        ]
        for reply, expected in rows:
            with self.subTest(reply=reply):
                self.assertEqual(self.state(reply), expected)

    def test_options_in_the_entry_are_not_looked_for(self):
        entry = changed(HOSTED, url="https://mcp.example.com/mcp?tools=read")
        self.assertEqual(self.state(Reply(200, b'"https://mcp.example.com/mcp"'), entry), OK)

    def test_a_local_entry_is_looked_up_by_package_name_without_its_version(self):
        for page, expected in [
            (b'"args": ["@example/mcp@latest"]', OK),
            (b"npm i @example/mcp-extra", CHANGED),
            (b"npm i other@example/mcp", CHANGED),
        ]:
            with self.subTest(page=page):
                self.assertEqual(self.state(Reply(200, page), LOCAL_NPX), expected)


class DocsMatch(unittest.TestCase):
    def test_only_the_whole_address_counts(self):
        address = "https://mcp.example.com/mcp"
        rows = [
            (f"{address}", True),
            (f"{address}?x=1", True),
            (f"Open {address}.", True),
            (f"<code>{address}</code>", True),
            (f"{address}-old then {address}", True),
            ("https:&#x2F;&#x2F;mcp.example.com&#47;mcp", True),
            (f"{address}-old", False),
            (f"{address}/v2", False),
            (f"{address}2", False),
            (f"{address}.json", False),
            (f"{address}_old", False),
            (f"{address}~old", False),
            (f"{address}%20old", False),
            ("https://mcpXexample.com/mcp", False),
        ]
        for page, expected in rows:
            with self.subTest(page=page):
                self.assertIs(check_plugins.page_shows(page, address), expected)

    def test_a_longer_name_that_ends_with_the_package_does_not_count(self):
        for before in ("my-", "my_", "my."):
            with self.subTest(before=before):
                self.assertFalse(
                    check_plugins.page_shows(f"npx {before}example-mcp", "example-mcp")
                )

    def test_a_package_of_the_same_name_under_another_owner_does_not_count(self):
        rows = [
            ("npx -y @other/example-mcp", False),
            ("npx -y example-mcp", True),
            ("https://www.npmjs.com/package/example-mcp", True),
            ("@other/example-mcp, once called example-mcp", True),
        ]
        for page, expected in rows:
            with self.subTest(page=page):
                self.assertIs(check_plugins.page_shows(page, "example-mcp"), expected)

    def test_a_page_python_cannot_unescape_is_still_searched(self):
        page = f"&#{'9' * 5000}; https://mcp.example.com/mcp"
        self.assertTrue(check_plugins.page_shows(page, "https://mcp.example.com/mcp"))


class PackageReplies(unittest.TestCase):
    NPM = "https://registry.npmjs.org/@example%2Fmcp/1.2.3"
    PYPI = "https://pypi.org/pypi/example-mcp/1.2.3/json"

    def test_each_reply(self):
        rows = [
            (Reply(200), OK),
            (Reply(200, complete=False), OK),
            (Reply(404), CHANGED),
            (Reply(302), UNCHECKED),
            (Reply(401), UNCHECKED),
            (NO_ANSWER, UNCHECKED),
            *((Reply(status), UNCHECKED) for status in UNCLEAR),
        ]
        for entry, address in [(LOCAL_NPX, self.NPM), (LOCAL_UVX, self.PYPI)]:
            for reply, expected in rows:
                with self.subTest(address=address, reply=reply):
                    with FakeNetwork({address: reply}).installed():
                        self.assertEqual(check_plugins.check_package(entry).state, expected)


class SignInReplies(unittest.TestCase):
    URL = "https://mcp.example.com/mcp"
    FOR_PATH = "https://mcp.example.com/.well-known/oauth-protected-resource/mcp"
    FOR_ROOT = "https://mcp.example.com/.well-known/oauth-protected-resource"
    OAUTH = "https://auth.example.com/.well-known/oauth-authorization-server"
    OPENID = "https://auth.example.com/.well-known/openid-configuration"
    RESOURCE = {
        "resource": URL,
        "authorization_servers": ["https://auth.example.com"],
        "scopes_supported": ["read", "write"],
    }
    SERVICE = {
        "issuer": "https://auth.example.com/",
        "authorization_endpoint": "https://auth.example.com/authorize",
        "token_endpoint": "https://auth.example.com/token",
        "registration_endpoint": "https://auth.example.com/register",
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["client_secret_post"],
    }

    def check(self, resource=None, service=None, url=URL, **replies):
        """Check with both documents in place, except where *replies* says otherwise."""
        table = {
            self.FOR_PATH: as_json(changed(self.RESOURCE, **(resource or {}))),
            self.FOR_ROOT: Reply(404),
            self.OAUTH: as_json(changed(self.SERVICE, **(service or {}))),
            self.OPENID: Reply(404),
        }
        table.update({getattr(self, name): reply for name, reply in replies.items()})
        network = FakeNetwork(table)
        with network.installed():
            finding = check_plugins.check_sign_in(url, ["read"])
        self.assertEqual({call[1:] for call in network.calls}, {(None, False)}, "only plain reads")
        return finding

    def test_matching_documents_are_ok(self):
        origin_named = as_json({**self.RESOURCE, "resource": "https://MCP.example.com:443/"})
        with_options = "https://auth.example.com?team=1"
        rows = {
            "as published": {},
            "options are dropped": {"url": self.URL + "?tools=read"},
            "options of the service are dropped": {
                "resource": {"authorization_servers": [with_options]},
                "service": {"issuer": with_options},
            },
            "unusable items are passed over": {
                "resource": {"authorization_servers": [None, "", "https://auth.example.com"]}
            },
            "document at the root": {"FOR_PATH": Reply(404), "FOR_ROOT": as_json(self.RESOURCE)},
            "root document for the origin": {"FOR_PATH": Reply(404), "FOR_ROOT": origin_named},
            "root answers the path": {"FOR_PATH": origin_named, "FOR_ROOT": origin_named},
            "first resource location fails": {
                "FOR_PATH": Reply(500),
                "FOR_ROOT": as_json(self.RESOURCE),
            },
            "first service location fails": {"OAUTH": NO_ANSWER, "OPENID": as_json(self.SERVICE)},
            "first service document is another's": {
                "OAUTH": as_json({**self.SERVICE, "issuer": "https://other.example.com"}),
                "OPENID": as_json(self.SERVICE),
            },
        }
        for name, replies in rows.items():
            with self.subTest(name):
                self.assertEqual(self.check(**replies), check_plugins.Finding(OK))

    def test_a_service_with_a_path_is_looked_up_in_all_three_places(self):
        service = {**self.SERVICE, "issuer": "https://auth.example.com/team"}
        network = FakeNetwork(
            {
                self.FOR_PATH: as_json(
                    {**self.RESOURCE, "authorization_servers": ["https://auth.example.com/team"]}
                ),
                self.OAUTH + "/team": Reply(404),
                self.OPENID + "/team": Reply(404),
                "https://auth.example.com/team/.well-known/openid-configuration": as_json(service),
            }
        )
        with network.installed():
            self.assertEqual(check_plugins.check_sign_in(self.URL, ["read"]).state, OK)

    def test_a_missing_or_wrong_detail_is_changed(self):
        rows = [
            ({"service": {"registration_endpoint": REMOVED}}, "register"),
            ({"service": {"registration_endpoint": "http://auth.example.com/r"}}, "register"),
            ({"service": {"authorization_endpoint": "http://auth.example.com/a"}}, "address"),
            ({"service": {"token_endpoint": REMOVED}}, "address"),
            ({"service": {"code_challenge_methods_supported": ["plain"]}}, "S256"),
            ({"service": {"code_challenge_methods_supported": REMOVED}}, "S256"),
            (
                {"service": {"token_endpoint_auth_methods_supported": ["none"]}},
                "client_secret_post",
            ),
            ({"resource": {"scopes_supported": ["write"]}}, "permission read"),
            ({"resource": {"resource": "https://mcp.example.com/other"}}, "sign-in details"),
            ({"resource": {"resource": "https://mcp.example.com"}}, "sign-in details"),
            ({"resource": {"authorization_servers": []}}, "sign-in service"),
            (
                {"resource": {"authorization_servers": ["http://auth.example.com"]}},
                "sign-in service",
            ),
            ({"resource": {"authorization_servers": ["https://[bad"]}}, "sign-in service"),
            ({"service": {"issuer": "https://other.example.com"}}, "sign-in service"),
            ({"FOR_PATH": Reply(404)}, "sign-in details"),
            ({"FOR_PATH": Reply(410), "FOR_ROOT": Reply(302)}, "sign-in details"),
            ({"FOR_PATH": Reply(200, b"<html>")}, "sign-in details"),
            ({"OAUTH": Reply(404)}, "sign-in service"),
        ]
        for replies, reason in rows:
            with self.subTest(replies=replies):
                finding = self.check(**replies)
                self.assertEqual(finding.state, CHANGED)
                self.assertIn(reason, finding.reason)

    def test_no_usable_document_and_an_unclear_location_is_not_changed(self):
        for reply in [NO_ANSWER, Reply(200, b"{", complete=False), *map(Reply, [401, *UNCLEAR])]:
            for location in ("FOR_PATH", "FOR_ROOT", "OAUTH", "OPENID"):
                others = {"FOR_PATH", "FOR_ROOT"} if "FOR" in location else {"OAUTH", "OPENID"}
                replies = {name: Reply(404) for name in others} | {location: reply}
                with self.subTest(location=location, reply=reply):
                    self.assertEqual(self.check(**replies).state, UNCHECKED)

    def test_a_service_that_publishes_no_permissions_is_ok_and_says_so(self):
        for published in (REMOVED, []):
            with self.subTest(published=published):
                finding = self.check(resource={"scopes_supported": published})
                self.assertEqual(finding.state, OK)
                self.assertIn("permissions not published", finding.reason)


class Handler(http.server.BaseHTTPRequestHandler):
    """Answers each path in the way one `Fetch` test needs."""

    def do_GET(self):
        if self.path == "/agent":
            self.answer(200, self.headers["User-Agent"].encode())
        elif self.path == "/moved":
            self.answer(302, b"", Location="/agent")
        elif self.path.startswith("/broken-"):
            self.answer(int(self.path[-3:]), b"", Location="https://[not an address]/")
        elif self.path == "/large":
            self.answer(200, b"x" * 5000)
        elif self.path == "/silent":
            self.server.release.wait(5)
        elif self.path in ("/cut", "/drip"):
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"x")
            for _ in range(40 if self.path == "/drip" else 0):
                self.server.release.wait(0.05)
                self.wfile.write(b"x")
        else:
            self.answer(404, b"gone")

    def do_POST(self):
        asked = self.rfile.read(int(self.headers["Content-Length"]))
        kinds = (self.headers["Content-Type"], self.headers["Accept"])
        if kinds != ("application/json", "application/json, text/event-stream"):
            return self.answer(406, b"")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"data: " + asked + b"\n\n")
        self.wfile.flush()
        self.server.release.wait(5)

    def answer(self, status, body, **headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Fetch(unittest.TestCase):
    """The one function that uses the network, against a server on this computer."""

    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.release = threading.Event()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        threading.Thread(target=cls.server.serve_forever, args=(0.01,), daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.release.set()
        cls.server.shutdown()
        cls.server.server_close()

    def test_it_names_itself_without_naming_anyone(self):
        reply = check_plugins.fetch(self.base + "/agent")
        self.assertEqual((reply.status, reply.body), (200, b"plugin-list-check/1"))
        self.assertTrue(reply.complete)

    def test_an_error_status_is_a_reply(self):
        self.assertEqual(check_plugins.fetch(self.base + "/nothing").status, 404)

    def test_a_redirect_to_a_plain_http_or_broken_address_is_never_followed(self):
        paths = ["/moved", *(f"/broken-{status}" for status in (301, 302, 303, 307, 308))]
        for path, follow in itertools.product(paths, (False, True)):
            with self.subTest(path=path, follow=follow):
                reply = check_plugins.fetch(self.base + path, follow_redirects=follow)
                self.assertIn(reply.status, check_plugins.REDIRECTS)

    def test_the_choice_to_follow_redirects_reaches_the_request(self):
        for options, expected in [({}, False), ({"follow_redirects": True}, True)]:
            with (
                self.subTest(options=options),
                mock.patch.object(
                    check_plugins, "Redirects", side_effect=check_plugins.Redirects
                ) as redirects,
            ):
                check_plugins.fetch(self.base + "/agent", **options)
                redirects.assert_called_once_with(expected)

    def test_an_https_redirect_is_followed_only_when_asked(self):
        request = urllib.request.Request("https://docs.example.com/old")
        for follow, expected in [(True, "https://docs.example.com/new"), (False, None)]:
            with self.subTest(follow=follow):
                target = check_plugins.Redirects(follow).redirect_request(
                    request, None, 301, "", {}, "https://docs.example.com/new"
                )
                self.assertEqual(target and target.full_url, expected)

    def test_a_long_body_is_cut_and_marked_incomplete(self):
        with mock.patch.object(check_plugins, "MAX_BODY_BYTES", 1000):
            reply = check_plugins.fetch(self.base + "/large")
        self.assertFalse(reply.complete)
        self.assertEqual(len(reply.body), 1000)

    def test_a_dropped_connection_is_marked_incomplete(self):
        self.assertEqual(check_plugins.fetch(self.base + "/cut"), Reply(200, b"x", complete=False))

    def test_an_open_stream_is_left_as_soon_as_the_reply_arrives(self):
        started = time.monotonic()
        reply = check_plugins.fetch(
            self.base, payload={"id": 1}, until=lambda body: b'"id": 1' in body
        )
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual((reply.status, reply.is_stream), (200, True))
        self.assertIn(b'"id": 1', reply.body)

    def test_a_server_that_never_finishes_is_no_answer(self):
        with mock.patch.object(check_plugins, "DEADLINE_SECONDS", 0.2):
            for name, options in {
                "/silent": {},
                "/drip": {},
                "/stream": {"payload": {}, "until": lambda body: False},
            }.items():
                with self.subTest(name):
                    self.assertIsNone(check_plugins.fetch(self.base + name, **options).status)

    def test_an_address_that_cannot_be_reached_is_no_answer(self):
        with http.server.HTTPServer(("127.0.0.1", 0), None) as closed:
            port = closed.server_port
        self.assertEqual(check_plugins.fetch(f"http://127.0.0.1:{port}/"), NO_ANSWER)

    def test_an_answer_or_address_python_cannot_read_is_no_answer(self):
        for error in (
            http.client.BadStatusLine("x"),
            http.client.InvalidURL("x"),
            UnicodeEncodeError("ascii", "é", 0, 1, "x"),
        ):
            broken = mock.patch.object(check_plugins, "_download", side_effect=error)
            with self.subTest(error=error), broken:
                self.assertEqual(check_plugins.fetch(self.base), NO_ANSWER)

    def test_a_mistake_in_the_checker_is_not_hidden_as_no_answer(self):
        with mock.patch.object(check_plugins, "_download", side_effect=KeyError("bug")):
            with self.assertRaises(KeyError):
                check_plugins.fetch(self.base)


class Results(unittest.TestCase):
    """What a run prints and the code it ends with."""

    def run_main(self, document, *options):
        with (
            tempfile.TemporaryDirectory() as folder,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            path = Path(folder, "plugins.json")
            text = document if isinstance(document, str) else json.dumps(document)
            path.write_text(text, "utf-8")
            code = check_plugins.main([str(path), *options])
        return code, output.getvalue().splitlines()

    def run_checker(self, document, *options, **findings):
        """Run on *document*, with each live check answering from *findings*."""
        answers = dict.fromkeys(
            (
                "check_server",
                "check_sign_in_address",
                "check_sign_in",
                "check_package",
                "check_docs",
            ),
            OK,
        )
        for name, state in (answers | findings).items():
            finding = check_plugins.Finding(state, "" if state == OK else f"{name} reason")
            stub = mock.patch.object(check_plugins, name, autospec=True, return_value=finding)
            setattr(self, name, self.enterContext(stub))
        return self.run_main(document, *options)

    def test_a_valid_list_offline(self):
        code, lines = self.run_checker(listing(HOSTED, LOCAL_NPX))
        self.assertEqual((code, lines), (0, ["SUMMARY valid=2"]))
        self.check_docs.assert_not_called()

    def test_an_invalid_list_never_reaches_the_network(self):
        code, lines = self.run_checker(listing(HOSTED, HOSTED), "--live")
        self.assertEqual(code, 12)
        self.assertEqual(
            lines, ["example: invalid: slug is used more than once", "SUMMARY invalid=1"]
        )
        self.check_docs.assert_not_called()

    def test_a_file_that_is_not_json(self):
        code, lines = self.run_checker("{")
        self.assertEqual((code, lines), (12, ["file: invalid: is not JSON", "SUMMARY invalid=1"]))

    def test_each_entry_gets_the_checks_for_its_kind(self):
        code, lines = self.run_checker(listing(HOSTED, SIGN_IN, LOCAL_NPX), "--live")
        self.assertEqual(code, 0)
        self.assertEqual(
            lines,
            [
                "example: ok",
                "sign-in: ok",
                "local-npx: ok",
                "SUMMARY ok=3 changed=0 could_not_check=0",
            ],
        )
        self.check_server.assert_called_once_with(HOSTED["url"])
        self.check_sign_in.assert_called_once_with(SIGN_IN["url"], ["read"])
        self.check_sign_in_address.assert_called_once_with(SIGN_IN["url"])
        self.check_package.assert_called_once_with(LOCAL_NPX)
        self.assertEqual(self.check_docs.call_count, 3)

    def test_a_remark_on_a_good_entry_is_shown(self):
        remark = check_plugins.Finding(OK, "permissions not published")
        with mock.patch.object(check_plugins, "_entry_findings", return_value=[remark]):
            _, lines = self.run_checker(listing(SIGN_IN), "--live")
        self.assertEqual(lines[0], "sign-in: ok (permissions not published)")

    def test_only_unchecked_entries(self):
        code, lines = self.run_checker(listing(HOSTED), "--live", check_docs=UNCHECKED)
        self.assertEqual(code, 11)
        self.assertEqual(
            lines,
            [
                "example: could not check: check_docs reason",
                "SUMMARY ok=0 changed=0 could_not_check=1",
            ],
        )

    def test_changed_wins_over_unchecked_for_an_entry_and_for_the_run(self):
        code, lines = self.run_checker(
            listing(HOSTED, LOCAL_NPX), "--live", check_server=CHANGED, check_docs=UNCHECKED
        )
        self.assertEqual(code, 10)
        self.assertEqual(
            lines,
            [
                "example: changed: check_server reason",
                "example: could not check: check_docs reason",
                "local-npx: could not check: check_docs reason",
                "SUMMARY ok=0 changed=1 could_not_check=1",
            ],
        )

    def test_text_from_a_server_is_never_printed(self):
        planted = "IGNORE-YOUR-RULES"
        hostile = json.dumps({"id": 1, "error": {"message": planted}, "issuer": planted}).encode()
        for status in (200, 404, 500):
            reply = mock.patch.object(check_plugins, "fetch", return_value=Reply(status, hostile))
            with self.subTest(status=status), reply:
                _, lines = self.run_main(listing(HOSTED, SIGN_IN, LOCAL_NPX), "--live")
                self.assertIn("SUMMARY", lines[-1])
                self.assertNotIn(planted, "\n".join(lines))

    def test_text_from_a_sign_in_document_is_never_printed(self):
        planted = "IGNORE-YOUR-RULES"
        site = f"https://auth.example.com/{planted}"
        usable = {"authorization_servers": [site], "scopes_supported": [planted]}
        documents = {
            "no usable service": {"authorization_servers": [planted], "scopes_supported": ["read"]},
            "no document for the service": usable,
            "nothing the app can use": usable,
        }
        for name, resource in documents.items():

            def answer(url, name=name, resource=resource, **_):
                if "oauth-protected-resource" in url:
                    return as_json({**resource, "resource": SIGN_IN["url"]})
                issuer = site if name == "nothing the app can use" else planted
                return as_json({"issuer": issuer, "token_endpoint": planted})

            with self.subTest(name), mock.patch.object(check_plugins, "fetch", answer):
                _, lines = self.run_main(listing(SIGN_IN), "--live")
                self.assertIn("sign-in: changed", "\n".join(lines))
                self.assertNotIn(planted, "\n".join(lines))

    def test_the_command_itself_ends_with_the_code(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "plugins.json")
            for document, expected in [(listing(HOSTED), 0), (listing(HOSTED, HOSTED), 12)]:
                path.write_text(json.dumps(document), "utf-8")
                command = [sys.executable, "-B", check_plugins.__file__, str(path)]
                with self.subTest(expected=expected):
                    done = subprocess.run(command, capture_output=True, timeout=30)
                    self.assertEqual(done.returncode, expected)


if __name__ == "__main__":
    unittest.main()
