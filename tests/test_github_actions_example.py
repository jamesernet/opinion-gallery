"""The shipped GitHub Actions example keeps what a failed run paid for (#4).

`run` saves the state and any drafts, then exits non-zero when a feed or a step
failed (cli.py: 1, or 3 when some results were kept). On an ephemeral runner, a
commit step that is skipped after that exit loses both, and the next run pays
for the same calls again.
"""

from __future__ import annotations

import os
import re
import subprocess

import yaml

from conftest import ROOT

WORKFLOW = ROOT / "scheduling" / "github-actions.yml"


def _job() -> dict:
    (job,) = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"].values()
    return job


def _steps() -> dict[str, dict]:
    return {s["name"]: s for s in _job()["steps"] if "name" in s}


def test_the_commit_step_runs_after_a_failed_run_but_not_a_cancelled_one():
    commit = _steps()["Commit drafts and state"]
    assert commit.get("if") == "${{ !cancelled() }}"


def test_the_run_step_times_out_as_a_failure_so_the_commit_step_still_runs():
    # A job-level timeout cancels the job, and a cancelled job skips a step
    # guarded by !cancelled(). A step-level timeout is a failure.
    # GitHub's job limit is 360 minutes unless the job sets its own.
    run = _steps()["Run the gallery"]
    assert run["timeout-minutes"] < _job().get("timeout-minutes", 360)


def test_the_push_replays_the_commit_on_top_of_anything_merged_meanwhile():
    script = _steps()["Commit drafts and state"]["run"]
    lines = [line.strip() for line in script.splitlines()]
    assert "git pull --rebase" in lines
    assert lines.index("git pull --rebase") < lines.index("git push")


def test_a_run_with_a_dead_feed_exits_non_zero_after_saving_state_and_drafts(tmp_path, monkeypatch):
    # What the commit step relies on: the exit code comes after the save.
    import opinion_gallery.run as run_mod
    from conftest import FIXTURES, SOURCES, file_fetch, write_contract

    from opinion_gallery import cli

    dead = SOURCES[-1].url

    def fetch(url: str) -> bytes:
        if url == dead:
            raise OSError("connection reset")
        return file_fetch(url)

    monkeypatch.setattr(run_mod.feeds, "http_fetch", fetch)
    c = write_contract(tmp_path)
    code = cli.main(["run", "--contract", str(c), "--no-issues", "--date", "2026-11-03", "--fake-replies", str(FIXTURES / "fake_replies.json")])
    # The other feed was judged, so this is a partial run (#12); either code
    # fails the step, and the commit step runs after it.
    assert code == cli.EXIT_PARTIAL
    assert (tmp_path / "state.json").is_file()
    assert any((tmp_path / "drafts").rglob("*.md"))


def _bedrock_workflow() -> dict:
    # The example as a Bedrock user would have it: every "Bedrock only" comment
    # block uncommented (#2).
    out, block = [], False
    for line in WORKFLOW.read_text(encoding="utf-8").splitlines():
        body = line.lstrip()
        indent = line[: len(line) - len(body)]
        if body.startswith("# id-token: write"):
            out.append(indent + body[2:])
        elif body.startswith("# - uses: aws-actions/configure-aws-credentials@"):
            block = True
            out.append(indent + body[2:])
        elif block and body.startswith("#   "):
            out.append(indent + body[2:])
        else:
            block = False
            out.append(line)
    return yaml.safe_load("\n".join(out))


def test_the_commented_bedrock_sign_in_parses_and_comes_before_the_run():
    workflow = _bedrock_workflow()
    assert workflow["permissions"]["id-token"] == "write"
    (job,) = workflow["jobs"].values()
    uses = [s.get("uses", "") for s in job["steps"]]
    (i,) = [n for n, u in enumerate(uses) if u.startswith("aws-actions/configure-aws-credentials@")]
    assert re.fullmatch(r"aws-actions/configure-aws-credentials@[0-9a-f]{40}", uses[i])
    names = [s.get("name") for s in job["steps"]]
    assert i < names.index("Run the gallery")
    # The profile the gallery's preflight insists on off AWS compute.
    assert job["steps"][i]["with"]["aws-profile"].strip()


def test_the_run_step_prints_the_gallery_output_with_workflow_commands_off(tmp_path):
    # Model text in the report must reach the log as text, not as a command (#23).
    # Run the step's own script with a stand-in uv that prints such a line.
    fake = tmp_path / "bin" / "uv"
    fake.parent.mkdir()
    fake.write_text('#!/bin/sh\necho "  ::add-mask::a persona reason"\nexit 3\n')
    fake.chmod(0o755)
    # The contract path is a placeholder to fill in; as shipped the shell reads <org> as a redirect.
    script = _steps()["Run the gallery"]["run"].replace("contracts/<org>", "contracts/example")
    env = {**os.environ, "PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}"}
    done = subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True)
    lines = done.stdout.splitlines()
    start = re.fullmatch(r"::stop-commands::([0-9a-f]{32})", lines[0])
    assert start, lines
    assert lines[1:] == ["  ::add-mask::a persona reason", f"::{start.group(1)}::"]
    # The gallery's exit code still decides the step.
    assert done.returncode == 3
