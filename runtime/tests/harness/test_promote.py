# SPDX-License-Identifier: Apache-2.0
import pytest
import yaml

from ach_runtime.__main__ import main
from ach_runtime.promote import PromoteError, deploy_skeleton, promote

AGENT = """\
ach: {profile: dev, environment: agent-finops}
model: {name: smart, api: anthropic, thinking: {enabled: true, effort: high}}
mcpServers:
  - name: extra
    url: https://mcp.example/mcp
    headers: {Authorization: {env: EXTRA_TOKEN}, X-Tag: {value: lit}}
engine: {denyTools: [question]}
filter: {include: {tools: [extra.read]}, exclude: {tools: [bash]}}
prompt: {system: {type: file, file: AGENTS.md}, compose: append}
limits: {maxSteps: 400}
"""

DEPLOY = """\
metadata: {namespace: achagents}
secretName: agent-finops
spec:
  profileRef: {name: default}
  ach:
    baseUrl: https://hub.example
    keyFrom: {tokenExchange: {identity: svc}}
  channels: [{name: chat, type: a2a}]
"""


def _files(tmp_path, agent=AGENT, deploy=DEPLOY):
    (tmp_path / "agent.yaml").write_text(agent)
    (tmp_path / "deploy.yaml").write_text(deploy)
    (tmp_path / "AGENTS.md").write_text("You are FinOps.\nBe brief.\n")
    return tmp_path / "agent.yaml", tmp_path / "deploy.yaml"


def test_promote_copies_the_manifest_and_merges_deploy(tmp_path) -> None:
    config, deploy = _files(tmp_path)
    cr = yaml.safe_load(promote(config, deploy, name="finops"))
    assert cr == {
        "apiVersion": "ach-agent.ackstorm.ai/v1alpha1",
        "kind": "Agent",
        "metadata": {"name": "finops", "namespace": "achagents"},
        "spec": {
            "capabilityServer": "ach",
            "ach": {
                "environment": "agent-finops",
                "model": {"name": "smart", "api": "anthropic", "thinking": {"enabled": True, "effort": "high"}},
                "mcpServers": [{
                    "name": "extra", "url": "https://mcp.example/mcp",
                    "headers": {
                        "Authorization": {"secretKeyRef": {"name": "agent-finops", "key": "EXTRA_TOKEN"}},
                        "X-Tag": {"value": "lit"},
                    },
                }],
                "baseUrl": "https://hub.example",
                "keyFrom": {"tokenExchange": {"identity": "svc"}},
            },
            "engine": {"denyTools": ["question"]},
            "filter": {"include": {"tools": ["extra.read"]}, "exclude": {"tools": ["bash"]}},
            "prompt": {"system": {"type": "text", "text": "You are FinOps.\nBe brief.\n"}, "compose": "append"},
            "limits": {"maxSteps": 400},
            "profileRef": {"name": "default"},
            "channels": [{"name": "chat", "type": "a2a"}],
        },
    }


def test_promote_omits_what_agent_yaml_does_not_set(tmp_path) -> None:
    config, deploy = _files(tmp_path, agent="ach: {environment: e}\nmodel: {name: m}\n")
    spec = yaml.safe_load(promote(config, deploy, name="finops"))["spec"]
    assert spec["ach"]["model"] == {"name": "m"}
    assert not {"engine", "filter", "prompt", "limits"} & set(spec)


def test_promote_keeps_an_ach_prompt(tmp_path) -> None:
    config, deploy = _files(tmp_path, agent=AGENT.replace("{type: file, file: AGENTS.md}", "{type: ach, ach: finops, achFile: main.md}"))
    spec = yaml.safe_load(promote(config, deploy, name="finops"))["spec"]
    assert spec["prompt"]["system"] == {"type": "ach", "ach": "finops", "achFile": "main.md"}


def test_promote_writes_a_multiline_prompt_as_a_block(tmp_path) -> None:
    config, deploy = _files(tmp_path)
    assert "text: |\n" in promote(config, deploy, name="finops")


def test_promote_is_byte_identical_for_identical_inputs(tmp_path) -> None:
    config, deploy = _files(tmp_path)
    assert promote(config, deploy, name="finops") == promote(config, deploy, name="finops")


def test_promote_never_reads_a_header_secret(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EXTRA_TOKEN", "s3cret-value")
    config, deploy = _files(tmp_path)
    assert "s3cret-value" not in promote(config, deploy, name="finops")


def test_promote_fails_on_a_field_set_in_both_files(tmp_path) -> None:
    config, deploy = _files(tmp_path, deploy=DEPLOY + "  limits: {maxSteps: 50}\n")
    with pytest.raises(PromoteError, match=r"spec\.limits\.maxSteps"):
        promote(config, deploy, name="finops")


def test_promote_merges_disjoint_fields_of_one_block(tmp_path) -> None:
    config, deploy = _files(tmp_path, deploy=DEPLOY + "  limits: {maxInvocationSeconds: 1800}\n")
    cr = yaml.safe_load(promote(config, deploy, name="finops"))
    assert cr["spec"]["limits"] == {"maxSteps": 400, "maxInvocationSeconds": 1800}


def test_promote_validates_like_run(tmp_path) -> None:
    agent = AGENT.replace("thinking: {enabled: true, effort: high}", "thinking: {effort: high}")
    config, deploy = _files(tmp_path, agent=agent)
    with pytest.raises(PromoteError, match="thinking"):
        promote(config, deploy, name="finops")


def test_promote_puts_a_standalone_manifest_under_spec_standalone(tmp_path) -> None:
    agent = """\
model:
  name: m
  api: openai
  baseUrl: https://m.example/v1
  headers: {Authorization: {env: MODEL_KEY}}
mcpServers:
  - name: extra
    url: https://mcp.example/mcp
    headers: {Authorization: {env: EXTRA_TOKEN}}
skills:
  - name: toolkit
    type: github
    repo: acme/skills
    headers: {Authorization: {env: SKILLS_TOKEN}}
  - {name: draft, type: dir, path: ./skills/draft}      # local only: never promoted
"""
    deploy = "secretName: agent-x\nspec: {profileRef: {name: default}}\n"
    config, deploy_file = _files(tmp_path, agent=agent, deploy=deploy)
    spec = yaml.safe_load(promote(config, deploy_file, name="x"))["spec"]
    assert spec == {
        "capabilityServer": "standalone",
        "standalone": {
            "model": {
                "name": "m", "api": "openai", "baseUrl": "https://m.example/v1",
                "headers": {"Authorization": {"secretKeyRef": {"name": "agent-x", "key": "MODEL_KEY"}}},
            },
            "mcpServers": [{
                "name": "extra", "url": "https://mcp.example/mcp",
                "headers": {"Authorization": {"secretKeyRef": {"name": "agent-x", "key": "EXTRA_TOKEN"}}},
            }],
            "skills": [{
                "name": "toolkit", "type": "github", "repo": "acme/skills",
                "headers": {"Authorization": {"secretKeyRef": {"name": "agent-x", "key": "SKILLS_TOKEN"}}},
            }],
        },
        "profileRef": {"name": "default"},
    }


def test_promote_needs_secret_name_for_an_env_header(tmp_path) -> None:
    config, deploy = _files(tmp_path, deploy=DEPLOY.replace("secretName: agent-finops\n", ""))
    with pytest.raises(PromoteError, match="secretName"):
        promote(config, deploy, name="finops")


def test_promote_rejects_unknown_deploy_keys(tmp_path) -> None:
    config, deploy = _files(tmp_path, deploy=DEPLOY + "channels: []\n")
    with pytest.raises(PromoteError, match="channels"):
        promote(config, deploy, name="finops")


def test_deploy_metadata_name_wins_over_the_default(tmp_path) -> None:
    config, deploy = _files(tmp_path, deploy=DEPLOY.replace("{namespace: achagents}", "{name: other, namespace: n}"))
    assert yaml.safe_load(promote(config, deploy, name="finops"))["metadata"] == {"name": "other", "namespace": "n"}


def test_cli_promote_prints_the_cr(tmp_path, capsys) -> None:
    config, deploy = _files(tmp_path)
    assert main(["promote", "--config", str(config), "--deploy", str(deploy), "--name", "finops"]) == 0
    assert yaml.safe_load(capsys.readouterr().out)["metadata"]["name"] == "finops"


def test_cli_promote_names_the_agent_after_its_directory(tmp_path, capsys) -> None:
    agent_dir = tmp_path / "billing"
    agent_dir.mkdir()
    config, deploy = _files(agent_dir)
    assert main(["promote", "--config", str(config), "--deploy", str(deploy)]) == 0
    assert yaml.safe_load(capsys.readouterr().out)["metadata"]["name"] == "billing"


def test_cli_promote_reports_errors_on_stderr(tmp_path, capsys) -> None:
    config, deploy = _files(tmp_path, agent="enviroment: typo\n")
    assert main(["promote", "--config", str(config), "--deploy", str(deploy)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "enviroment" in captured.err


def test_deploy_skeleton_promotes_once_its_placeholders_are_filled(tmp_path) -> None:
    config, deploy = _files(tmp_path)
    skeleton = deploy_skeleton(config, base_url="https://hub.example")
    deploy.write_text(skeleton)
    with pytest.raises(PromoteError, match="replace every CHANGE_ME"):
        promote(config, deploy, name="finops")
    deploy.write_text(skeleton.replace("CHANGE_ME", "filled"))
    cr = yaml.safe_load(promote(config, deploy, name="finops"))
    assert cr["metadata"] == {"name": "finops", "namespace": "ach-agent"}
    assert cr["spec"]["ach"]["baseUrl"] == "https://hub.example"
    assert cr["spec"]["ach"]["keyFrom"] == {"tokenExchange": {"identity": "filled"}}
    assert cr["spec"]["ach"]["mcpServers"][0]["headers"]["Authorization"]["secretKeyRef"]["name"] == "filled"
    assert cr["spec"]["channels"] == [{"name": "chat", "type": "openai", "openai": {"auth": {"secretRef": {"name": "filled", "key": "token"}}}}]


def test_deploy_skeleton_omits_what_the_manifest_does_not_need(tmp_path) -> None:
    config, _ = _files(tmp_path, agent="model: {name: m, baseUrl: https://m.example/v1}\n")
    raw = yaml.safe_load(deploy_skeleton(config))
    assert "secretName" not in raw and "ach" not in raw["spec"]


def test_cli_promote_init_prints_the_skeleton(tmp_path, capsys) -> None:
    config, _ = _files(tmp_path, agent="ach: {environment: e}\nmodel: {name: m}\n")
    assert main(["promote", "--config", str(config), "--init"]) == 0
    assert yaml.safe_load(capsys.readouterr().out)["spec"]["ach"]["baseUrl"] == "CHANGE_ME"


def test_promote_copies_lifecycle_hooks_and_leaves_run_start_to_the_channels(tmp_path) -> None:
    agent = AGENT + "hooks:\n  workspaceStart: {sandbox: {script: make deps}}\n  runStart: {sandbox: {script: cat, on: {0: skip}}}\n"
    config, deploy = _files(tmp_path, agent=agent)
    text = promote(config, deploy, name="finops")
    assert yaml.safe_load(text)["spec"]["hooks"] == {"workspaceStart": {"sandbox": {"script": "make deps"}}}
    assert "runStart" not in text


def test_deploy_skeleton_names_no_removed_channel_type(tmp_path) -> None:
    config, _ = _files(tmp_path)
    assert "webhook-script" not in deploy_skeleton(config)
