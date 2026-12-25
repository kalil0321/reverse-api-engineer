"""What the user gives a run: a browser provider rae does not know, and a credential in the address or the prompt."""

import pytest

from reverse_api.engines.runner import run_engine
from reverse_api.privacy import run as privacy
from tests.fake_secrets import fake_secret
from tests.privacy.test_engines import DRIVERS, build


@pytest.mark.parametrize("sdk", DRIVERS)
@pytest.mark.parametrize("provider", ["playwright", "", None])
def test_an_unknown_provider_is_the_one_it_runs_as(tmp_path, sdk, provider):
    seen = []

    def look(eng):
        assert eng.agent_provider == "auto" and eng._browser_server().name == "playwright"
        text = "\n".join(eng._run_prompts())
        assert str(eng._shown_har) in text and str(eng.har_path) not in text
        seen.append(True)

    assert run_engine(build(sdk, tmp_path, look, mode="agent", agent_provider=provider)).failure is None and seen


@pytest.fixture(autouse=True)
def _default():
    yield
    privacy.choose(False)


def _run(tmp_path, monkeypatch, prompt, url, mode="agent"):
    said, briefs = [], []
    given = {"agent_provider": "auto", "start_url": url} if mode == "agent" else {}
    eng = build("claude", tmp_path, lambda eng: briefs.append("\n".join(eng._run_prompts())), mode=mode, **given)
    eng.prompt = prompt
    monkeypatch.setattr(eng.ui.console, "print", lambda *text, **_: said.append(" ".join(map(str, text))))
    return [w["code"] for w in run_engine(eng).notes.warnings], "\n".join(said), briefs[0]


@pytest.mark.parametrize(
    ("prompt", "url"),
    [
        ("the jobs", "https://a.example/jobs?access_token={}"),
        ("the jobs", "https://me:{}@a.example/"),
        ("the jobs, with the header Authorization: Bearer {}", "https://a.example"),
        ("the jobs, api_key={}", None),
        ("log in as me@a.example, password: {}", None),
        ("use the token {} for the jobs", None),
    ],
)
def test_a_credential_the_user_gives_is_kept_and_said(tmp_path, monkeypatch, prompt, url):
    secret = fake_secret("a7Q")
    codes, said, brief = _run(tmp_path, monkeypatch, prompt.format(secret), url and url.format(secret))
    assert "credentials_in_prompt" in codes and "credentials_shown" not in codes
    assert "the model sees" in said and secret not in said and secret in brief


def test_an_engineer_run_says_it_too(tmp_path, monkeypatch):
    assert "credentials_in_prompt" in _run(tmp_path, monkeypatch, f"the jobs, api_key={fake_secret('a7Q')}", None, "engineer")[0]


@pytest.mark.parametrize(
    ("prompt", "url"),
    [("the jobs with their id, and how the API token is made", "https://a.example/jobs?page=2&sort=date&category=12345678"), ("log in", None),
        ("the orders of customer 550e8400-e29b-41d4-a716-446655440000", None),
        ("the password is needed to log in, the token: see the page https://a.example/Docs1/Api2/Key3Token4Page5", None)],
)
def test_an_ordinary_prompt_says_nothing(tmp_path, monkeypatch, prompt, url):
    codes, said, _ = _run(tmp_path, monkeypatch, prompt, url)
    assert "credentials_in_prompt" not in codes and "the model sees" not in said


def test_nothing_is_said_when_they_are_shown(tmp_path, monkeypatch):
    privacy.choose(True)
    assert "credentials_in_prompt" not in _run(tmp_path, monkeypatch, f"the jobs, api_key={fake_secret('a7Q')}", None)[0]
