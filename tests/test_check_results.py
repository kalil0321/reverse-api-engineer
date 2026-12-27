"""What check shows and keeps when a client changes its answer."""

import json
import subprocess
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from reverse_api.cli import main
from tests.fake_secrets import fake_secret
from tests.test_check_command import RUN, client  # noqa: F401


@pytest.mark.parametrize("form", ["{}#comment", "`{}`", '"{}"'])
def test_every_env_reading_is_hidden_in_both_outputs(client, tmp_path, form):  # noqa: F811
    value = str(int(fake_secret("") + fake_secret(""), 16))[:18]
    (tmp_path / "scripts" / RUN / ".env").write_text("SITE_TOKEN=" + form.format(value))
    code, result = client([], stderr=f"access denied {value}")
    assert (code, result["status"]) == (1, "blocked") and value not in json.dumps(result)
    shown = CliRunner().invoke(main, ["check", RUN])
    assert shown.exit_code == 1 and "blocked" in shown.stdout and value not in shown.stdout


def test_an_error_keeps_no_user_info_path_query_or_fragment(client):  # noqa: F811
    address = f"https://user:{fake_secret()}@a.example:8080/reset/{fake_secret()}?view=1#more"
    for result in (client({"error": f"HTTP 403 for {address}"}), client("", code=1, stderr=f"HTTP 403 for {address}")):
        assert result[1]["error"] == "HTTP 403 for https://a.example:8080"


def test_an_unreadable_env_hides_even_ordinary_error_text(client, tmp_path):  # noqa: F811
    (tmp_path / "scripts" / RUN / ".env").mkdir()
    for code in (0, 1):
        result = client([], code=code, stderr="error: cannot parse this page")[1]
        assert result["status"] == "failed" and "parse this page" not in result["error"]


def test_env_credentials_in_field_names_are_never_saved_or_reported(client, tmp_path):  # noqa: F811
    name = "".join(chr(97 + int(c, 16)) for c in fake_secret(""))
    (tmp_path / "scripts" / RUN / ".env").write_text(f"SITE_TOKEN={name}\n")
    answer = {name: [{"sessionsById": {name: True}}], f"x{name}": 1}
    assert client(answer)[0] == client(answer)[0] == 0
    (past,) = (tmp_path / "checks" / RUN).glob("*.json")
    assert name not in past.read_text()
    entry = json.loads(past.read_text())
    entry["at"] = name
    entry["shape"].update(listed_in=name, fields={f"sessionsById.{name}": {"boolean": 1}})
    past.write_text(json.dumps(entry))
    code, result = client({name: [{"id": 1}]})
    assert code == 1 and result["findings"] and name not in json.dumps(result)
    assert name not in CliRunner().invoke(main, ["check", RUN]).stdout
    assert client(answer)[0] == 0 and name not in past.read_text()


def test_new_items_hide_synthetic_ids_keys_and_nested_values(client, tmp_path):  # noqa: F811
    key = fake_secret("") + fake_secret("")
    number = int(fake_secret(""), 16)
    short = fake_secret("z")[:5]
    text = "é" + fake_secret()
    env = tmp_path / "scripts" / RUN / ".env"
    env.write_bytes(f"SITE_KEY={key}\nOTHER_TOKEN={number}\nSITE_PASSWORD={short}\nSITE_SECRET={text}\n".encode())
    row = {"name": "job", "price": 1}
    client({"byId": {"one": row, "two": row}})
    values = [number, f"before {short} after", {key: text.encode().decode("cp1252")}, [text]]
    answer = {"byId": {"one": row, key: {**row, "more": values}}}
    code, result = client(answer)
    assert (code, result["added"], result["removed"]) == (0, 1, 1)
    assert result["new_items"][0]["name"] == "job"
    for value in (key, str(number), short, text, text.encode().decode("cp1252")):
        assert value not in json.dumps(result, ensure_ascii=False)
    assert client(answer)[1]["added"] == 0


@pytest.mark.parametrize(("status", "expected"), [(403, "blocked"), (502, "unreachable")])
def test_an_error_message_does_not_replace_the_status(client, status, expected):  # noqa: F811
    for answer in ({"error": {"status": status, "message": "try later"}}, {"error": "try later", "status": status}):
        code, result = client(answer)
        assert (code, result["status"]) == (1, expected)
    assert client({"error": {"message": "Unauthorized"}})[1]["status"] == "blocked"


@pytest.mark.parametrize("accept", [(), ("--accept",)])
def test_a_refusal_cannot_replace_a_success_with_the_same_fields(client, tmp_path, accept):  # noqa: F811
    client({"success": True, "message": "ok"})
    (past,) = (tmp_path / "checks" / RUN).glob("*.json")
    before = past.read_bytes()
    code, result = client({"success": False, "message": "Unauthorized"}, *accept)
    assert (code, result["status"]) == (1, "blocked") and past.read_bytes() == before


@pytest.mark.parametrize("accept", [(), ("--accept",)])
@pytest.mark.parametrize("error", [True, False])
def test_an_accepted_empty_list_does_not_excuse_an_error(client, tmp_path, accept, error):  # noqa: F811
    client({"data": []}, "--accept")
    (past,) = (tmp_path / "checks" / RUN).glob("*.json")
    before = past.read_bytes()
    answer = {"data": [], "error": "parser failed"} if error else {"data": []}
    code, result = client(answer, *accept, stderr="" if error else "error: parser failed")
    assert (code, result["status"]) == (1, "failed") and result["error"] and past.read_bytes() == before


@pytest.mark.parametrize("accept", [(), ("--accept",)])
def test_a_truncated_stream_keeps_the_last_complete_answer(client, tmp_path, accept):  # noqa: F811
    stream = "\n".join(json.dumps({"id": n}) for n in range(3))
    client(stream)
    (past,) = (tmp_path / "checks" / RUN).glob("*.json")
    before = past.read_bytes()
    for output in (stream[:-1], stream + " trailing", stream + '\n"partial', "no json"):
        code, result = client(output, *accept)
        assert (code, result["status"], result["error_kind"]) == (2, "failed", "misuse")
        assert past.read_bytes() == before


@pytest.mark.parametrize("key", ["data/jobs", "*", "a~1b"])
def test_a_first_version_list_key_is_literal_even_after_upgrade(client, tmp_path, key):  # noqa: F811
    rows = [{"id": 1}, {"id": 2}]
    client(rows)
    (past,) = (tmp_path / "checks" / RUN).glob("*.json")
    entry = json.loads(past.read_text())
    for field in ("version", "texts", "around"):
        del entry["shape"][field]
    entry["shape"]["listed_in"] = key
    past.write_text(json.dumps(entry))
    for _ in range(2):
        code, result = client({key: rows, "data": {"jobs": [{"id": 3}]}})
        assert (code, result["count"], result["added"], result["findings"]) == (0, 2, 0, [])


@pytest.mark.parametrize("seconds", ["inf", "nan", "-inf"])
def test_the_timeout_must_be_finite(seconds):
    with patch("reverse_api.cli.check._run_script_machine_payload") as run:
        result = CliRunner().invoke(main, ["check", RUN, "--timeout", seconds])
    assert result.exit_code == 2 and "--timeout" in result.output
    run.assert_not_called()


def test_installation_does_not_use_the_clients_time(client, tmp_path):  # noqa: F811
    (tmp_path / "scripts" / RUN / "requirements.txt").touch()
    with (
        patch("reverse_api.cli.run.SharedVenv.under") as venv,
        patch("reverse_api.cli.run.time") as clock,
        patch("reverse_api.system.processes.run_within", return_value=subprocess.CompletedProcess([], 0, b"[1]", b"")) as run,
    ):
        clock.monotonic.side_effect = lambda: 2 if venv.return_value.install.called else 0
        code, result = client([], "--timeout", "1")
    venv.return_value.install.assert_called_once()
    assert (code, result["status"]) == (0, "ok") and run.call_args.args[1] == 1


def test_a_secret_id_stays_distinct_without_being_shown(client, tmp_path):  # noqa: F811
    first, second = fake_secret(), fake_secret()
    (tmp_path / "scripts" / RUN / ".env").write_text(f"FIRST={first}\nSECOND={second}\n")
    client([{"id": first}])
    code, result = client([{"id": second, "ref": f"prefix-{first}"}])
    assert (code, result["added"], result["removed"]) == (0, 1, 1)
    assert result["new_items"] == [{"id": "***", "ref": "prefix-***"}]
    assert client([{"id": second, "ref": "x"}])[1]["added"] == 0


def test_errors_before_the_client_starts_are_clean_too(client, tmp_path):  # noqa: F811
    secret = fake_secret()
    (tmp_path / "scripts" / RUN / ".env").write_text(f"SITE_TOKEN={secret}")
    code, result = client([], "--file", f"{secret}.py")
    assert code == 2 and secret not in json.dumps(result)
    shown = CliRunner().invoke(main, ["check", f"https://a.example/reset/{secret}"])
    assert shown.exit_code == 2 and "a.example" in shown.output and secret not in shown.output


def test_the_settings_of_a_client_stay_readable_in_its_items(client, tmp_path):  # noqa: F811
    (tmp_path / "scripts" / RUN / ".env").write_text("PAGE_SIZE=20\nLANG=en\nCOUNTRY=France\nSITE_URL=https://a.example\n")
    client([{"id": 1, "city": "Lyon"}])
    item = {"id": 2026, "city": "Listening, France", "price": "20 EUR", "url": "https://a.example/jobs/20"}
    assert client([{"id": 1, "city": "Lyon"}, item])[1]["new_items"] == [item]
