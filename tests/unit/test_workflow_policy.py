"""Policy checks on the GitHub Actions workflows."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

WORKFLOWS = sorted((Path(__file__).resolve().parents[2] / ".github" / "workflows").glob("*.yml"))

# Expressions an outside contributor (or a dispatch caller) controls. They must
# reach a shell through `env:`, never be spliced into a `run:` script.
_UNTRUSTED = re.compile(
    r"\$\{\{\s*(inputs\.|github\.event\.|github\.head_ref|github\.ref_name|steps\.[^}]*outputs)"
)


def _run_blocks(text: str) -> list[str]:
    """Return the body of every `run:` step (inline or block scalar)."""
    blocks: list[str] = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^(\s*)(?:- )?run:\s*(.*)$", line)
        if not m:
            continue
        indent, rest = len(m.group(1)), m.group(2)
        if rest and rest[0] not in "|>":
            blocks.append(rest)
            continue
        body = []
        for nxt in lines[i + 1 :]:
            if nxt.strip() and len(nxt) - len(nxt.lstrip()) <= indent:
                break
            body.append(nxt)
        blocks.append("\n".join(body))
    return blocks


def test_workflows_found() -> None:
    assert len(WORKFLOWS) >= 5


@pytest.mark.parametrize("wf", WORKFLOWS, ids=lambda p: p.name)
def test_actions_pinned_to_commit_sha(wf: Path) -> None:
    for ref in re.findall(r"^\s*(?:- )?uses:\s*(\S+)", wf.read_text(), flags=re.MULTILINE):
        if ref.startswith("./"):
            continue
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref), f"{wf.name}: {ref}"


@pytest.mark.parametrize("wf", WORKFLOWS, ids=lambda p: p.name)
def test_top_level_permissions_are_read_only(wf: Path) -> None:
    text = wf.read_text()
    m = re.search(r"^permissions:\s*\n((?:[ ]+.*\n)+)", text, flags=re.MULTILINE)
    assert m, f"{wf.name}: missing top-level permissions block"
    assert "write" not in m.group(1), f"{wf.name}: top-level permissions grant write"


@pytest.mark.parametrize("wf", WORKFLOWS, ids=lambda p: p.name)
def test_no_untrusted_expressions_in_run_scripts(wf: Path) -> None:
    for body in _run_blocks(wf.read_text()):
        assert not _UNTRUSTED.search(body), f"{wf.name}: untrusted expression in run: {body!r}"


@pytest.mark.parametrize("wf", WORKFLOWS, ids=lambda p: p.name)
def test_no_pull_request_target(wf: Path) -> None:
    assert not re.search(r"^\s*pull_request_target\s*:", wf.read_text(), flags=re.MULTILINE)


def test_release_tag_input_is_validated_before_use() -> None:
    text = next(p for p in WORKFLOWS if p.name == "release.yml").read_text()
    validate = text.index("Validate tag")
    assert validate < text.index("actions/checkout")
    assert "RELEASE_TAG: ${{ inputs.tag }}" in text
    assert "--current --strip header" in text


def test_docker_sbom_release_preserves_prerelease_flags() -> None:
    text = next(p for p in WORKFLOWS if p.name == "docker.yml").read_text()
    assert "prerelease: ${{ contains(github.ref, '-rc.') }}" in text
    assert "make_latest: ${{ contains(github.ref, '-rc.') && 'false' || 'true' }}" in text


def test_tree_scan_fails_closed_on_invalid_path_regex() -> None:
    import os
    import subprocess

    repo = Path(__file__).resolve().parents[2]
    script = repo / ".github" / "scripts" / "tree-scan.sh"
    env = os.environ.copy()
    env.update(
        {
            "LEAK_WORD_TERMS": "nevermatchword_xyz",
            "LEAK_PHRASE_TERMS": "nevermatchphrase_xyz",
            "LEAK_NAME_TERMS": "nevermatchname_xyz",
            "LEAK_PII_TERMS": "nevermatchpii_xyz",
            "LEAK_PATH_TERMS": "[invalid-unclosed-regex",
            "LEAK_EXCLUDE_PATHS": "",
        }
    )
    proc = subprocess.run(  # noqa: S603
        ["/bin/bash", str(script)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 3


def test_tree_scan_pii_stage_and_invalid_pii_terms_fail_closed(tmp_path: Path) -> None:
    import os
    import shutil
    import subprocess

    bash_bin = shutil.which("bash") or "/bin/bash"
    ver_proc = subprocess.run(  # noqa: S603
        [bash_bin, "-c", "echo ${BASH_VERSINFO[0]}"],
        capture_output=True,
        text=True,
        check=True,
    )
    if int(ver_proc.stdout.strip() or "0") < 4:  # noqa: PLR2004
        pytest.skip("tree-scan.sh requires bash >= 4.3 namerefs")

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["/usr/bin/git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["/usr/bin/git", "config", "user.email", "test@example.com"], cwd=repo, check=True
    )
    subprocess.run(["/usr/bin/git", "config", "user.name", "Test"], cwd=repo, check=True)
    synthetic_email = ".".join(["jane" + "@" + "acme-logistics", "org"])
    (repo / "notes.txt").write_text(
        f"real: {synthetic_email} fixture: user@example.com\n", encoding="utf-8"
    )
    subprocess.run(["/usr/bin/git", "add", "notes.txt"], cwd=repo, check=True)
    subprocess.run(["/usr/bin/git", "commit", "-m", "init"], cwd=repo, check=True)

    script = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "tree-scan.sh"
    base_env = os.environ.copy()
    base_env.update(
        {
            "LEAK_WORD_TERMS": "nevermatchword_xyz",
            "LEAK_PHRASE_TERMS": "nevermatchphrase_xyz",
            "LEAK_NAME_TERMS": "nevermatchname_xyz",
            "LEAK_PII_TERMS": r"[a-z]+@[a-z-]+\.[a-z]+",
            "LEAK_PATH_TERMS": "nevermatchpath_xyz",
            "LEAK_EXCLUDE_PATHS": "",
        }
    )
    hit = subprocess.run(  # noqa: S603
        [bash_bin, str(script)], cwd=repo, env=base_env, capture_output=True, text=True
    )
    assert hit.returncode == 1

    bad_env = dict(base_env, LEAK_PII_TERMS="[invalid-pii-regex")
    fail_closed = subprocess.run(  # noqa: S603
        [bash_bin, str(script)], cwd=repo, env=bad_env, capture_output=True, text=True
    )
    assert fail_closed.returncode == 3
