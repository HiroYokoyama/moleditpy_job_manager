"""Manual workflow input must stay data, even when it resembles shell code."""

import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


#: A run step in either spelling: ``run: ...`` or ``- run: ...``.
RUN_KEY = re.compile(r"^(?P<lead>\s*(?:-\s+)?)run:\s*(?P<value>.*?)\s*$")
#: A ${{ }} expression that reads something a dispatcher or an event chose.
UNTRUSTED = re.compile(r"\$\{\{[^}]*?\b(?:inputs\.|github\.event\.)")


def run_blocks(path):
    """Every run step's script, whatever YAML form it is written in."""
    lines = path.read_text(encoding="utf-8").splitlines()
    for index, line in enumerate(lines):
        match = RUN_KEY.match(line)
        if not match:
            continue
        value = match.group("value")
        if not value or value[0] not in "|>":
            yield value.strip("'\"")
            continue
        key_column = len(match.group("lead"))
        block = []
        indent = None
        for following in lines[index + 1 :]:
            if not following.strip():
                block.append("")
                continue
            depth = len(following) - len(following.lstrip())
            if depth <= key_column:
                break
            if indent is None:
                indent = depth
            block.append(following[indent:])
        yield "\n".join(block).rstrip("\n")


def test_every_spelling_of_a_run_step_is_read(tmp_path):
    workflow = tmp_path / "w.yml"
    workflow.write_text(
        "steps:\n"
        "  - run: echo one\n"
        "  - name: two\n"
        "    run: |\n"
        "      echo two\n"
        "      echo still two\n"
        "  - run: >-\n"
        "      echo three\n"
        "  - name: four\n"
        "    run: 'echo four'\n",
        encoding="utf-8",
    )
    assert list(run_blocks(workflow)) == [
        "echo one",
        "echo two\necho still two",
        "echo three",
        "echo four",
    ]


@pytest.mark.parametrize(
    "script",
    [
        "echo ${{ inputs.version }}",
        "echo ${{ github.event.inputs.version }}",
        "echo ${{ github.event.release.tag_name }}",
        "echo ${{ github.event.pull_request.title }}",
    ],
)
def test_the_untrusted_pattern_catches_each_context(script):
    assert UNTRUSTED.search(script)


def test_trusted_expressions_are_not_caught():
    assert not UNTRUSTED.search('echo "${{ github.event_name }} ${{ github.ref }}"')


def test_untrusted_workflow_inputs_are_not_inserted_in_shell_code():
    for workflow in (ROOT / ".github/workflows").glob("*.yml"):
        for block in run_blocks(workflow):
            assert not UNTRUSTED.search(block), f"{workflow.name}: {block}"


@pytest.mark.parametrize("value", ["1.2.3", "1.2.$(touch injected-marker)", "1.2.3\nINJECTED=yes"])
def test_release_version_is_strict_data(tmp_path, value):
    bash = shutil.which("bash")
    if os.name == "nt":
        bash = r"C:\Program Files\Git\bin\bash.exe"
    if not bash or not Path(bash).exists():
        pytest.skip("bash unavailable")
    # The step that checks the version, wherever it sits in the file.
    [block] = [
        block
        for block in run_blocks(ROOT / ".github/workflows/release.yml")
        if "INPUT_VERSION" in block and "invalid release version" in block
    ]
    env = {
        **os.environ,
        "EVENT_NAME": "workflow_dispatch",
        "INPUT_VERSION": value,
        "GITHUB_ENV": (tmp_path / "environment").as_posix(),
    }
    result = subprocess.run(
        [bash, "-c", block], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=5
    )
    assert result.returncode == (0 if value == "1.2.3" else 1)
    assert not (tmp_path / "injected-marker").exists()
    if result.returncode == 0:
        assert (tmp_path / "environment").read_text().strip() == "VERSION=1.2.3"
