"""Check the plugin list in ``plugins.json``.

The default check is offline: the file's shape and the rules every entry must
follow. ``--live`` also asks each service whether its entry is still true. It
only reads public pages and says hello to MCP servers. It never registers an app
or signs in.

Each live check ends as ok, changed or could not check. "Changed" is kept for
answers that only a wrong entry explains, because the monthly task acts on it. A
blocked network, a busy server or a refusal is "could not check".

Nothing a server sent is ever printed. The monthly task reads this output, so a
server's own words could otherwise give it instructions.

Exit codes: 0 all ok, 10 changed, 11 only "could not check", 12 the file breaks a
rule. Python itself uses 1 for a crash and 2 for a wrong option.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import threading
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import SplitResult, quote, urlsplit

FILE_VERSION = 1
FILE_FIELDS = {"version", "plugins"}

#: Longest text allowed in each field, in characters.
TEXT_LIMITS = {
    "name": 60,
    "publisher": 60,
    "description": 200,
    "docs_url": 300,
    "url": 300,
    "note": 200,
}
REQUIRED_TEXT = ("name", "publisher", "description", "docs_url")
ENTRY_FIELDS = {"slug", "auth_type", "command", "args", "scopes", *TEXT_LIMITS}

MAX_SLUG_LENGTH = 32
SLUG = re.compile(r"[a-z0-9]+(?:[_-][a-z0-9]+)*")
#: Plugins the app already has built in.
RESERVED_SLUGS = {"github", "deepwiki"}

MAX_LIST_ITEMS = 30
MAX_ITEM_LENGTH = 200
#: The characters OAuth allows in one scope name.
SCOPE = re.compile(r"[\x21\x23-\x5b\x5d-\x7e]+")

#: No user name, port or fragment, and a host that is a name rather than a number.
PLAIN_HTTPS = re.compile(
    r"https://(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]+"
    r"(?:/[A-Za-z0-9._~%/:@!$&'()*+,;=-]*)?"
    r"(?:\?[A-Za-z0-9._~%/:@!$&'()*+,;=?-]*)?"
)

NPM_PACKAGE = re.compile(
    r"((?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*)@(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)"
)
PYTHON_PACKAGE = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)@(\d+\.\d+\.\d+(?:\.?[a-z]+\d+)?)")
#: For each command: what must come before the package, and how it is pinned.
#: Nothing else may come first, because an option such as ``--from`` or
#: ``--registry`` would make the pinned name run something else.
LAUNCHERS = {"npx": (["-y"], NPM_PACKAGE), "uvx": ([], PYTHON_PACKAGE)}

#: These catch common mistakes only. Whoever merges a change still has to look.
KEY_SHAPE = r"\b(?:sk-|ghp_|gho_|github_pat_|hf_|xox[a-z]-)|[A-Za-z0-9+_-]{32,}"
KEY = re.compile(KEY_SHAPE, re.IGNORECASE)
SECRET = re.compile(r"token|secret|passw|api[-_]?key|bearer|credential|" + KEY_SHAPE, re.IGNORECASE)

EXIT_OK = 0
EXIT_CHANGED = 10
EXIT_UNCHECKED = 11
EXIT_INVALID = 12

OK = "ok"
CHANGED = "changed"
UNCHECKED = "could not check"

#: Some services refuse Python's default name.
USER_AGENT = "plugin-list-check/1"
#: For one whole request, name lookup and redirects included.
DEADLINE_SECONDS = 30
MAX_BODY_BYTES = 5_000_000

REDIRECTS = range(300, 400)
#: Statuses that mean the entry is wrong. The app follows no redirect when it
#: connects or looks up a sign-in, so there a moved address is a wrong one.
SERVER_CHANGED = {*REDIRECTS, 401, 404, 405, 410}
SIGN_IN_ABSENT = {*REDIRECTS, 404, 410}
DOCS_CHANGED = {404, 410}
PACKAGE_CHANGED = {404}

RPC_ID = 1
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": RPC_ID,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "plugin-list-check", "version": "1"},
    },
}


@dataclass(frozen=True)
class Reply:
    """One answer from the network.

    Attributes:
        status: The HTTP status, or ``None`` when no answer could be read.
        body: The body of a good answer, and empty for a redirect or an error.
        is_stream: Whether the body is a stream of events.
        complete: Whether the body was read to its end, or to what was wanted.
    """

    status: int | None
    body: bytes = b""
    is_stream: bool = False
    complete: bool = True


@dataclass(frozen=True)
class Finding:
    """The result of one live check, with the reason in the checker's own words."""

    state: str
    reason: str = ""


def main(argv: list[str] | None = None) -> int:
    """Run the checks, print one line per result and a summary, and return the exit code."""
    parser = argparse.ArgumentParser(description="Check the plugin list.")
    parser.add_argument(
        "path", nargs="?", type=Path, default=Path(__file__).with_name("plugins.json")
    )
    parser.add_argument("--live", action="store_true", help="also ask each service")
    options = parser.parse_args(argv)
    try:
        document = json.loads(options.path.read_text("utf-8"))
        problems = list_problems(document)
    except ValueError:
        problems = ["file: is not JSON"]
    if problems:
        for problem in problems:
            print(problem.replace(": ", ": invalid: ", 1))
        print(f"SUMMARY invalid={len(problems)}")
        return EXIT_INVALID
    if options.live:
        return _report_live(document["plugins"])
    print(f"SUMMARY valid={len(document['plugins'])}")
    return EXIT_OK


def list_problems(document: object) -> list[str]:
    """Every broken rule in the decoded file, each starting with the entry it is about."""
    problem = _file_problem(document)
    if problem:
        return [f"file: {problem}"]
    problems = []
    seen: set[str] = set()
    for position, entry in enumerate(document["plugins"], start=1):
        slug = entry.get("slug") if isinstance(entry, dict) else None
        label = slug if _is_slug(slug) else f"entry {position}"
        problems += [f"{label}: {problem}" for problem in _entry_problems(entry)]
        if label in seen:
            problems.append(f"{label}: slug is used more than once")
        seen.add(label)
    return problems


def pinned_package(entry: dict[str, Any]) -> tuple[str, str] | None:
    """The package name and exact version a local entry runs, or ``None`` if not pinned."""
    before, pattern = LAUNCHERS[entry["command"]]
    args = entry.get("args", [])
    if args[: len(before)] != before or len(args) <= len(before):
        return None
    match = pattern.fullmatch(args[len(before)])
    return (match[1], match[2]) if match else None


def _file_problem(document: object) -> str | None:
    if not isinstance(document, dict):
        return "must be an object"
    version = document.get("version")
    if type(version) is not int or version != FILE_VERSION:
        return f"version must be {FILE_VERSION}"
    if not isinstance(document.get("plugins"), list) or not document["plugins"]:
        return "plugins must be a list with at least one entry"
    if document.keys() - FILE_FIELDS:
        return "has an unknown field"
    return None


def _entry_problems(entry: object) -> list[str]:
    """The entry's broken rules. Later rules rely on the types the first ones check."""
    if not isinstance(entry, dict):
        return ["is not an object"]
    shape = [*_field_problems(entry), *_slug_problems(entry), *_list_problems(entry)]
    return shape or [*_address_problems(entry), *_target_problems(entry), *_auth_problems(entry)]


def _field_problems(entry: dict[str, Any]) -> Iterator[str]:
    for field in REQUIRED_TEXT:
        if field not in entry:
            yield f"is missing {field}"
    for field in sorted(entry.keys() - ENTRY_FIELDS):
        yield f"has an unknown field {json.dumps(field[:40])}"
    for field, limit in TEXT_LIMITS.items():
        if field in entry and not _is_line(entry[field], limit):
            yield f"{field} must be one line of 1 to {limit} characters"


def _slug_problems(entry: dict[str, Any]) -> Iterator[str]:
    slug = entry.get("slug")
    if not _is_slug(slug):
        yield (
            f"slug must be 1 to {MAX_SLUG_LENGTH} lowercase letters and digits, "
            "joined by single - or _"
        )
    elif slug in RESERVED_SLUGS:
        yield "slug is reserved for a plugin the app already has"


def _list_problems(entry: dict[str, Any]) -> Iterator[str]:
    for field in ("args", "scopes"):
        value = entry.get(field, [])
        if not isinstance(value, list) or len(value) > MAX_LIST_ITEMS:
            yield f"{field} must be a list of at most {MAX_LIST_ITEMS} items"
        elif not all(_is_line(item, MAX_ITEM_LENGTH) for item in value):
            yield f"{field} must be lines of 1 to {MAX_ITEM_LENGTH} characters"
        elif field == "scopes" and not all(SCOPE.fullmatch(item) for item in value):
            yield "scopes must be one permission name per item"


def _address_problems(entry: dict[str, Any]) -> Iterator[str]:
    for field in ("docs_url", "url"):
        address = entry.get(field)
        if address is None:
            continue
        if not PLAIN_HTTPS.fullmatch(address):
            yield f"{field} must be a plain https address, with no user name, port or #"
        elif SECRET.search(urlsplit(address).query) or (
            # Some services put a personal key in the path. Docs paths are often long words.
            field == "url" and KEY.search(urlsplit(address).path)
        ):
            yield f"{field} has something that looks like a secret"


def _target_problems(entry: dict[str, Any]) -> Iterator[str]:
    if ("url" in entry) == ("command" in entry):
        yield "needs exactly one of url or command"
    elif "url" in entry:
        if "args" in entry:
            yield "args needs a command"
    elif entry["command"] not in tuple(LAUNCHERS):  # a list here is wrong, but not hashable
        yield "command must be npx or uvx"
    elif pinned_package(entry) is None:
        yield (
            'args must be ["-y", "package@1.2.3"] for npx or ["package@1.2.3"] for uvx, '
            "with an exact version and nothing before it"
        )
    elif any(SECRET.search(arg) for arg in _args_after_package(entry)):
        yield "args has something that looks like a secret"


def _auth_problems(entry: dict[str, Any]) -> Iterator[str]:
    auth_type = entry.get("auth_type")
    if auth_type not in ("none", "oauth"):
        yield "auth_type must be none or oauth"
    elif auth_type == "none":
        if "scopes" in entry:
            yield "scopes is only for a sign-in (oauth) entry"
    elif "url" not in entry:
        yield "a command cannot use oauth"
    elif not entry.get("scopes"):
        yield "a sign-in (oauth) entry needs scopes"


def _args_after_package(entry: dict[str, Any]) -> list[str]:
    before, _ = LAUNCHERS[entry["command"]]
    return entry["args"][len(before) + 1 :]


def _is_slug(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= MAX_SLUG_LENGTH
        and SLUG.fullmatch(value) is not None
    )


def _is_line(value: object, limit: int) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= limit
        and value.isprintable()
        and value == value.strip()
    )


def _report_live(entries: list[dict[str, Any]]) -> int:
    counts = {OK: 0, CHANGED: 0, UNCHECKED: 0}
    for entry in entries:
        findings = _entry_findings(entry)
        states = {finding.state for finding in findings}
        state = next(state for state in (CHANGED, UNCHECKED, OK) if state in states)
        counts[state] += 1
        if state == OK:
            notes = "; ".join(finding.reason for finding in findings if finding.reason)
            print(f"{entry['slug']}: ok" + (f" ({notes})" if notes else ""))
        for finding in findings:
            if finding.state != OK:
                print(f"{entry['slug']}: {finding.state}: {finding.reason}")
    print(f"SUMMARY ok={counts[OK]} changed={counts[CHANGED]} could_not_check={counts[UNCHECKED]}")
    if counts[CHANGED]:
        return EXIT_CHANGED
    return EXIT_UNCHECKED if counts[UNCHECKED] else EXIT_OK


def _entry_findings(entry: dict[str, Any]) -> list[Finding]:
    if "command" in entry:
        target = [check_package(entry)]
    elif entry["auth_type"] == "oauth":
        target = [
            check_sign_in_address(entry["url"]),
            check_sign_in(entry["url"], entry["scopes"]),
        ]
    else:
        target = [check_server(entry["url"])]
    return [*target, check_docs(entry)]


def check_server(url: str) -> Finding:
    """Whether an MCP server answers at *url* without a sign-in."""
    reply = fetch(url, payload=INITIALIZE, until=lambda body: _rpc_reply(body) is not None)
    if reply.status != 200:
        return _by_status(reply, SERVER_CHANGED, "the server")
    message = _rpc_reply(reply.body) or {}
    if not message and (reply.is_stream or not reply.complete):
        return Finding(UNCHECKED, "the server's answer ended early")
    if "error" in message:
        return Finding(UNCHECKED, "the server answered with an error")
    result = message.get("result")
    if isinstance(result, dict) and result.get("protocolVersion"):
        return Finding(OK)
    return Finding(CHANGED, "the address answers, but not as an MCP server")


def check_sign_in_address(url: str) -> Finding:
    """Whether something still answers at *url*, where a server asks for a sign-in.

    The sign-in documents can outlive the address, so they don't show this.
    """
    reply = fetch(url, payload=INITIALIZE, until=lambda _: True)
    if reply.status in (200, 401):
        return Finding(OK)
    return _by_status(reply, SERVER_CHANGED, "the server")


def check_docs(entry: dict[str, Any]) -> Finding:
    """Whether the service's own page still shows the entry's address or package."""
    if "url" in entry:
        wanted = urlsplit(entry["url"])._replace(query="").geturl()
    else:
        wanted, _ = pinned_package(entry)
    reply = fetch(entry["docs_url"], follow_redirects=True)
    if reply.status != 200:
        return _by_status(reply, DOCS_CHANGED, "the docs page")
    if page_shows(reply.body.decode("utf-8", "replace"), wanted):
        return Finding(OK)
    if not reply.complete:
        return Finding(UNCHECKED, "the docs page could not be read in full")
    return Finding(CHANGED, "the docs page no longer shows this address or package")


def page_shows(page: str, wanted: str) -> bool:
    """Whether *page* has *wanted* as a whole, not as part of a longer address or name."""
    try:
        page = html.unescape(page)
    except ValueError:
        pass  # Python refuses to read a character number thousands of digits long.
    # An owner before the name, as in @owner/name, makes it another package.
    before = r"(?:(?P<owner>@[\w.-]+/)|(?<![A-Za-z0-9_.-]))"
    after = r"(?![A-Za-z0-9_~%/-])(?!\.[A-Za-z0-9])"
    matches = re.finditer(before + re.escape(wanted) + after, page)
    return any(match["owner"] is None for match in matches)


def check_package(entry: dict[str, Any]) -> Finding:
    """Whether the exact version the entry runs is still published."""
    name, version = pinned_package(entry)
    if entry["command"] == "npx":
        address = f"https://registry.npmjs.org/{quote(name, safe='@')}/{version}"
    else:
        address = f"https://pypi.org/pypi/{name}/{version}/json"
    reply = fetch(address)
    if reply.status == 200:
        return Finding(OK)
    return _by_status(reply, PACKAGE_CHANGED, "the package registry")


def check_sign_in(url: str, scopes: list[str]) -> Finding:
    """Whether the sign-in details published for *url* still fit what connecting needs.

    Two documents hold them: the MCP server's own (RFC 9728), which names the
    sign-in service, and that service's (RFC 8414 or OpenID Connect). The app
    compares both with the address it asked about, so this does too.
    """
    resource, unclear = _first_document(_resource_locations(url))
    if resource is None:
        return _no_document(unclear, "sign-in details for this address")
    advertised = next(iter(_strings(resource.get("authorization_servers"))), "")
    if not _is_https(advertised):
        return Finding(CHANGED, "the server names no https sign-in service")
    service, unclear = _first_document(_service_locations(advertised))
    if service is None:
        return _no_document(unclear, "details for its sign-in service")
    published = _strings(resource.get("scopes_supported"))
    missing = [scope for scope in scopes if published and scope not in published]
    problems = [
        *_service_problems(service),
        *(f"the server no longer lists the permission {scope}" for scope in missing),
    ]
    if problems:
        return Finding(CHANGED, "; ".join(problems))
    return Finding(OK, "" if published else "permissions not published")


#: An address to read, and the test that its document is the right one.
Location = tuple[str, Callable[[dict[str, Any]], bool]]


def _first_document(locations: Iterator[Location]) -> tuple[dict[str, Any] | None, bool]:
    """The first right document, and whether any location gave an unclear answer.

    A server may fail on a well-known address it doesn't use, so one failure
    must not hide a good document at the next.
    """
    unclear = False
    for address, is_right in locations:
        reply = fetch(address)
        if reply.status == 200 and reply.complete:
            document = _json_object(reply.body)
            if document is not None and is_right(document):
                return document, False
        elif reply.status not in SIGN_IN_ABSENT:
            unclear = True
    return None, unclear


def _no_document(unclear: bool, subject: str) -> Finding:
    if unclear:
        return Finding(UNCHECKED, f"the server's {subject} could not be read")
    return Finding(CHANGED, f"the server publishes no matching {subject}")


def _resource_locations(url: str) -> Iterator[Location]:
    """Where the MCP server's own document may be. The one at the root may name the whole site."""
    endpoint = urlsplit(url)._replace(query="")
    origin = endpoint._replace(path="")
    well_known = origin.geturl() + "/.well-known/oauth-protected-resource"

    def names(*accepted: SplitResult) -> Callable[[dict[str, Any]], bool]:
        wanted = {_address_key(address.geturl()) for address in accepted}
        return lambda document: _address_key(document.get("resource")) in wanted

    if endpoint.path.strip("/"):
        yield well_known + endpoint.path, names(endpoint)
    yield well_known, names(origin, endpoint)


def _service_locations(advertised: str) -> Iterator[Location]:
    """Where the sign-in service's document may be, in the order MCP sets."""

    def is_right(document: dict[str, Any]) -> bool:
        issuer = document.get("issuer")
        return isinstance(issuer, str) and issuer.removesuffix("/") == advertised.removesuffix("/")

    service = urlsplit(advertised)._replace(query="", fragment="")
    path = service.path.removesuffix("/")
    openid = "/.well-known/openid-configuration"
    yield service._replace(path="/.well-known/oauth-authorization-server" + path).geturl(), is_right
    yield service._replace(path=openid + path).geturl(), is_right
    if path:
        yield service._replace(path=path + openid).geturl(), is_right


def _service_problems(service: dict[str, Any]) -> Iterator[str]:
    endpoints = ("authorization_endpoint", "token_endpoint")
    if not all(_is_https(service.get(name)) for name in endpoints):
        yield "the sign-in service has a missing or insecure address"
    if not _is_https(service.get("registration_endpoint")):
        yield "the sign-in service no longer lets apps register"
    if "S256" not in _strings(service.get("code_challenge_methods_supported")):
        yield "the sign-in service does not list PKCE S256"
    if "client_secret_post" not in _strings(service.get("token_endpoint_auth_methods_supported")):
        yield "the sign-in service does not list client_secret_post"


def _by_status(reply: Reply, changed: set[int], subject: str) -> Finding:
    if reply.status is None:
        return Finding(UNCHECKED, f"{subject} did not answer")
    state = CHANGED if reply.status in changed else UNCHECKED
    return Finding(state, f"{subject} answered {reply.status}")


def _rpc_reply(body: bytes) -> dict[str, Any] | None:
    """The answer to ``INITIALIZE`` in *body*, which is one JSON object or a stream of events.

    A server may send requests of its own first, with any id. An error may have
    no id, when the server could not tell which request it is about.
    """
    data: list[bytes] = []
    events = [body]
    for line in [*body.splitlines(), b""]:
        if line.startswith(b"data:"):
            data.append(line.removeprefix(b"data:"))
        elif not line and data:
            events.append(b"\n".join(data))
            data = []
    for event in events:
        message = _json_object(event) or {}
        ids = (RPC_ID, None) if "error" in message else (RPC_ID,)
        if message.get("id") in ids and ("error" in message or "result" in message):
            return message
    return None


def _json_object(body: bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(body)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _strings(value: object) -> list[str]:
    """The non-empty strings in a list a server sent, or none for anything else."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def _is_https(value: object) -> bool:
    key = _address_key(value)
    return key is not None and key[0] == "https" and bool(key[1])


def _address_key(value: object) -> tuple[object, ...] | None:
    """What makes two addresses the same one, or ``None`` if *value* is not an address."""
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    return (
        parts.scheme,
        parts.hostname,
        443 if port is None else port,
        parts.username,
        parts.password,
        parts.path or "/",
        parts.query,
        parts.fragment,
    )


class Redirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects to ``https`` addresses, or none at all."""

    def __init__(self, follow: bool) -> None:
        self._follow = follow

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """The next request, or ``None`` to treat the redirect as the answer."""
        if not self._follow or urlsplit(newurl).scheme != "https":
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)

    def http_error_302(self, req, fp, code, msg, headers):
        """Treat a redirect to a broken address as the answer.

        Python's own error for it quotes the address, which is a server's text.
        """
        try:
            return super().http_error_302(req, fp, code, msg, headers)
        except ValueError:
            return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def fetch(
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    until: Callable[[bytes], bool] | None = None,
    follow_redirects: bool = False,
) -> Reply:
    """Read *url*, or send *payload* to it as JSON.

    The request runs on its own thread, because Python has no time limit for a
    name lookup, nor for a server that sends one byte at a time.

    Args:
        url: The address.
        payload: Sent with POST when given.
        until: Stops reading a stream of events once the body so far satisfies
            it. A server may keep the stream open after the event asked for.
        follow_redirects: Whether to follow redirects to ``https`` addresses.

    Returns:
        The reply. Its status is ``None`` when the host could not be reached or
        did not finish in time.
    """
    outcome: list[Reply | Exception] = []

    def work() -> None:
        try:
            outcome.append(_download(url, payload, until, follow_redirects))
        except Exception as error:
            outcome.append(error)

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(DEADLINE_SECONDS)
    if not outcome or isinstance(outcome[0], (OSError, HTTPException, UnicodeError)):
        return Reply(None)
    if isinstance(outcome[0], Exception):
        raise outcome[0]
    return outcome[0]


def _download(
    url: str,
    payload: dict[str, Any] | None,
    until: Callable[[bytes], bool] | None,
    follow_redirects: bool,
) -> Reply:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    if payload is not None:
        request.data = json.dumps(payload).encode()
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "application/json, text/event-stream")
    opener = urllib.request.build_opener(Redirects(follow_redirects))
    try:
        with opener.open(request, timeout=DEADLINE_SECONDS) as response:
            is_stream = response.headers.get_content_type() == "text/event-stream"
            # Only a stream can stay open, so only a stream is worth testing as it arrives.
            body, complete = _read(response, until if is_stream else None)
            return Reply(response.status, body, is_stream, complete)
    except HTTPError as error:
        error.close()
        return Reply(error.code)


def _read(response: Any, until: Callable[[bytes], bool] | None) -> tuple[bytes, bool]:
    """The body, and whether all that was wanted of it arrived."""
    body = b""
    while len(body) < MAX_BODY_BYTES:
        chunk = response.read1(MAX_BODY_BYTES - len(body))
        if not chunk:
            # What is left of the announced length. A dropped connection leaves some.
            return body, not response.length
        body += chunk
        if until is not None and until(body):
            return body, True
    return body, False


if __name__ == "__main__":
    sys.exit(main())
