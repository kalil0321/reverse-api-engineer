"""The traffic an isolated run's model sees: synthetic credentials and personal data in every part of a capture, and
none of them in what comes out."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import string
import time
from typing import Any
from urllib.parse import quote, quote_plus, unquote

import pytest

from reverse_api.isolation import credentials as isolation_credentials
from reverse_api.isolation import names as isolation_names
from reverse_api.isolation import scripts as isolation_scripts
from reverse_api.isolation import shaper as isolation_shaper
from reverse_api.isolation import traffic
from reverse_api.isolation.names import merge
from reverse_api.isolation.shaper import Shaper, kind
from reverse_api.isolation.traffic import observe
from tests.clock import clock
from tests.fake_secrets import fake_secret


def word() -> str:
    """A made-up name: letters only, so no rule for ids, hex or digits catches it. One that holds a secret's name, such
    as "key" or "sig", is drawn again: as an email's part it would make the email a secret's name, and hide what it holds."""
    while True:
        name = "".join(secrets.choice(string.ascii_lowercase) for _ in range(9))
        if not isolation_names._SECRET_NAME.search(name):
            return name


def alpha_secret() -> str:
    """A credential spelled in letters only: it can pass for a word."""
    return "".join(secrets.choice(string.ascii_letters) for _ in range(14))


def document(text: str) -> str | None:
    found = Shaper(set()).document(text)
    return found["text"] if found else None


def schema(value: Any) -> Any:
    return Shaper(set()).schema(value)


def entry(
    method: Any,
    url: str,
    *,
    headers: dict[str, str] | list[tuple[str, str]] | None = None,
    post: dict[str, Any] | None = None,
    status: Any = 200,
    response_headers: dict[str, str] | None = None,
    body: str | None = None,
    mime: str = "application/json",
    **extra: Any,
) -> dict[str, Any]:
    pairs = list(headers.items()) if isinstance(headers, dict) else list(headers or [])
    return {
        "request": {
            "method": method,
            "url": url,
            "headers": [{"name": k, "value": v} for k, v in pairs],
            **({"postData": post} if post else {}),
        },
        "response": {
            "status": status,
            "headers": [{"name": k, "value": v} for k, v in (response_headers or {}).items()],
            "content": {"mimeType": mime, **({"text": body} if body is not None else {})},
        },
        **extra,
    }


def gql(body: dict[str, Any] | list[Any]) -> dict[str, Any]:
    return entry("POST", "https://a.example/graphql", post={"mimeType": "application/json", "text": json.dumps(body)}, body="{}")


def only(out: dict[str, Any]) -> dict[str, Any]:
    [observation] = out["observations"]
    return observation


class Canaries:
    def __init__(self) -> None:
        self.values: list[str] = []

    def secret(self) -> str:
        return self.add(fake_secret("c"))

    def alpha(self) -> str:
        return self.add(alpha_secret())

    def name(self) -> str:
        return self.add(word())

    def add(self, value: str) -> str:
        self.values.append(value)
        return value

    def leaked(self, text: str) -> list[str]:
        def spellings(v: str) -> set[str]:
            raw = v.encode()
            return {v, quote(v), quote_plus(v), base64.b64encode(raw).decode().rstrip("="), base64.urlsafe_b64encode(raw).decode().rstrip("=")}

        return [v for v in self.values if any(s in text for s in spellings(v))]


@pytest.fixture
def capture() -> tuple[list[dict[str, Any]], Canaries, str]:
    c = Canaries()
    email = f"{c.name()}@{c.name()}.example"
    c.add(email)
    password, token, session, new_session, csrf = c.alpha(), c.alpha(), c.alpha(), c.secret(), c.alpha()
    person, street, account = f"{c.name()} {c.name()}", f"{c.name()} street", c.add(str(secrets.randbelow(10**9) + 10**9))
    phone = c.add(f"+1 555 01{secrets.randbelow(90) + 10}")
    gql_email, gql_id, gql_var, gql_enum = c.add(f"{c.name()}@x.example"), c.add(str(secrets.randbelow(10**8) + 10**8)), c.alpha(), c.alpha().upper()
    file_name, upload_value, page_secret, page_name, b64_secret = c.alpha(), c.alpha(), c.alpha(), c.name(), c.alpha()
    third_party = c.alpha()
    query = (
        f'query Profile($t: String = "{c.alpha()}") {{ user(email: "{gql_email}", id: {gql_id}, kind: {gql_enum}) '
        f'{{ name orders(first: 10) @include(if: true) {{ total note(x: """a\\"""{c.alpha()}""") }} }} }} # {c.name()}'
    )
    persisted = hashlib.sha256(query.encode()).hexdigest()
    entries = [
        entry(
            "POST",
            "https://app.example.com/login",
            headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8", "Referer": f"https://app.example.com/?u={email}"},
            post={"mimeType": "application/x-www-form-urlencoded", "text": f"email={quote_plus(email)}&password={password}&remember=true"},
            response_headers={"Set-Cookie": f"sid={new_session}; Path=/; HttpOnly", "Content-Type": "application/json"},
            body=json.dumps({"ok": True, "user": {"name": person, "email": email}}),
        ),
        entry(
            "GET",
            f"https://app.example.com/api/v2/users/{quote(email)}/orders/{account}?token={token}&q={c.name()}&page=2&since=2024-05-01",
            headers={
                "Authorization": f"Bearer {token}",
                "Cookie": f"sid={session}; theme=dark",
                "X-CSRF-Token": csrf,
                "X-Customer": person,
                "Accept": "application/json, text/plain;q=0.9",
                "User-Agent": f"Mozilla {c.alpha()}",
                "sec-ch-ua": c.alpha(),
            },
            body=json.dumps(
                {
                    "orders": [{"id": account, "total": 12.5, "shipTo": {"street": street, "phone": phone}}] * 3,
                    email: {"note": person},
                    "next": f"https://app.example.com/api/v2/orders?cursor={c.alpha()}",
                    "password": json.dumps({c.alpha(): 1}),
                }
            ),
        ),
        # The session token comes back as a path segment and as a JSON key: still a credential.
        entry("GET", f"https://app.example.com/reset/{token}", body=json.dumps({session: True, "ok": True})),
        entry(
            "POST",
            "https://app.example.com/graphql",
            headers={"content-type": "application/json"},
            post={
                "mimeType": "application/json",
                "text": json.dumps(
                    {
                        "operationName": "Profile",
                        "query": query,
                        "variables": {"token": gql_var},
                        "extensions": {"persistedQuery": {"version": 1, "sha256Hash": persisted}},
                    }
                ),
            },
            body=json.dumps({"data": {"user": {"name": person}}, "query": f"query {c.name()}"}),
        ),
        entry(
            "POST",
            "https://app.example.com/upload",
            post={
                "mimeType": "multipart/form-data",
                "params": [{"name": "doc", "fileName": f"{file_name}.pdf"}, {"name": "label", "value": upload_value}],
            },
            body="{}",
        ),
        entry(
            "GET",
            "https://app.example.com/account",
            mime="text/html",
            body=(
                f"<html><body><h1>Hello {page_name}</h1>"
                f'<script data-id="{c.alpha()}" id="__NEXT_DATA__" type="application/json">'
                f"{json.dumps({'props': {'token': page_secret, 'name': person}})}</script>"
                "</body></html>"
            ),
        ),
        entry("GET", "https://app.example.com/api/v2/me", body=base64.b64encode(json.dumps({"key": b64_secret}).encode()).decode()),
        entry("GET", f"https://tracker.example.net/collect?uid={third_party}", body="{}"),
        entry("GET", "https://app.example.com/live", _webSocketMessages=[{"data": c.alpha()}]),
        entry("GET", "https://app.example.com/static/app.js", mime="application/javascript", body=f"var k='{c.alpha()}'"),
    ]
    entries[6]["response"]["content"]["encoding"] = "base64"
    entries.append(persisted)  # type: ignore[arg-type]  # not an entry: counted, never read
    return entries, c, persisted


def test_no_credential_or_personal_value_comes_out_in_any_spelling(capture):
    entries, canaries, _ = capture
    out = json.dumps(observe(entries, origins={"https://app.example.com"}))
    assert canaries.leaked(out) == []


def test_without_origins_every_site_is_kept_with_its_values_replaced(capture):
    entries, canaries, _ = capture
    out = observe(entries)
    assert any(o["url"] == "https://tracker.example.net/collect" for o in out["observations"])
    assert canaries.leaked(json.dumps(out)) == []


def test_the_structure_a_client_needs_is_kept(capture):
    entries, _, persisted = capture
    out = observe(entries, origins={"https://app.example.com"})
    by_url = {(o["method"], o["url"]): o for o in out["observations"]}

    login = by_url["POST", "https://app.example.com/login"]
    assert login["request_body"] == {"type": "form", "fields": {"email": "email", "password": "string", "remember": "boolean"}}
    assert login["request_headers"] == {"content-type": "application/x-www-form-urlencoded"}
    assert login["response_cookies"] == ["sid"]

    orders = by_url["GET", "https://app.example.com/api/v2/users/{email}/orders/{int}"]
    assert orders["query"] == {"token": "string", "q": "string", "page": "integer", "since": "date"}
    assert orders["request_headers"] == {
        "authorization": "Bearer <CREDENTIAL>",
        "cookie": "<COOKIE>",
        "x-csrf-token": "<SECRET>",
        "x-customer": "<VALUE>",
        "accept": "application/json, text/plain",
    }
    assert orders["request_cookies"] == ["sid", "theme"]
    body = orders["response_body"]["schema"]
    assert body["orders"] == [{"id": "string", "total": "number", "shipTo": {"street": "string", "phone": "string"}}]
    assert body["<key>"] == {"note": "string"} and body["next"] == "url" and body["password"] == "string"

    reset = by_url["GET", "https://app.example.com/reset/{token}"]
    assert reset["response_body"]["schema"] == {"<key>": "boolean", "ok": "boolean"}

    [operation] = by_url["POST", "https://app.example.com/graphql"]["request_body"]["operations"]
    assert operation == {
        "document": (
            'query Profile($t: String = "<string>") { user(email: "<string>", id: 0, kind: ENUM) '
            '{ name orders(first: 0) @include(if: false) { total note(x: "<string>") } } }'
        ),
        "operationName": "Profile",
        "variables": {"token": "string"},
        "persistedQuery": {"sha256Hash": persisted},
    }
    # A response is never read as a GraphQL request, whatever its fields are called.
    assert by_url["POST", "https://app.example.com/graphql"]["response_body"]["schema"]["query"] == "string"

    assert by_url["POST", "https://app.example.com/upload"]["request_body"] == {"type": "form", "fields": {"doc": "file", "label": "string"}}
    page = by_url["GET", "https://app.example.com/account"]["response_body"]
    assert page == {"type": "html", "embedded_json": [{"id": "__NEXT_DATA__", "schema": {"props": {"token": "string", "name": "string"}}}]}
    assert by_url["GET", "https://app.example.com/api/v2/me"]["response_body"] == {"type": "json", "schema": {"key": "string"}}
    assert out["left_out"] == {"other_origin": 1, "static": 1, "unparseable": 1, "websocket": 1}


class TestGraphQL:
    @pytest.mark.parametrize(
        ("text", "rebuilt"),
        [
            ("query Q($a:Int=123456$b:Int=4){f(a:$a,b:$b)}", "query Q($a: Int = 0, $b: Int = 0) { f(a: $a, b: $b) }"),
            ('query Q{f(x:"""a\\"""BlueJay""")}', 'query Q { f(x: "<string>") }'),
            ('query Q{f(x:BLUEJAY,b:true,n:null,l:[1,"a"],o:{k:2})}', 'query Q { f(x: ENUM, b: false, n: null, l: [0 "<string>"], o: {k: 0}) }'),
            ("query Q{f @skip(if:true)}", "query Q { f @skip(if: false) }"),
            ("# hello\nquery Q {id}", "query Q { id }"),
            ("\ufeff{ me { name } }", "{ me { name } }"),
            ("fragment F on User { id } query { ...F }", "fragment F on User { id } query { ... F }"),
            (
                "mutation Pay($card_123456789:ID!){ alice_123456789:pay(id:$card_123456789) @tag_123456789 }",
                "mutation Pay($_name1: ID!) { _name2 : pay(id: $_name1) @_name3 }",
            ),
        ],
    )
    def test_literals_go_names_that_read_as_data_are_renamed_and_structure_stays(self, text, rebuilt):
        assert document(text) == rebuilt

    @pytest.mark.parametrize(
        "text",
        [
            "query alice@example.org",
            "query alice",
            "{alice@example.org}",
            'query Alice { me(secret:"BlueJay',
            'query Q { f(x: """never closed) }',
            "query Q { f } }",
            "query Q { f(x: 1",
            "query Q { $x }",
            'query Q { "BlueJay" }',
            pytest.param("x" * (isolation_names.MAX_DOCUMENT_CHARS + 1), id="too long"),
        ],
    )
    def test_text_that_is_not_a_whole_document_is_not_one(self, text):
        assert document(text) is None

    def test_a_search_for_text_that_looks_like_graphql_is_a_string(self):
        out = only(observe([gql({"query": "query alice@example.org", "extensions": {"persistedQuery": {"sha256Hash": "f" * 64}}})]))
        assert out["request_body"] == {"type": "json", "schema": {"query": "string", "extensions": {"persistedQuery": {"sha256Hash": "string"}}}}

    def test_a_query_string_that_is_not_graphql_is_a_string(self):
        out = observe([entry("GET", "https://a.example/s?query=%7Balice%40example.org%7D", body="{}")])
        assert only(out)["query"] == {"query": "email"} and "alice" not in json.dumps(out)

    def test_an_operation_name_must_be_one_the_document_defines(self):
        [operation] = only(observe([gql({"query": "query A { a }", "operationName": "user123456789"})]))["request_body"]["operations"]
        assert "operationName" not in operation

    def test_a_hash_is_kept_only_when_it_is_its_documents(self):
        text = "query A { a }"
        right, wrong = hashlib.sha256(text.encode()).hexdigest(), "e" * 64
        [kept] = only(observe([gql({"query": text, "extensions": {"persistedQuery": {"sha256Hash": right}}})]))["request_body"]["operations"]
        [dropped] = only(observe([gql({"query": text, "extensions": {"persistedQuery": {"sha256Hash": wrong}}})]))["request_body"]["operations"]
        assert kept["persistedQuery"] == {"sha256Hash": right} and "persistedQuery" not in dropped

    def test_a_hash_without_its_document_is_kept_since_the_server_holds_the_query(self):
        hashed = secrets.token_hex(32)
        [operation] = only(observe([gql({"extensions": {"persistedQuery": {"sha256Hash": hashed}}, "variables": {"id": 1}})]))["request_body"][
            "operations"
        ]
        assert operation == {"variables": {"id": "integer"}, "persistedQuery": {"sha256Hash": hashed}}

    def test_a_hash_with_a_trailing_newline_is_not_a_hash(self):
        out = observe([gql({"extensions": {"persistedQuery": {"sha256Hash": "e" * 64 + "\n"}}})])
        assert "e" * 64 not in json.dumps(out)

    def test_a_batch_keeps_each_operation_and_batches_merge_by_operation(self):
        a, b, c = ({"query": f"query {n} {{ {n.lower()} }}", "operationName": n} for n in "ABC")
        out = only(observe([gql([a, b]), gql([a, c])]))
        assert [o["operationName"] for o in out["request_body"]["operations"]] == ["A", "B", "C"]

    def test_a_raw_graphql_body_is_read(self):
        e = entry(
            "POST", "https://a.example/graphql", post={"mimeType": "application/graphql", "text": 'query Q { me(id: "x") { name } }'}, body="{}"
        )
        assert only(observe([e]))["request_body"] == {"type": "graphql", "operations": [{"document": 'query Q { me(id: "<string>") { name } }'}]}

    def test_a_get_keeps_its_document_and_a_hash_that_matches_it(self):
        text = 'query Q { q(s: "' + fake_secret() + '") }'
        url = "https://a.example/graphql?" + "&".join(
            [
                "query=" + quote(text),
                "variables=" + quote(json.dumps({"id": fake_secret()})),
                "extensions=" + quote(json.dumps({"persistedQuery": {"sha256Hash": hashlib.sha256(text.encode()).hexdigest()}})),
            ]
        )
        query = only(observe([entry("GET", url, body="{}")]))["query"]
        assert query == {
            "query": {"graphql": 'query Q { q(s: "<string>") }'},
            "variables": {"id": "string"},
            "extensions": {"persistedQuery": {"sha256Hash": hashlib.sha256(text.encode()).hexdigest()}},
        }


class TestPaths:
    @pytest.mark.parametrize(
        ("segment", "shown"),
        [
            ("api", "api"),
            ("v2", "v2"),
            ("oauth2", "oauth2"),
            ("graphql", "graphql"),
            ("index.html", "index.html"),
            ("getUserV2Profile", "getUserV2Profile"),
            ("12345", "{int}"),
            ("1", "1"),
            ("42", "42"),
            ("123", "{int}"),
            ("3f2504e0-4f89-11d3-9a0c-0305e82c3301", "{uuid}"),
            ("jane%40example.com", "{email}"),
            ("a1b2c3d4e5f6a7b8", "{hex}"),
            ("YWxpY2U6YWJj", "{token}"),
            ("abc%0A", "{segment}"),
            ("item-2024-1234", "{segment}"),
            ("~jane", "{segment}"),
            ("x" * 41, "{segment}"),
        ],
    )
    def test_a_segment_that_looks_like_data_becomes_a_typed_parameter(self, segment, shown):
        assert only(observe([entry("GET", f"https://a.example/{segment}", body="{}")]))["url"] == f"https://a.example/{shown}"

    def test_a_position_with_three_values_is_a_parameter_and_its_requests_merge(self):
        names = [word() for _ in range(3)]
        out = observe([entry("GET", f"https://a.example/users/{n}/posts", body='{"id": 1}') for n in names])
        assert [(o["url"], o["count"]) for o in out["observations"]] == [("https://a.example/users/{segment}/posts", 3)]

    def test_a_parameter_found_for_one_status_holds_for_the_others(self):
        names = [word() for _ in range(3)]
        entries = [entry("GET", f"https://a.example/users/{n}", body='{"id": 1}') for n in names]
        entries.append(entry("GET", f"https://a.example/users/{names[1]}", status=404, body='{"error": "x"}'))
        out = json.dumps(observe(entries))
        assert not any(n in out for n in names)

    def test_endpoints_that_answer_differently_or_say_nothing_are_not_a_parameter(self):
        out = observe([entry("GET", f"https://a.example/api/{n}", body=json.dumps({n: 1})) for n in ("jobs", "teams", "users")])
        assert sorted(o["url"] for o in out["observations"]) == [f"https://a.example/api/{n}" for n in ("jobs", "teams", "users")]
        out = observe([entry("GET", f"https://a.example/api/{n}", body="{}") for n in ("search", "list", "create")])
        assert len(out["observations"]) == 3

    @pytest.mark.parametrize("status", [400, 401, 500])
    def test_endpoints_that_fail_alike_are_told_apart_by_their_other_answers(self, status):
        names = ("jobs", "teams", "users")
        failed = [entry("GET", f"https://a.example/api/{n}", status=status, body='{"error": "x"}') for n in names]
        answered = [entry("GET", f"https://a.example/api/{n}", body=json.dumps({n: 1})) for n in names]
        out = observe(failed + answered)["observations"]
        assert sorted((o["status"], o["url"]) for o in out) == [(s, f"https://a.example/api/{n}") for s in (200, status) for n in names]
        assert [o["response_body"]["schema"] for o in out if o["status"] == 200] == [{n: "integer"} for n in names]

    def test_an_endpoint_that_only_fails_is_kept_beside_two_that_answer(self):
        entries = [entry("GET", f"https://a.example/api/{n}", status=401, body='{"error": "x"}') for n in ("jobs", "teams", "users")]
        entries += [entry("GET", f"https://a.example/api/{n}", body=json.dumps({n: 1})) for n in ("jobs", "teams")]
        assert {o["url"] for o in observe(entries)["observations"]} == {f"https://a.example/api/{n}" for n in ("jobs", "teams", "users")}

    def test_those_that_only_fail_are_a_parameter_beside_the_endpoints_that_answer(self):
        names = [word() for _ in range(3)]
        entries = [entry("GET", f"https://a.example/api/{n}", status=401, body='{"error": "x"}') for n in ("jobs", "teams", *names)]
        entries += [entry("GET", f"https://a.example/api/{n}", body=json.dumps({n: 1})) for n in ("jobs", "teams")]
        assert sorted((o["status"], o["url"], o["count"]) for o in observe(entries)["observations"]) == [
            (200, "https://a.example/api/jobs", 1),
            (200, "https://a.example/api/teams", 1),
            (401, "https://a.example/api/jobs", 1),
            (401, "https://a.example/api/teams", 1),
            (401, "https://a.example/api/{segment}", 3),
        ]

    @pytest.mark.parametrize(
        "answers",
        [
            [(0, 200, '{"id": 1}')],
            [(0, None, '{"id": 1}')],
            [(0, 200, '{"id": 1}'), (1, 201, '{"id": 1}')],
            [(0, 201, '{"id": 1, "new": true}'), (0, 200, '{"id": 1}')],
            [(0, 200, '{"id": 1}'), (1, 200, '{"id": 1}'), (2, 200, '{"id": 1}'), (0, 201, '{"id": 1, "new": true}')],
            [(i, status, body) for i in (0, 1) for status, body in ((200, '{"id": 1}'), (201, '{"new": true}'))],
            [(0, 200, '{"id": 1}'), (1, 200, '{"id": 1}'), (1, 201, '{"new": true}')],
        ],
    )
    def test_names_that_fail_alike_and_do_not_differ_otherwise_stay_a_parameter(self, answers):
        names = [word() for _ in range(3)]
        entries = [entry("PUT", f"https://a.example/users/{n}", status=400, body='{"error": "x"}') for n in names]
        entries += [entry("PUT", f"https://a.example/users/{names[i]}", status=status, body=body) for i, status, body in answers]
        out = json.dumps(observe(entries))
        assert not any(n in out for n in names)

    def test_a_typed_parameter_is_kept_when_its_neighbours_collapse(self):
        entries = [entry("GET", f"https://a.example/u/{n}", body='{"id": 1}') for n in ("alpha", "bravo", "charlie")]
        entries.append(entry("GET", "https://a.example/u/123", body='{"id": 1}'))
        assert sorted(o["url"] for o in observe(entries)["observations"]) == ["https://a.example/u/{int}", "https://a.example/u/{segment}"]

    def test_two_values_are_not_enough_to_tell(self):
        out = observe([entry("GET", f"https://a.example/{n}", body="{}") for n in ("jobs", "teams")])
        assert sorted(o["url"] for o in out["observations"]) == ["https://a.example/jobs", "https://a.example/teams"]

    def test_many_routes_do_not_crowd_out_the_rest(self, monkeypatch):
        entries = [entry("GET", f"https://a.example/users/u{word()}", body='{"id": 1}') for _ in range(traffic.MAX_OBSERVATIONS)]
        entries.append(entry("GET", "https://a.example/api/orders", body='{"orders": []}'))
        assert "https://a.example/api/orders" in [o["url"] for o in observe(entries)["observations"]]


class TestNames:
    def test_keys_that_are_data_are_replaced(self):
        assert schema({"jane@x.example": 1, "user_123456": 2, "a1b2c3d4e5f6a7": 3, "YWxpY2U6YWJj": 4, "abc\n": 5, "ok_name": 6}) == {
            "<key>": "integer",
            "ok_name": "integer",
        }

    def test_a_credential_seen_anywhere_never_comes_out_as_a_name(self):
        token = alpha_secret()
        entries = [
            entry("GET", "https://a.example/me", headers={"Authorization": f"Bearer {token}"}, body="{}"),
            entry("GET", f"https://a.example/reset/{quote(token[:1])}{token[1:]}?{token}=1", headers={token: "x"}, body=json.dumps({token: 1})),
        ]
        assert token not in json.dumps(observe(entries)) and token.lower() not in json.dumps(observe(entries))

    def test_a_credentials_json_is_not_read(self):
        inner = alpha_secret()
        assert schema({"password": json.dumps({inner: 1})}) == {"password": "string"}
        assert only(observe([entry("GET", "https://a.example/x?token=%7B%22BlueJay%22%3A1%7D", body="{}")]))["query"] == {"token": "string"}

    def test_cookie_values_never_become_cookie_names(self):
        out = observe(
            [
                entry("GET", "https://a.example/x", headers={"Cookie": 'sid="x;BlueJay=1"'}, body="{}"),
                entry("GET", "https://a.example/y", response_headers={"Set-Cookie": "sid=x\n Qmx1ZUpheQ=="}, body="{}"),
            ]
        )
        assert "BlueJay" not in json.dumps(out) and "Qmx1ZUpheQ" not in json.dumps(out)

    def test_html_attributes_other_than_id_are_not_taken_for_it(self):
        html = (
            '<script data-id="BlueJay" type="application/json">{"x":1}</script>'
            '<script data-type="application/json" title=\'id="Red"\'>{"y":1}</script>'
        )
        body = only(observe([entry("GET", "https://a.example/p", mime="text/html", body=html)]))["response_body"]
        assert body == {"type": "html", "embedded_json": [{"id": None, "schema": {"x": "integer"}}]}

    def test_method_and_status_carry_nothing_but_their_vocabulary(self):
        out = observe(
            [entry("BlueJay", "https://a.example/x", status=5551234567, body="{}"), entry("GET\n", "https://a.example/y", status=True, body="{}")]
        )
        assert {(o["method"], o.get("status")) for o in out["observations"]} == {("OTHER", None)}


class TestHeaders:
    def test_accept_parameters_do_not_smuggle_media_types(self):
        headers = {"Accept": 'text/plain;note="a,application/BlueJay,b", */*'}
        assert only(observe([entry("GET", "https://a.example/x", headers=headers, body="{}")]))["request_headers"] == {"accept": "text/plain, */*"}

    @pytest.mark.parametrize("value", ["alice/secret", "application/v1.anna-5551234567", "text/x-YWxpY2U6YWJj"])
    def test_media_types_that_look_like_data_are_not_kept(self, value):
        out = observe([entry("GET", "https://a.example/x", headers={"Content-Type": value}, body="x", mime=value)])
        assert value.lower() not in json.dumps(out).lower()

    def test_the_authorization_scheme_comes_out_in_its_one_spelling(self):
        headers = {"Authorization": "bEaReR xyzxyzxyz", "Proxy-Authorization": "Weird xyzxyzxyz"}
        out = only(observe([entry("GET", "https://a.example/x", headers=headers, body="{}")]))["request_headers"]
        assert out == {"authorization": "Bearer <CREDENTIAL>", "proxy-authorization": "<CREDENTIAL>"}

    def test_browser_noise_headers_are_dropped(self):
        headers = {"Accept-Language": "fr", "sec-fetch-mode": "cors", "Access-Control-Allow-Origin": "*", "X-Api-Version": "3", ":authority": "a"}
        assert only(observe([entry("GET", "https://a.example/x", headers=headers, body="{}")]))["request_headers"] == {"x-api-version": "<VALUE>"}


class TestValues:
    @pytest.mark.parametrize(
        ("text", "found"),
        [
            ("", "empty"),
            ("TRUE", "boolean"),
            ("null", "null"),
            ("-42", "integer"),
            ("3.14", "number"),
            ("2024-05-01", "date"),
            ("2024-05-01T10:00:00Z", "date-time"),
            ("https://x.example/a?b=c", "url"),
            ("a@b.example", "email"),
            ('{"a": [1, "x"]}', {"a": ["integer|string"]}),
            ("{not json", "string"),
        ],
    )
    def test_text_is_reduced_to_its_type(self, text, found):
        assert kind(text) == found

    def test_shapes_have_bounds(self):
        deep: Any = "leaf"
        for _ in range(20):
            deep = {"a": deep}
        assert "..." in json.dumps(schema(deep))
        wide = schema({f"k{i}": i for i in range(100)})
        assert len(wide) == isolation_names.MAX_KEYS + 1 and wide["..."] == "36 more keys"

    def test_a_merged_shape_has_bounds_too(self):
        merged = schema([{f"a{i}": 1 for i in range(64)}, {f"b{i}": 1 for i in range(64)}])
        assert len(merged[0]) == isolation_names.MAX_KEYS + 1

    def test_json_nested_in_strings_has_bounds_too(self):
        text = "1"
        for _ in range(12):
            text = json.dumps({"a": text})
        assert "..." in json.dumps(kind(text))

    def test_merging_keeps_both_objects_keys_takes_nulls_and_unions_types_in_any_order(self):
        assert merge({"a": "integer"}, {"b": "string", "a": "null"}) == {"a": "integer|null", "b": "string"}
        assert merge("null", {"name": "string"}) == {"name": "string"} == merge({"name": "string"}, "null")
        assert merge(merge({"a": "integer"}, "null"), "string") == merge("string", merge("null", {"a": "integer"})) == "mixed"
        assert merge(["integer"], []) == ["integer"]

    def test_repeated_fields_merge_their_types(self):
        e = entry("POST", "https://a.example/f", post={"mimeType": "application/x-www-form-urlencoded", "text": "a=1&a=x&user[name]=b"}, body="{}")
        assert only(observe([e]))["request_body"] == {"type": "form", "fields": {"a": "integer|string", "user[name]": "string"}}


class TestBodies:
    def test_a_body_that_says_json_but_is_not_is_left_out(self):
        assert only(observe([entry("GET", "https://a.example/x", body="{oops " + fake_secret())]))["response_body"] == {
            "type": "omitted",
            "reason": "unparseable JSON",
        }

    def test_binary_is_left_out(self):
        e = entry("GET", "https://a.example/x", body=base64.b64encode(b"\xff\xfe\x00" + fake_secret().encode()).decode(), mime="application/pdf")
        e["response"]["content"]["encoding"] = "base64"
        assert only(observe([e]))["response_body"] == {"type": "omitted", "reason": "binary"}

    def test_an_unknown_type_is_left_out_with_its_media_type_when_that_is_one(self):
        out = only(observe([entry("GET", "https://a.example/x", body=fake_secret(), mime="application/x-protobuf")]))
        assert out["response_body"] == {"type": "omitted", "reason": "application/x-protobuf"}

    def test_a_body_too_large_to_read_is_left_out_before_it_is_decoded(self, monkeypatch):
        monkeypatch.setattr(isolation_shaper, "MAX_BODY_CHARS", 10)
        monkeypatch.setattr(isolation_credentials, "MAX_BODY_CHARS", 10)
        e = entry("GET", "https://a.example/x", body=base64.b64encode(json.dumps({"a": fake_secret()}).encode()).decode())
        e["response"]["content"]["encoding"] = "base64"
        assert only(observe([e]))["response_body"] == {"type": "omitted", "reason": "too large"}

    def test_form_params_are_read_even_when_the_raw_text_is_too_large(self, monkeypatch):
        monkeypatch.setattr(isolation_shaper, "MAX_BODY_CHARS", 10)
        monkeypatch.setattr(isolation_credentials, "MAX_BODY_CHARS", 10)
        post = {"mimeType": "multipart/form-data", "params": [{"name": "doc", "fileName": "a.pdf"}], "text": "x" * 100}
        assert only(observe([entry("POST", "https://a.example/u", post=post, body="{}")]))["request_body"] == {
            "type": "form",
            "fields": {"doc": "file"},
        }

    def test_a_body_without_its_own_type_takes_the_headers(self):
        e = entry("POST", "https://a.example/f", headers={"Content-Type": "application/x-www-form-urlencoded"}, post={"text": "ok=1"}, body="{}")
        assert only(observe([e]))["request_body"] == {"type": "form", "fields": {"ok": "integer"}}

    def test_a_json_answer_is_not_static_whatever_the_path_says(self):
        assert only(observe([entry("POST", "https://a.example/api/users.js", body='{"id": 1}')]))["response_body"]["type"] == "json"

    def test_the_hars_query_list_is_read_when_the_url_has_none(self):
        e = entry("GET", "https://a.example/s", body="{}")
        e["request"]["queryString"] = [{"name": "page", "value": "2"}]
        assert only(observe([e]))["query"] == {"page": "integer"}


class TestHtmlScriptMerge:
    @staticmethod
    def page(*scripts: tuple[str | None, Any], url: str = "https://a.example/item") -> dict[str, Any]:
        tags = []
        for sid, data in scripts:
            id_attr = f' id="{sid}"' if sid is not None else ""
            kind_attr = "application/ld+json" if sid is None else "application/json"
            tags.append(f'<script{id_attr} type="{kind_attr}">{json.dumps(data)}</script>')
        return entry("GET", url, mime="text/html", body=f"<html><body>{''.join(tags)}</body></html>")

    def test_multiple_anonymous_scripts_stay_distinct_and_merge_across_observations(self):
        obs1 = self.page((None, {"@type": "Organization", "name": "Acme"}), (None, {"@type": "Product", "price": 10}))
        obs2 = self.page(
            (None, {"@type": "Organization", "name": "Acme", "url": "https://a.example"}),
            (None, {"@type": "Product", "price": 12.5}),
        )
        obs3 = self.page(
            (None, {"@type": "Organization", "name": "Acme", "founded": 2020}),
            (None, {"@type": "Product", "price": 10, "inStock": True}),
        )

        two = only(observe([obs1, obs2]))["response_body"]["embedded_json"]
        assert two == [
            {"id": None, "schema": {"<key>": "string", "name": "string", "url": "url"}},
            {"id": None, "schema": {"<key>": "string", "price": "integer|number"}},
        ]

        three = only(observe([obs1, obs2, obs3]))["response_body"]["embedded_json"]
        assert three == [
            {"id": None, "schema": {"<key>": "string", "name": "string", "url": "url", "founded": "integer"}},
            {"id": None, "schema": {"<key>": "string", "price": "integer|number", "inStock": "boolean"}},
        ]

    def test_multiple_redacted_id_scripts_stay_distinct_and_merge_across_observations(self):
        obs1 = self.page(("user-123456", {"user": "alice"}), ("order-654321", {"orderId": 1}))
        obs2 = self.page(("user-999999", {"user": "bob", "active": True}), ("order-888888", {"orderId": 2, "total": 9.5}))

        embedded = only(observe([obs1, obs2]))["response_body"]["embedded_json"]
        assert embedded == [
            {"id": "<id>", "schema": {"user": "string", "active": "boolean"}},
            {"id": "<id>", "schema": {"orderId": "integer", "total": "number"}},
        ]

    def test_duplicate_named_script_ids_merge_on_single_and_multiple_observations(self):
        obs1 = self.page(
            ("state", {"a": 1}),
            ("state", {"b": "x"}),
            ("s1", {"v": 1}),
            ("s2", {"v": 2}),
            ("s3", {"v": 3}),
            ("s4", {"v": 4}),
        )
        single = only(observe([obs1]))["response_body"]
        assert single["embedded_json"] == [
            {"id": "state", "schema": {"a": "integer", "b": "string"}},
            {"id": "s1", "schema": {"v": "integer"}},
            {"id": "s2", "schema": {"v": "integer"}},
            {"id": "s3", "schema": {"v": "integer"}},
            {"id": "s4", "schema": {"v": "integer"}},
        ]
        assert traffic._merge_field("response_body", single, single) == single

        obs2 = self.page(("state", {"c": True}))
        merged = only(observe([obs1, obs2]))["response_body"]["embedded_json"]
        assert merged[0] == {"id": "state", "schema": {"a": "integer", "b": "string", "c": "boolean"}}
        assert len(merged) == isolation_names.MAX_SCRIPTS

    def test_html_parameter_collapsing_works_with_duplicate_and_anonymous_scripts(self):
        duplicate_entries = [
            self.page(("state", {"a": 1}), ("state", {"b": "x"}), url="https://a.example/users/alice"),
            self.page(("state", {"a": 1}), ("state", {"b": "x"}), url="https://a.example/users/alice"),
            self.page(("state", {"a": 1}), ("state", {"b": "x"}), url="https://a.example/users/bob"),
            self.page(("state", {"a": 1}), ("state", {"b": "x"}), url="https://a.example/users/carol"),
        ]
        assert [(o["url"], o["count"]) for o in observe(duplicate_entries)["observations"]] == [("https://a.example/users/{segment}", 4)]

        anon_entries = [
            self.page((None, {"org": "Acme"}), (None, {"price": 10}), url="https://a.example/users/alice"),
            self.page((None, {"org": "Acme"}), (None, {"price": 10}), url="https://a.example/users/alice"),
            self.page((None, {"org": "Acme"}), (None, {"price": 10}), url="https://a.example/users/bob"),
            self.page((None, {"org": "Acme"}), (None, {"price": 10}), url="https://a.example/users/carol"),
        ]
        out = only(observe(anon_entries))
        assert out["url"] == "https://a.example/users/{segment}" and out["count"] == 4
        assert out["response_body"]["embedded_json"] == [
            {"id": None, "schema": {"org": "string"}},
            {"id": None, "schema": {"price": "integer"}},
        ]

    def test_reordered_anonymous_scripts_do_not_become_mixed(self):
        obs1 = self.page((None, {"name": "Acme"}), (None, [{"price": 1}]))
        obs2 = self.page((None, [{"price": 1}]), (None, {"name": "Acme"}))
        assert only(observe([obs1, obs2]))["response_body"]["embedded_json"] == [
            {"id": None, "schema": {"name": "string"}},
            {"id": None, "schema": [{"price": "integer"}]},
        ]

        obs3 = self.page((None, [{"price": 2.5}]), (None, {"name": "Acme", "url": "https://a.example"}))
        assert only(observe([obs1, obs3]))["response_body"]["embedded_json"] == [
            {"id": None, "schema": {"name": "string", "url": "url"}},
            {"id": None, "schema": [{"price": "integer|number"}]},
        ]

    def test_missing_anonymous_script_does_not_pollute_unrelated_schema(self):
        obs1 = self.page((None, {"name": "Acme"}), (None, {"price": 1}))
        obs2 = self.page((None, {"price": 2.5}))
        assert only(observe([obs1, obs2]))["response_body"]["embedded_json"] == [
            {"id": None, "schema": {"name": "string"}},
            {"id": None, "schema": {"price": "integer|number"}},
        ]

    def test_json_ld_scripts_that_share_only_their_type_stay_apart(self):
        context = "https://schema.org"
        obs1 = self.page((None, {"@context": context, "@type": "Organization", "legalName": "Acme"}))
        obs2 = self.page((None, {"@context": context, "@type": "BreadcrumbList", "itemListElement": []}))
        schemas = [script["schema"] for script in only(observe([obs1, obs2]))["response_body"]["embedded_json"]]
        assert ["legalName" in s for s in schemas] == [True, False] and ["itemListElement" in s for s in schemas] == [False, True]

    def test_missing_anonymous_list_script_matches_by_element_keys(self):
        obs1 = self.page((None, [{"name": "Acme"}]), (None, [{"price": 1}]))
        obs2 = self.page((None, [{"price": 2.5}]))
        assert only(observe([obs1, obs2]))["response_body"]["embedded_json"] == [
            {"id": None, "schema": [{"name": "string"}]},
            {"id": None, "schema": [{"price": "integer|number"}]},
        ]

    @pytest.mark.parametrize(
        "alice,others",
        [
            ([["a", "b"], ["a", "b"]], [["b", "a"], ["a", "b"]]),
            ([["ab", "ac"], ["c", "bc"], ["c", "bc"]], [["ab", "ac"], ["c", "bc"]]),
        ],
    )
    def test_the_order_of_scripts_and_a_page_seen_again_do_not_show_a_username(self, alice, others):
        def seen(name, pages):
            return [self.page(*((None, dict.fromkeys(keys, 1)) for keys in page), url=f"https://a.example/users/{name}") for page in pages]

        entries = [*seen("alice", alice), *seen("bob", others), *seen("carol", others)]
        assert only(observe(entries))["url"] == "https://a.example/users/{segment}"

    def test_the_order_of_scripts_does_not_change_how_many_there_are(self):
        first = [{"id": None, "schema": {"a": "integer"}}, {"id": None, "schema": {"a": "integer", "b": "integer"}}]
        page = [{"id": None, "schema": dict.fromkeys("abc", "integer")}, {"id": None, "schema": {"b": "integer"}}]
        assert len(isolation_scripts.merge_scripts(first, page)) == len(isolation_scripts.merge_scripts(first, page[::-1]))

    def test_max_scripts_cap_merges_existing_and_adds_none(self, monkeypatch):
        monkeypatch.setattr(isolation_scripts, "MAX_SCRIPTS", 3)
        obs1 = self.page(("s0", {"a": 1}), (None, {"d": 1}), (None, {"e": 1}))
        obs2 = self.page(
            (None, {"d": 2}),
            (None, {"e": 2, "extraAnon": True}),
            ("s0", {"a": 2, "extraNamed": "ok"}),
            ("s_new", {"ignored": 1}),
            (None, {"tooMany": 1}),
        )

        embedded = only(observe([obs1, obs2]))["response_body"]["embedded_json"]
        assert len(embedded) == 3
        assert embedded == [
            {"id": "s0", "schema": {"a": "integer", "extraNamed": "string"}},
            {"id": None, "schema": {"d": "integer", "tooMany": "integer"}},
            {"id": None, "schema": {"e": "integer", "extraAnon": "boolean"}},
        ]


class TestHostileInput:
    @pytest.mark.parametrize(
        "bad",
        [
            None,
            42,
            "not a list",
            [None, 1, "x", {}, {"request": 1}, {"request": {"url": 1}}],
            [{"request": {"url": "https://a.example/", "method": 10**4300}}],
            [{"request": {"url": "https://a.example/", "headers": [{"name": 10**4300, "value": "x"}]}}],
            [{"request": {"url": "https://a.example/", "postData": {"mimeType": [1], "params": [{"name": 1, "value": [1]}]}}}],
            [{"request": {"url": "https://a.example/", "queryString": "not-a-list"}}],
            [
                {
                    "request": {
                        "url": "https://a.example/",
                        "queryString": [
                            None,
                            1,
                            "x",
                            {"name": 1, "value": [1]},
                            {"name": "token", "value": None},
                            {"name": "token", "value": [1]},
                            {"name": "token", "value": 10**4300},
                        ],
                    }
                }
            ],
            [{"request": {"url": "https://a.example/"}, "response": {"content": {"mimeType": 10**4300, "text": 5}}}],
        ],
    )
    def test_nothing_raises(self, bad):
        assert isinstance(observe(bad), dict)

    def test_deep_nesting_does_not_raise(self):
        value: Any = None
        for _ in range(10_000):
            value = [value]
        assert isinstance(observe([{"request": {"url": "https://a.example/", "method": value}}]), dict)

    @pytest.mark.parametrize(
        "make",
        [
            lambda n: entry("GET", "https://a.example/x", body=json.dumps({"a": "a@" + "." * n + "@"})),
            lambda n: entry("GET", "https://a.example/x", mime="text/html", body="<script>" * n),
            lambda n: gql({"query": "{" + '\\"' * n}),
            lambda n: entry("GET", "https://a.example" + "/a" * n, body="{}"),
            lambda n: entry("GET", "https://a.example/x?" + "&".join(f"query={{f{i}}}" for i in range(n)), body="{}"),
        ],
    )
    def test_time_grows_linearly(self, make):
        def timed(n: int) -> float:
            # The best of three: a busy machine slows one run, not the shape of the curve.
            best = float("inf")
            for _ in range(3):
                start = time.perf_counter()
                observe([make(n)])
                best = min(best, time.perf_counter() - start)
            return best

        timed(500)
        small, large = timed(2_000), timed(8_000)
        assert large < max(small * 12, 0.05)  # four times the input; quadratic work would take sixteen times as long

    def test_many_requests_to_one_route_stay_bounded(self):
        entries = [
            entry("GET", "https://a.example/x", headers={f"x-h{word()}": "1"}, response_headers={"Set-Cookie": f"c{word()}=1"}, body="{}")
            for _ in range(300)
        ]
        out = only(observe(entries))
        assert len([k for k in out["request_headers"] if k != "..."]) <= isolation_names.MAX_NAMES
        assert len(out["response_cookies"]) <= isolation_names.MAX_NAMES

    def test_the_output_has_a_total_budget(self, monkeypatch):
        monkeypatch.setattr(traffic, "MAX_OUTPUT_CHARS", 1_000)
        entries = [entry("GET", f"https://a.example/r{w}", body=json.dumps({f"k{i}": i for i in range(50)})) for w in ("alpha", "bravo", "charlie")]
        out = observe(entries)
        assert len(json.dumps(out["observations"])) <= 1_000 and out["left_out"]["over_limit"] >= 1


def test_requests_with_the_same_route_and_status_merge_their_shapes():
    out = only(observe([entry("GET", "https://a.example/x?a=1", body='{"a": 1}'), entry("GET", "https://a.example/x?b=x", body='{"b": null}')]))
    assert out["count"] == 2 and out["query"] == {"a": "integer", "b": "string"}
    assert out["response_body"] == {"type": "json", "schema": {"a": "integer", "b": "null"}}


def test_there_is_a_limit_on_observations(monkeypatch):
    monkeypatch.setattr(traffic, "MAX_OBSERVATIONS", 2)
    out = observe([entry("GET", f"https://a.example/{w}", body="{}") for w in ("alpha", "bravo", "charlie", "delta", "echo")])
    assert len(out["observations"]) == 2 and out["left_out"] == {"over_limit": 3}


class TestCredentialsWherever:
    """A secret found in any place a credential lives never comes out as a name, a segment or a media type anywhere."""

    @staticmethod
    def sources(secret: str) -> dict[str, dict[str, Any]]:
        def body(text: str, **content: Any) -> dict[str, Any]:
            return {"mimeType": "application/json", "text": text, **content}

        def qs(params: list[Any], url: str = "https://a.example/s") -> dict[str, Any]:
            e = entry("GET", url, body="{}")
            e["request"]["queryString"] = params
            return e

        basic = base64.b64encode(f"alice:{secret}".encode()).decode()
        many = "&".join(f"x{i}=1" for i in range(100)) + f"&token={secret}"
        return {
            "authorization": entry("GET", "https://a.example/s", headers={"Authorization": f"Bearer {secret}"}, body="{}"),
            "basic": entry("GET", "https://a.example/s", headers={"Authorization": f"Basic {basic}"}, body="{}"),
            "quoted cookie": entry("GET", "https://a.example/s", headers={"Cookie": f'sid="{secret}"'}, body="{}"),
            "response json": entry("GET", "https://a.example/s", body=json.dumps({"access_token": secret})),
            "response form": entry("GET", "https://a.example/s", body=f"password={secret}", mime="application/x-www-form-urlencoded"),
            "base64 request": entry(
                "POST",
                "https://a.example/s",
                post=body(base64.b64encode(json.dumps({"token": secret}).encode()).decode(), encoding="base64"),
                body="{}",
            ),
            "json in a string": entry("POST", "https://a.example/s", post=body(json.dumps({"nested": json.dumps({"token": secret})})), body="{}"),
            "get variables": entry("GET", "https://a.example/s?variables=" + quote(json.dumps({"token": secret})), body="{}"),
            "query string": qs([{"name": "token", "value": secret}]),
            "query string encoded json": qs([{"name": "variables", "value": quote(json.dumps({"token": secret}))}]),
            "query string encoded name": qs([{"name": "%74oken", "value": secret}]),
            "nested in secret query": entry("GET", "https://a.example/s?auth=" + quote(json.dumps({"api_key": secret})), body="{}"),
            "page script": entry(
                "GET", "https://a.example/s", mime="text/html", body=f'<script type="application/json">{{"token": "{secret}"}}</script>'
            ),
            "graphql literal": gql({"query": f'mutation {{ login(password: "{secret}") {{ ok }} }}'}),
            "past the first names": entry("GET", "https://a.example/s?" + many, body="{}"),
            "a request without a url": {"request": {"postData": body(json.dumps({"token": secret}))}},
        }

    @pytest.mark.parametrize("source", list(sources.__func__(alpha_secret()).keys()))
    def test_it_is_found_wherever_it_lives(self, source):
        secret = alpha_secret()
        mirror = entry(
            "GET",
            f"https://a.example/reset/{secret}?{secret}=1",
            headers={f"x-{secret}": "1", "Accept": f"application/{secret.lower()}"},
            body=json.dumps({secret: 1}),
        )
        out = json.dumps(observe([self.sources(secret)[source], mirror]))
        assert secret.lower() not in out.lower()

    def test_a_name_that_holds_it_is_replaced_too(self):
        secret = alpha_secret()
        b64 = base64.b64encode(secret.encode()).decode().rstrip("=")
        entries = [
            entry("GET", "https://a.example/me", headers={"Authorization": f"Bearer {secret}"}, body="{}"),
            gql({"query": f"query Q {{ user {{ {secret}_suffix {b64}_suffix }} }}"}),
            entry("GET", "https://a.example/x", headers={b64: "1"}, body=json.dumps({b64.lower(): 1})),
        ]
        out = json.dumps(observe(entries)).lower()
        assert secret.lower() not in out and b64.lower() not in out

    def test_what_a_secret_field_holds_is_opaque_keys_included(self):
        assert only(observe([entry("GET", "https://a.example/x", body=json.dumps({"token": {"bluejayish": 1}}))]))["response_body"] == {
            "type": "json",
            "schema": {"token": {"<key>": "integer"}},
        }

    def test_a_querystring_credential_is_redacted_including_in_earlier_entries(self):
        secret = word()
        earlier = entry(
            "GET",
            f"https://a.example/reset/{secret}",
            headers={f"x-{secret}": "1"},
            body=json.dumps({secret: 1}),
        )
        later = entry("GET", "https://a.example/s", body="{}")
        later["request"]["queryString"] = [{"name": "token", "value": secret}]
        observed = observe([earlier, later])
        out = json.dumps(observed)
        assert secret.lower() not in out.lower()
        by_url = {o["url"]: o for o in observed["observations"]}
        assert by_url["https://a.example/reset/{token}"]["request_headers"] == {"<header>": "<VALUE>"}
        assert by_url["https://a.example/reset/{token}"]["response_body"] == {"type": "json", "schema": {"<key>": "integer"}}

    @pytest.mark.parametrize("trailing", ["token_type=bearer", "next=/jobs?page=2"])
    def test_a_fragment_credential_is_redacted_including_in_earlier_entries(self, trailing):
        secret = word()
        earlier = entry(
            "GET",
            f"https://a.example/reset/{secret}",
            headers={f"x-{secret}": "1"},
            body=json.dumps({secret: 1}),
        )
        later = entry("GET", f"https://a.example/cb#access_token={secret}&{trailing}", body="{}")
        observed = observe([earlier, later])
        out = json.dumps(observed)
        assert secret.lower() not in out.lower()
        by_url = {o["url"]: o for o in observed["observations"]}
        assert by_url["https://a.example/reset/{token}"]["request_headers"] == {"<header>": "<VALUE>"}

    @pytest.mark.parametrize("route", ["/callback", "/callback/id=1"])
    def test_a_credential_after_a_hash_route_is_found(self, route):
        secret = word()
        earlier = entry("GET", f"https://a.example/reset/{secret}", body="{}")
        source = entry("GET", f"https://a.example/#{route}?access_token={secret}", body="{}")
        observed = observe([earlier, source])
        out = json.dumps(observed)
        assert secret.lower() not in out.lower()
        assert "https://a.example/reset/{token}" in {o["url"] for o in observed["observations"]}

    @pytest.mark.parametrize("prefix", ["", "/callback?"])
    def test_a_fragment_credential_past_1024_pairs_is_still_found(self, prefix):
        secret = fake_secret()
        padding = "x=1&" * 1024
        source = entry("GET", f"https://a.example/#{prefix}{padding}access_token={secret}")
        assert secret in isolation_credentials._credentials([source])

    def test_fragment_parsing_is_bounded_by_length(self, monkeypatch):
        first, last = fake_secret(), fake_secret()
        fragment = f"access_token={first}&"
        monkeypatch.setattr(isolation_credentials, "MAX_BODY_CHARS", len(fragment))
        source = entry("GET", f"https://a.example/#{fragment}/callback?access_token={last}")
        found = isolation_credentials._credentials([source])
        assert first in found and last not in found

    def test_a_querystring_credential_is_scanned_even_when_url_has_query(self):
        secret = word()
        embedded = word()
        source = entry("GET", "https://a.example/s?page=1", body="{}")
        source["request"]["queryString"] = [
            "not-a-dict",
            {"name": 123, "value": ["bad"]},
            {"name": "token", "value": secret},
            {"name": "variables", "value": json.dumps({"api_key": embedded})},
        ]
        mirror = entry(
            "GET",
            f"https://a.example/reset/{secret}/{embedded}",
            headers={f"x-{secret}": "1", f"x-{embedded}": "1"},
            body=json.dumps({secret: 1, embedded: 2}),
        )
        out = json.dumps(observe([mirror, source]))
        assert secret.lower() not in out.lower() and embedded.lower() not in out.lower()

    @pytest.mark.parametrize("padding", [{"name": "q", "value": "a"}, None])
    def test_a_querystring_credential_past_1024_entries_is_still_found(self, padding):
        secret = word()
        source = entry("GET", "https://a.example/s", body="{}")
        source["request"]["queryString"] = [padding] * (traffic.MAX_NAMES * 16) + [{"name": "token", "value": secret}]
        earlier = entry("GET", f"https://a.example/reset/{secret}", headers={f"x-{secret}": "1"}, body=json.dumps({secret: 1}))
        out = json.dumps(observe([earlier, source]))
        assert secret.lower() not in out.lower()

    def test_percent_encoded_querystring_entries_are_discovered(self):
        nested, encoded_name, encoded_val = word(), word(), word()
        slashed = f"{word()}/{word()}"
        plussed = f"{word()}+{word()}"
        source = entry("GET", "https://a.example/s", body="{}")
        source["request"]["queryString"] = [
            {"name": "variables", "value": quote(json.dumps({"token": nested}))},
            {"name": "%74oken", "value": encoded_name},
            {"name": "token", "value": f"%{ord(encoded_val[0]):02x}{encoded_val[1:]}"},
            {"name": "token", "value": quote(slashed, safe="")},
            {"name": "token", "value": plussed},
        ]
        found = isolation_credentials._credentials([source])
        assert slashed in found and plussed in found and plussed.replace("+", " ") in found
        mirror = entry(
            "GET",
            f"https://a.example/reset/{nested}/{encoded_name}/{encoded_val}",
            headers={f"x-{nested}": "1", f"x-{encoded_name}": "1", f"x-{encoded_val}": "1"},
            body=json.dumps({nested: 1, encoded_name: 2, encoded_val: 3}),
        )
        out = json.dumps(observe([mirror, source]))
        assert nested.lower() not in out.lower()
        assert encoded_name.lower() not in out.lower()
        assert encoded_val.lower() not in out.lower()

    def test_nested_secret_inside_secret_named_query_param_is_discovered(self):
        nested_url, nested_qs = word(), word()
        url_source = entry("GET", "https://a.example/u?auth=" + quote(json.dumps({"api_key": nested_url})), body="{}")
        qs_source = entry("GET", "https://a.example/q", body="{}")
        qs_source["request"]["queryString"] = [{"name": "auth", "value": json.dumps({"api_key": nested_qs})}]
        mirror = entry(
            "GET",
            f"https://a.example/reset/{nested_url}/{nested_qs}",
            headers={f"x-{nested_url}": "1", f"x-{nested_qs}": "1"},
            body=json.dumps({nested_url: 1, nested_qs: 2}),
        )
        out = json.dumps(observe([mirror, url_source, qs_source]))
        assert nested_url.lower() not in out.lower() and nested_qs.lower() not in out.lower()

    @pytest.mark.parametrize(
        "name,hidden",
        [
            ("facetKeys", False), ("sort_keys", False), ("key%77ords", False),
            ("apiKeys", True), ("recoveryKeys", True), ("session_tokens", True),
        ],
    )  # fmt: skip
    @pytest.mark.parametrize("shape", ["list", "plain", "nested"])
    def test_a_list_of_names_in_a_query_is_not_a_secret(self, name, hidden, shape):
        listed = word()
        value = {"list": json.dumps([listed]), "plain": listed, "nested": json.dumps({unquote(name): [listed]})}[shape]
        source = entry("GET", "https://a.example/s", body="{}")
        source["request"]["queryString"] = [{"name": "variables" if shape == "nested" else name, "value": value}]
        urls = {o["url"] for o in observe([entry("GET", f"https://a.example/{listed}", body="{}"), source])["observations"]}
        assert (f"https://a.example/{listed}" not in urls) is hidden

    def test_encoded_secret_named_querystring_json_redacts_all_keys_and_leaves(self):
        secret_key = word()
        earlier = entry("GET", f"https://a.example/reset/{secret_key}", body="{}")
        source = entry("GET", "https://a.example/s", body="{}")
        source["request"]["queryString"] = [{"name": "%74oken", "value": json.dumps({secret_key: 1})}]
        observed = observe([earlier, source])
        out = json.dumps(observed)
        assert secret_key.lower() not in out.lower()
        by_url = {o["url"]: o for o in observed["observations"]}
        assert "https://a.example/reset/{token}" in by_url
        assert by_url["https://a.example/s"]["query"] == {"<param>": {"<key>": "integer"}}


def test_a_carriage_return_ends_a_graphql_comment():
    text = 'query Q { id #\r f(x:"""\nBlueJay\n#""")\n}'
    rebuilt = document(text)
    assert rebuilt is None or "BlueJay" not in rebuilt


class TestPlainWords:
    """A word that only contains a secret's name, such as the "auth" in "author", holds no secret."""

    @pytest.mark.parametrize(
        "name", ["author", "authorName", "AUTHOR_ID", "keywords", "designer_id", "insights", "assignee", "assignedTo", "signals", "passengers"]
    )
    def test_a_plain_word_is_not_a_secret_name(self, name):
        assert not isolation_names.secret_name(name)

    @pytest.mark.parametrize(
        "name",
        ["key", "apikey", "accessToken", "session_id", "X-Sig", "signature", "authuser", "authorization", "authority", "nonce", "otp", "pin"]
        # A plain word beside a secret's name, or run into other letters, exempts nothing.
        + ["authorToken", "author_key", "keyword_auth", "authorkey", "AUTHORTOKEN"]
        + ["authorIzation", "AuthorIZATION", "author_ization", "Author-Isation"],
    )
    def test_a_secret_name_stays_one(self, name):
        assert isolation_names.secret_name(name)

    def test_an_author_hides_no_other_name(self):
        post = {"description": "d", "username": "u", "author": {"username": "bob", "description": "bio"}}
        seen = only(observe([entry("GET", "https://a.example/api/description", body=json.dumps(post))]))
        assert seen["url"] == "https://a.example/api/description"
        assert seen["response_body"]["schema"] == {
            "description": "string",
            "username": "string",
            "author": {"username": "string", "description": "string"},
        }

    def test_a_credential_inside_an_author_never_comes_out(self):
        secret = word()
        body = json.dumps({"author": {"token": secret, secret: 1}})
        assert secret not in json.dumps(observe([entry("GET", f"https://a.example/{secret}", body=body)]))


class TestGeneratedIds:
    @pytest.mark.parametrize(
        "value", ["kXqTzRmWpLvBnYcHdGsJf", "x9k2m7qpwzrt", "mfrggzdfmztwq2lk", "jNQXAC9IVRw", "zqxwvutsrponmlk", "tz4a98xxat96iws9zmbrgj3a"]
    )
    def test_a_generated_id_is_not_kept_as_a_segment_or_a_name(self, value):
        e = entry(
            "GET",
            f"https://a.example/share/{value}?filter_{value}=1",
            response_headers={"Set-Cookie": f"seen_{value}=1"},
            body=json.dumps({value: 1}),
        )
        assert value not in json.dumps(observe([e]))

    @pytest.mark.parametrize("name", ["sha256Hash", "getUserV2Profile", "oauth2callback", "XMLHttpRequest", "operationName", "accessibility"])
    def test_names_with_digits_or_capitals_that_are_words_stay(self, name):
        assert only(observe([entry("GET", f"https://a.example/{name}", body=json.dumps({name: 1}))]))["response_body"]["schema"] == {name: "integer"}


class TestHosts:
    def test_a_host_label_that_reads_as_data_is_a_parameter(self):
        out = observe([entry("GET", "https://5f2b9c1e8a7d4630.cdn.example.com/api/items", body='{"a": 1}')])
        assert only(out)["url"] == "https://{host}.cdn.example.com/api/items"

    def test_a_credential_as_a_host_label_is_a_parameter(self):
        secret = word() + word()
        entries = [
            entry("GET", "https://a.example/me", headers={"Cookie": f"sid={secret}"}, body="{}"),
            entry("GET", f"https://{secret}.files.example.com/api/blob", body='{"a": 1}'),
        ]
        assert secret not in json.dumps(observe(entries))

    def test_an_ip_address_and_a_word_host_stay(self):
        out = observe([entry("GET", "http://10.20.30.40:8080/api/items", body="{}"), entry("GET", "https://api.example.com/x", body="{}")])
        assert sorted(o["url"] for o in out["observations"]) == ["http://10.20.30.40:8080/api/items", "https://api.example.com/x"]


def test_many_distinct_credentials_keep_the_time_linear():
    def capture(n: int) -> list[dict[str, Any]]:
        return [
            entry("GET", f"https://a.example/r{i % 7}", response_headers={"Set-Cookie": f"AWSALB={fake_secret() * 3}"}, body="{}") for i in range(n)
        ]

    captures = {n: capture(n) for n in (500, 2_000)}  # four times the entries
    best = dict.fromkeys(captures, float("inf"))
    for _ in range(5):
        for n, entries in captures.items():
            start = clock()
            observe(entries)
            best[n] = min(best[n], clock() - start)
    assert best[2_000] < max(best[500] * 8, 0.05)


def test_a_lone_surrogate_does_not_raise():
    e = entry("GET", "https://a.example/x", headers={"Cookie": "sid=abcdef\ud800gh"}, body="{}")
    e["request"]["queryString"] = [{"name": "q", "value": "x\udc80"}]
    assert isinstance(observe([e]), dict)


@pytest.mark.parametrize(
    ("value", "kept"),
    [("text/x-alicewonderland", None), ("application/vnd.api+json", "application/vnd.api+json"), ("application/json", "application/json")],
)
def test_media_types_are_a_fixed_vocabulary(value, kept):
    assert isolation_names.media(value) == kept
