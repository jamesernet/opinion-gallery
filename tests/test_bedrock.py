import json

import pytest
from conftest import write_contract

from opinion_gallery.contract import ContractError, load_contract
from opinion_gallery.llm import BedrockLLM, LLMError, complete_json


class Client:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def converse(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


def response(text='{"stories": []}', stop="end_turn"):
    return {"output": {"message": {"content": [{"reasoningContent": {}}, {"text": text}]}}, "stopReason": stop, "usage": {"inputTokens": 10, "outputTokens": 5}}


def test_bedrock_runs_the_same_json_validation_without_native_structured_output():
    client = Client(response())
    model = BedrockLLM("openai.gpt-oss-20b-1:0", "us-west-2", client=client)
    schema = {"type": "object", "required": ["stories"], "properties": {"stories": {"type": "array"}}}
    assert complete_json(model, "persona", "news", schema, max_tokens=12000) == {"stories": []}
    request = client.calls[0]
    assert request["system"] == [{"text": "persona"}]
    assert json.dumps(schema) in request["messages"][0]["content"][0]["text"]
    assert request["inferenceConfig"] == {"maxTokens": 12000}
    assert model.usage == [{"inputTokens": 10, "outputTokens": 5}]


@pytest.mark.parametrize("stop", ["max_tokens", "guardrail_intervened", "content_filtered", "tool_use"])
def test_bedrock_incomplete_or_blocked_output_is_not_a_valid_answer(stop):
    model = BedrockLLM("model", "us-west-2", client=Client(response(stop=stop)))
    with pytest.raises(LLMError, match="incomplete or blocked"):
        model.complete("system", "user")


def test_bedrock_explicit_profile_and_region_reach_the_sdk(monkeypatch):
    import boto3

    seen = {}

    class Session:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        def client(self, name, **kwargs):
            seen["service"] = name
            return Client(response("ok"))

    monkeypatch.setattr(boto3, "Session", Session)
    assert BedrockLLM("model", "us-west-2", profile="org-only").complete("s", "u") == "ok"
    assert seen == {"profile_name": "org-only", "region_name": "us-west-2", "service": "bedrock-runtime"}


def test_no_session_is_built_from_ambient_credentials_off_aws_compute(monkeypatch):
    import boto3

    built = []
    monkeypatch.setattr(boto3, "Session", lambda **kwargs: built.append(kwargs) or pytest.fail("no session may be built"))
    monkeypatch.delenv("AWS_EXECUTION_ENV", raising=False)
    with pytest.raises(LLMError, match="provider.profile is empty"):
        BedrockLLM("model", "us-west-2", profile="")
    assert built == []


def test_aws_compute_may_use_its_task_role(monkeypatch):
    import boto3

    seen = {}

    class Session:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        def client(self, name, **kwargs):
            return Client(response("ok"))

    monkeypatch.setattr(boto3, "Session", Session)
    monkeypatch.setenv("AWS_EXECUTION_ENV", "AWS_Lambda_python3.12")
    assert BedrockLLM("model", "us-west-2", profile="").complete("s", "u") == "ok"
    assert seen["profile_name"] is None


def test_bench_cannot_reach_ambient_credentials_either(tmp_path, monkeypatch):
    import boto3
    from conftest import FIXTURES
    from opinion_gallery import cli

    path = write_contract(tmp_path, overrides={"provider": {"kind": "bedrock", "model": "model", "region": "us-west-2", "profile": "", "api_key_env": ""}})
    monkeypatch.setattr(boto3, "Session", lambda **kwargs: pytest.fail("bench built a session from ambient credentials"))
    monkeypatch.delenv("AWS_EXECUTION_ENV", raising=False)
    with pytest.raises(SystemExit) as stopped:
        cli.main(["bench", "--contract", str(path), "--persona", "skeptic", "--stories", str(FIXTURES / "stories.json")])
    assert stopped.value.code != 0


@pytest.mark.parametrize("profile, env, refused", [
    ("", {}, True),
    ("  ", {}, True),
    ("", {"AWS_EXECUTION_ENV": ""}, True),
    ("", {"AWS_EXECUTION_ENV": "AWS_Lambda_python3.12"}, False),
    ("org-only", {}, False),
])
def test_bedrock_without_a_profile_is_refused_off_aws_compute(tmp_path, profile, env, refused):
    from opinion_gallery.run import preflight

    path = write_contract(tmp_path, overrides={"provider": {"kind": "bedrock", "model": "model", "region": "us-west-2", "profile": profile, "api_key_env": ""}})
    problems = preflight(load_contract(path), env)
    assert any("provider.profile is empty" in p for p in problems) is refused


def test_bedrock_contract_requires_region_and_needs_no_model_api_key(tmp_path):
    path = write_contract(tmp_path, overrides={"provider": {"kind": "bedrock", "model": "model", "region": "us-west-2", "profile": "org-only", "api_key_env": ""}})
    cfg = load_contract(path).config
    assert cfg.api_key({}) == "" and cfg.provider.profile == "org-only"
    import yaml

    raw = yaml.safe_load((path / "config.yml").read_text())
    raw["provider"]["region"] = ""
    (path / "config.yml").write_text(yaml.safe_dump(raw))
    with pytest.raises(ContractError, match="provider.region"):
        load_contract(path)


def test_a_blank_bedrock_region_is_listed_with_the_other_blanks(tmp_path, capsys):
    # `check` used to stop at the region alone, so the other blanks came one round later (#5).
    from opinion_gallery import cli

    path = write_contract(tmp_path, overrides={"provider": {"kind": "bedrock", "model": "<< model id >>", "region": "<< aws region >>", "profile": "org-only", "api_key_env": ""}})
    cfg = load_contract(path).config
    assert {"provider.model", "provider.region"} <= set(cfg.blanks())
    assert cli.main(["check", "--contract", str(path)]) == 2
    out = capsys.readouterr().out
    assert "blank: provider.region" in out and "blank: provider.model" in out
    assert "problem: provider.region is still a template blank" in out


class ValidationException(Exception):
    """Named as botocore names the error a model raises for a request it will not take."""


class RaisingClient:
    def __init__(self, message):
        self.message = message

    def converse(self, **kwargs):
        raise ValidationException(f"An error occurred (ValidationException) when calling the Converse operation: {self.message}")


def test_a_token_ceiling_above_the_models_limit_names_the_setting_to_lower():
    # Every call used to fail with the provider's text alone, and `check` still said ready (#11).
    model = BedrockLLM("amazon.nova-pro-v1:0", "us-west-2", client=RaisingClient("The maximum tokens you requested exceeds the model limit of 10000."))
    system = "<!-- opinion_gallery:task=triage persona=skeptic -->\npersona"
    with pytest.raises(LLMError) as e:
        model.complete(system, "user", max_tokens=12000)
    message = str(e.value)
    assert "ValidationException" in message and "model limit of 10000" in message
    assert "lower provider.max_tokens.triage (now 12000) in config.yml" in message


def test_another_validation_error_gets_no_token_hint():
    model = BedrockLLM("model", "us-west-2", client=RaisingClient("The provided model identifier is invalid."))
    with pytest.raises(LLMError) as e:
        model.complete("<!-- opinion_gallery:task=draft persona=skeptic -->", "user", max_tokens=12000)
    assert "max_tokens" not in str(e.value)


def test_the_merge_steps_hint_names_the_draft_ceiling_it_reads():
    # pipeline.merge is marked `merge` but reads provider.max_tokens.draft.
    model = BedrockLLM("model", "us-west-2", client=RaisingClient("The maximum tokens you requested exceeds the model limit of 10000."))
    with pytest.raises(LLMError, match=r"lower provider\.max_tokens\.draft \(now 12000\)"):
        model.complete("<!-- opinion_gallery:task=merge -->", "user", max_tokens=12000)
