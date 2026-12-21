"""The traffic an isolated run's model sees: synthetic credentials and personal data in every part of a capture, and
none of them in what comes out."""

from __future__ import annotations

import base64
import json
import secrets
import string
from typing import Any
from urllib.parse import quote, quote_plus

import pytest

from reverse_api import traffic
from reverse_api.traffic import graphql_document, kind, merge, observe, schema
from tests.fake_secrets import fake_secret


def word() -> str:
    """A made-up name: letters only, so no rule for ids, hex or digits catches it."""
    return "".join(secrets.choice(string.ascii_lowercase) for _ in range(9))


def entry(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    post: dict[str, Any] | None = None,
    status: int = 200,
    response_headers: dict[str, str] | None = None,
    body: str | None = None,
    mime: str = "application/json",
    **extra: Any,
) -> dict[str, Any]:
    return {
        "request": {
            "method": method,
            "url": url,
            "headers": [{"name": k, "value": v} for k, v in (headers or {}).items()],
            **({"postData": post} if post else {}),
        },
        "response": {
            "status": status,
            "headers": [{"name": k, "value": v} for k, v in (response_headers or {}).items()],
            "content": {"mimeType": mime, **({"text": body} if body is not None else {})},
        },
        **extra,
    }


class Canaries:
    def __init__(self) -> None:
        self.values: list[str] = []

    def secret(self) -> str:
        return self.add(fake_secret("c"))

    def name(self) -> str:
        return self.add(word())

    def add(self, value: str) -> str:
        self.values.append(value)
        return value

    def leaked(self, text: str) -> list[str]:
        forms = {v: (v, quote(v), quote_plus(v), base64.b64encode(v.encode()).decode().rstrip("=")) for v in self.values}
        return [v for v, spellings in forms.items() if any(s in text for s in spellings)]


@pytest.fixture
def capture() -> tuple[list[dict[str, Any]], Canaries]:
    c = Canaries()
    email = f"{c.name()}@{c.name()}.example"
    c.add(email)
    password, token, session, new_session, csrf = c.secret(), c.secret(), c.secret(), c.secret(), c.secret()
    person, street, account = f"{c.name()} {c.name()}", f"{c.name()} street", c.add(str(secrets.randbelow(10**9) + 10**9))
    phone = c.add(f"+1 555 01{secrets.randbelow(90) + 10}")
    gql_email, gql_id, gql_var = c.add(f"{c.name()}@x.example"), c.add(str(secrets.randbelow(10**8) + 10**8)), c.secret()
    file_name, upload_value, page_secret, page_name, b64_secret = c.secret(), c.secret(), c.secret(), c.name(), c.secret()
    third_party = c.secret()
    persisted = secrets.token_hex(32)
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
                "User-Agent": f"Mozilla {c.secret()}",
                "sec-ch-ua": c.secret(),
            },
            body=json.dumps(
                {
                    "orders": [{"id": account, "total": 12.5, "shipTo": {"street": street, "phone": phone}}] * 3,
                    email: {"note": person},
                    "next": f"https://app.example.com/api/v2/orders?cursor={c.secret()}",
                }
            ),
        ),
        entry(
            "POST",
            "https://app.example.com/graphql",
            headers={"content-type": "application/json"},
            post={
                "mimeType": "application/json",
                "text": json.dumps(
                    {
                        "operationName": "Profile",
                        "query": (
                            f'query Profile {{ user(email: "{gql_email}", id: {gql_id}) '
                            f"{{ name orders(first: 10) {{ total }} }} }} # {c.name()}"
                        ),
                        "variables": {"token": gql_var},
                        "extensions": {"persistedQuery": {"version": 1, "sha256Hash": persisted}},
                    }
                ),
            },
            body=json.dumps({"data": {"user": {"name": person}}}),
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
                f'<script id="__NEXT_DATA__" type="application/json">{json.dumps({"props": {"token": page_secret, "name": person}})}</script>'
                "</body></html>"
            ),
        ),
        entry("GET", "https://app.example.com/api/v2/me", body=base64.b64encode(json.dumps({"key": b64_secret}).encode()).decode()),
        entry("GET", f"https://tracker.example.net/collect?uid={third_party}", body="{}"),
        entry("GET", "https://app.example.com/live", _webSocketMessages=[{"data": c.secret()}]),
        entry("GET", "https://app.example.com/static/app.js", mime="application/javascript", body=f"var k='{c.secret()}'"),
    ]
    entries[5]["response"]["content"]["encoding"] = "base64"
    entries.append(persisted)  # type: ignore[arg-type]  # not an entry: counted, never read
    return entries, c


def test_no_credential_or_personal_value_comes_out_in_any_spelling(capture):
    entries, canaries = capture
    out = json.dumps(observe(entries, origins={"https://app.example.com"}))
    assert canaries.leaked(out) == []


def test_the_structure_a_client_needs_is_kept(capture):
    entries, _ = capture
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
    assert body["<key>"] == {"note": "string"} and body["next"] == "url"

    graphql = by_url["POST", "https://app.example.com/graphql"]["request_body"]
    assert graphql["operationName"] == "Profile"
    assert graphql["document"] == 'query Profile { user(email: "<string>", id: 0) { name orders(first: 0) { total } } }'
    assert graphql["variables"] == {"token": "string"}
    assert len(graphql["persistedQuery"]["sha256Hash"]) == 64

    assert by_url["POST", "https://app.example.com/upload"]["request_body"] == {"type": "form", "fields": {"doc": "file", "label": "string"}}
    page = by_url["GET", "https://app.example.com/account"]["response_body"]
    assert page == {"type": "html", "embedded_json": [{"id": "__NEXT_DATA__", "schema": {"props": {"token": "string", "name": "string"}}}]}
    assert by_url["GET", "https://app.example.com/api/v2/me"]["response_body"] == {"type": "json", "schema": {"key": "string"}}
    assert out["left_out"] == {"other_origin": 1, "static": 1, "unparseable": 1, "websocket": 1}


def test_without_origins_every_site_is_kept_with_its_values_replaced(capture):
    entries, canaries = capture
    out = observe(entries)
    assert any(o["url"] == "https://tracker.example.net/collect" for o in out["observations"])
    assert canaries.leaked(json.dumps(out)) == []


class TestPaths:
    @pytest.mark.parametrize(
        ("segment", "shown"),
        [
            ("api", "api"),
            ("v2", "v2"),
            ("oauth2", "oauth2"),
            ("graphql", "graphql"),
            ("index.html", "index.html"),
            ("12345", "{int}"),
            ("3f2504e0-4f89-11d3-9a0c-0305e82c3301", "{uuid}"),
            ("jane%40example.com", "{email}"),
            ("a1b2c3d4e5f6a7b8", "{hex}"),
            ("item-2024-1234", "{segment}"),
            ("~jane", "{segment}"),
            ("x" * 41, "{segment}"),
        ],
    )
    def test_a_segment_that_looks_like_data_becomes_a_typed_parameter(self, segment, shown):
        out = observe([entry("GET", f"https://a.example/{segment}", body="{}")])
        assert out["observations"][0]["url"] == f"https://a.example/{shown}"

    def test_a_position_with_three_values_is_a_parameter_and_its_requests_merge(self):
        names = [word() for _ in range(3)]
        out = observe([entry("GET", f"https://a.example/users/{n}/posts", body='{"id": 1}') for n in names])
        assert [(o["url"], o["count"]) for o in out["observations"]] == [("https://a.example/users/{segment}/posts", 3)]

    def test_endpoints_that_answer_differently_are_not_a_parameter(self):
        out = observe([entry("GET", f"https://a.example/api/{n}", body=json.dumps({n: 1})) for n in ("jobs", "teams", "users")])
        assert sorted(o["url"] for o in out["observations"]) == [f"https://a.example/api/{n}" for n in ("jobs", "teams", "users")]

    def test_two_values_are_not_enough_to_tell(self):
        out = observe([entry("GET", f"https://a.example/{n}", body="{}") for n in ("jobs", "teams")])
        assert sorted(o["url"] for o in out["observations"]) == ["https://a.example/jobs", "https://a.example/teams"]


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
        assert len(wide) == traffic.MAX_KEYS + 1 and wide["..."] == "36 more keys"

    def test_json_nested_in_strings_has_bounds_too(self):
        text = "1"
        for _ in range(12):
            text = json.dumps({"a": text})
        assert "..." in json.dumps(kind(text))

    def test_keys_that_are_data_are_replaced(self):
        assert schema({"jane@x.example": 1, "user_123456": 2, "a1b2c3d4e5f6a7": 3, "ok_name": 4}) == {"<key>": "integer", "ok_name": "integer"}

    def test_merging_keeps_both_objects_keys_and_unions_types(self):
        assert merge({"a": "integer"}, {"b": "string", "a": "null"}) == {"a": "integer|null", "b": "string"}
        assert merge(["integer"], []) == ["integer"]
        assert merge("string", {"a": "integer"}) == "mixed"


class TestBodies:
    def test_a_body_that_says_json_but_is_not_is_left_out(self):
        out = observe([entry("GET", "https://a.example/x", body="{oops " + fake_secret())])
        assert out["observations"][0]["response_body"] == {"type": "omitted", "reason": "unparseable JSON"}

    def test_binary_is_left_out(self):
        e = entry("GET", "https://a.example/x", body=base64.b64encode(b"\xff\xfe\x00" + fake_secret().encode()).decode(), mime="application/pdf")
        e["response"]["content"]["encoding"] = "base64"
        assert observe([e])["observations"][0]["response_body"] == {"type": "omitted", "reason": "binary"}

    def test_an_unknown_type_is_left_out_with_its_media_type(self):
        out = observe([entry("GET", "https://a.example/x", body=fake_secret(), mime="application/x-protobuf")])
        assert out["observations"][0]["response_body"] == {"type": "omitted", "reason": "application/x-protobuf"}

    def test_a_body_too_large_to_read_is_left_out(self, monkeypatch):
        monkeypatch.setattr(traffic, "MAX_BODY_CHARS", 10)
        out = observe([entry("GET", "https://a.example/x", body=json.dumps({"a": fake_secret()}))])
        assert out["observations"][0]["response_body"] == {"type": "omitted", "reason": "too large"}

    def test_a_batch_of_graphql_operations_is_read_as_one(self):
        ops = [{"query": "query A { a }", "operationName": "A"}, {"query": "mutation B { b(x: 1) }", "operationName": "B"}]
        body = observe([entry("POST", "https://a.example/graphql", post={"mimeType": "application/json", "text": json.dumps(ops)}, body="{}")])
        assert body["observations"][0]["request_body"]["type"] == "graphql-batch"
        assert [o["document"] for o in body["observations"][0]["request_body"]["operations"]] == ["query A { a }", "mutation B { b(x: 0) }"]

    def test_a_graphql_get_keeps_its_document_and_its_persisted_hash(self):
        hashed = secrets.token_hex(32)
        url = "https://a.example/graphql?" + "&".join(
            [
                "query=" + quote('query Q { q(s: "' + fake_secret() + '") }'),
                "variables=" + quote(json.dumps({"id": fake_secret()})),
                "extensions=" + quote(json.dumps({"persistedQuery": {"sha256Hash": hashed}})),
            ]
        )
        query = observe([entry("GET", url, body="{}")])["observations"][0]["query"]
        assert query == {
            "query": {"graphql": 'query Q { q(s: "<string>") }'},
            "variables": {"id": "string"},
            "extensions": {"persistedQuery": {"sha256Hash": hashed}},
        }

    def test_a_hash_that_is_not_one_stays_hidden(self):
        value = fake_secret()
        body = {"query": "query A { a }", "extensions": {"persistedQuery": {"sha256Hash": value}}}
        out = observe([entry("POST", "https://a.example/g", post={"mimeType": "application/json", "text": json.dumps(body)}, body="{}")])
        assert value not in json.dumps(out)


def test_graphql_literals_go_but_names_stay():
    doc = 'query Q($id: ID!) { user(id: $id, name: """block ' + fake_secret() + '""", n: -1.5e3, tag: "a\\"b") { field2 orders(first: 10) } }'
    assert graphql_document(doc) == 'query Q($id: ID!) { user(id: $id, name: "<string>", n: 0, tag: "<string>") { field2 orders(first: 0) } }'


def test_browser_noise_headers_are_dropped():
    headers = {"Accept-Language": "fr", "sec-fetch-mode": "cors", "Access-Control-Allow-Origin": "*", "X-Api-Version": "3", ":authority": "a"}
    out = observe([entry("GET", "https://a.example/x", headers=headers, body="{}")])
    assert out["observations"][0]["request_headers"] == {"x-api-version": "<VALUE>"}


def test_requests_with_the_same_route_and_status_merge_their_shapes():
    out = observe([entry("GET", "https://a.example/x?a=1", body='{"a": 1}'), entry("GET", "https://a.example/x?b=x", body='{"b": null}')])
    [only] = out["observations"]
    assert only["count"] == 2 and only["query"] == {"a": "integer", "b": "string"}
    assert only["response_body"] == {"type": "json", "schema": {"a": "integer", "b": "null"}}


def test_there_is_a_limit_on_observations(monkeypatch):
    monkeypatch.setattr(traffic, "MAX_OBSERVATIONS", 2)
    out = observe([entry("GET", f"https://a.example/r{i}", body="{}") for i in range(5)])
    assert len(out["observations"]) == 2 and out["left_out"] == {"over_limit": 3}
