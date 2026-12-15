import hashlib
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from nebula import cli


@pytest.mark.parametrize(
    "message",
    [
        "feat(vm): create template",
        "fix: correct validation",
        "feat(api)!: change contract\n\nBREAKING CHANGE: new schema",
    ],
)
def test_valid_messages(message):
    cli.validate_message(message)


@pytest.mark.parametrize(
    "message", ["", "random change", "feat:", "feat(x): valid\n\nCo-authored-by: someone"]
)
def test_bad_messages(message):
    with pytest.raises(ValueError):
        cli.validate_message(message)


def test_merge_commits_skip_title_but_not_trailers():
    cli.validate_message("Merge branch 'main' into fix/x", merge=True)
    with pytest.raises(ValueError):
        cli.validate_message("Merge branch 'main'\n\nCo-authored-by: someone", merge=True)


def fake_git(responses):
    return lambda *args: responses[args[:2]]


def test_main_push_ignores_trailer_added_on_squash(monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    # A real git would return only the subject for %s; the trailer must not be requested.
    monkeypatch.setattr(
        cli,
        "git",
        lambda *args: "chore(release): v1.0.0" if args == ("log", "-1", "--format=%s") else None,
    )
    cli.metadata()


def test_branch_push_still_rejects_trailers(monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF_NAME", "fix/x")
    responses = {("show", "-s"): "a", ("log", "-1"): "fix: correct x\n\nCo-authored-by: someone"}
    monkeypatch.setattr(cli, "git", fake_git(responses))
    with pytest.raises(ValueError, match="Co-author"):
        cli.metadata()


def test_pull_request_accepts_update_branch_merges(tmp_path, monkeypatch):
    event = tmp_path / "event.json"
    event.write_text(
        '{"pull_request": {"title": "fix: correct x", "head": {"ref": "fix/x", "sha": "h"},'
        ' "base": {"sha": "b"}}}'
    )
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    log = "a b\x00Merge branch 'main' into fix/x\n\x00c\x00fix: correct x\n\x00"
    monkeypatch.setattr(cli, "git", fake_git({("log", "--format=%P%x00%B%x00"): log}))
    cli.metadata()
    bad = "a\x00Merge branch 'main' into fix/x\n\x00"
    monkeypatch.setattr(cli, "git", fake_git({("log", "--format=%P%x00%B%x00"): bad}))
    with pytest.raises(ValueError, match="Conventional"):
        cli.metadata()


@pytest.mark.parametrize("branch", ["codex/work", "feature/codex-work", "main", "work", "feature/"])
def test_bad_branches(branch):
    with pytest.raises(ValueError):
        cli.validate_branch(branch)


def test_protection_preserves_stronger_requirements():
    current = {
        "required_pull_request_reviews": {
            "required_approving_review_count": 2,
            "require_code_owner_reviews": True,
            "require_last_push_approval": True,
        },
        "required_status_checks": {"checks": [{"context": "application/test", "app_id": 77}]},
        "restrictions": {"users": [{"login": "owner"}], "teams": [], "apps": []},
        "lock_branch": {"enabled": True},
    }
    result = cli.protection(current, True)
    assert result["required_pull_request_reviews"]["required_approving_review_count"] == 2
    assert result["required_pull_request_reviews"]["require_last_push_approval"]
    assert result["required_pull_request_reviews"]["require_code_owner_reviews"]
    assert result["restrictions"]["users"] == ["owner"]
    assert result["lock_branch"]
    assert {x["context"] for x in result["required_status_checks"]["checks"]} == {
        "application/test",
        "nebula/checks",
    }


def repository(path):
    path.mkdir()
    subprocess.run(
        ["git", "init", "--initial-branch=main", str(path)], check=True, capture_output=True
    )
    for key, value in [
        ("user.name", "Fixture"),
        ("user.email", "fixture@example.invalid"),
        ("commit.gpgsign", "false"),
    ]:
        subprocess.run(["git", "-C", str(path), "config", key, value], check=True)
    return path


def commit(path, message):
    subprocess.run(["git", "-C", str(path), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "--allow-empty",
            "-m",
            message,
        ],
        check=True,
        capture_output=True,
    )


def test_staged_and_removed_secret_are_blocked(tmp_path, monkeypatch):
    repo = repository(tmp_path / "source")
    cfg = Path.cwd() / ".gitleaks.toml"
    shutil.copy2(cfg, repo / cfg.name)
    commit(repo, "chore(test): initialize fixture")
    (repo / "fixture.txt").write_text("NEBULA_" + "TEST_SECRET_" + "A" * 24)
    subprocess.run(["git", "-C", str(repo), "add", "fixture.txt"], check=True)
    monkeypatch.chdir(repo)
    with pytest.raises(subprocess.CalledProcessError):
        cli.secrets("staged")
    commit(repo, "feat(test): add synthetic fixture")
    (repo / "fixture.txt").unlink()
    commit(repo, "fix(test): remove synthetic fixture")
    subprocess.run(["git", "switch", "-c", "feature/fixture"], check=True, capture_output=True)
    with pytest.raises(subprocess.CalledProcessError):
        cli.secrets("outgoing")


def test_release_notes_and_bump_use_git_cliff(tmp_path, monkeypatch):
    repo = repository(tmp_path / "history")
    (repo / "nebula.toml").write_text('[project]\nrepository="Example/project"\n')
    commit(repo, "chore(repository): initialize")
    subprocess.run(["git", "-C", str(repo), "tag", "v0.1.0"], check=True)
    commit(repo, "feat(api): expose resource (#3)")
    commit(repo, "fix(api): validate owner (#4)")
    monkeypatch.chdir(repo)
    assert cli.next_version("auto") == "v0.2.0"
    notes = cli.cliff("--tag", "v0.2.0")
    assert "https://github.com/Example/project/pull/3" in notes
    assert "https://github.com/Example/project/pull/4" in notes
    assert notes.count("expose resource") == 1
    assert cli.cliff("--tag", "v0.2.0") == notes


def test_existing_tag_cannot_be_moved(tmp_path, monkeypatch):
    repo = repository(tmp_path / "publish")
    (repo / "nebula.toml").write_text('[project]\nrepository="Example/project"\n')
    (repo / "VERSION").write_text("0.1.0\n")
    commit(repo, "chore(repository): initialize")
    subprocess.run(["git", "-C", str(repo), "tag", "v0.1.0"], check=True)
    commit(repo, "chore(release): v0.1.0 (#1)")
    monkeypatch.chdir(repo)
    original = cli.run

    def run(*args, **kwargs):
        if args[:2] in [("git", "fetch"), ("git", "merge-base"), ("git", "push")]:
            return ""
        return original(*args, **kwargs)

    monkeypatch.setattr(cli, "run", run)
    with pytest.raises(ValueError, match="different commit"):
        cli.publish()


def test_template_copy_and_update_preserve_customizations(tmp_path, monkeypatch):
    from copier import run_copy

    root = Path.cwd()
    if not (root / "copier.yml").exists():
        pytest.skip("Template lifecycle is tested in the template source repository")
    source = tmp_path / "template"
    shutil.copytree(
        root,
        source,
        symlinks=True,
        ignore=shutil.ignore_patterns(
            ".git", ".venv", "bin", "__pycache__", "_build", ".pytest_cache", ".ruff_cache"
        ),
    )
    subprocess.run(
        ["git", "init", "--initial-branch=main", str(source)], check=True, capture_output=True
    )
    for key, value in [
        ("user.name", "Fixture"),
        ("user.email", "fixture@example.invalid"),
        ("commit.gpgsign", "false"),
    ]:
        subprocess.run(["git", "-C", str(source), "config", key, value], check=True)
    commit(source, "feat(template): foundation")
    subprocess.run(["git", "-C", str(source), "tag", "v0.1.0"], check=True)
    target = tmp_path / "consumer"
    answers = {
        "project_name": "Fixture",
        "repository": "Example/fixture",
        "documentation": "private",
        "author_name": "Fixture",
        "author_email": "fixture@example.invalid",
    }
    run_copy(str(source), target, data=answers, defaults=True, vcs_ref="v0.1.0")
    assert (target / "VERSION").read_text() == "0.0.0\n"
    assert not (target / ".nebula").is_symlink()
    assert (target / ".nebula/nebula/cli.py").exists()
    assert not (target / ".readthedocs.yaml").exists()
    subprocess.run(
        ["git", "init", "--initial-branch=main", str(target)], check=True, capture_output=True
    )
    for key, value in [
        ("user.name", "Fixture"),
        ("user.email", "fixture@example.invalid"),
        ("commit.gpgsign", "false"),
    ]:
        subprocess.run(["git", "-C", str(target), "config", key, value], check=True)
    commit(target, "chore(template): adopt")
    (target / "README.md").write_text("# Custom consumer\n")
    (target / "Makefile.project").write_text("custom:\n\t@true\n")
    config = target / "nebula.toml"
    config.write_text(config.read_text().replace("commands = []", 'commands = [["true"]]'))
    commit(target, "feat(project): customize consumer")
    guide = source / "docs/development.md"
    guide.write_text(guide.read_text() + "\nNew template behavior.\n")
    commit(source, "docs(template): add upgrade guidance")
    subprocess.run(["git", "-C", str(source), "tag", "v0.1.1"], check=True)
    monkeypatch.chdir(target)
    cli.template_update("v0.1.1")
    assert (target / "README.md").read_text() == "# Custom consumer\n"
    assert (target / "Makefile.project").exists()
    assert 'commands = [["true"]]' in config.read_text()
    assert "New template behavior" in (target / "docs/development.md").read_text()
    assert "v0.1.1" in (target / ".copier-answers.yml").read_text()


def test_policy_normalization_detects_missing_enforcement():
    policy = cli.protection(None, False)
    raw = {key: {"enabled": value} for key, value in policy.items() if isinstance(value, bool)}
    raw["enforce_admins"] = {"enabled": False}
    raw["required_pull_request_reviews"] = policy["required_pull_request_reviews"]
    assert cli.normalized_policy(raw)["enforce_admins"] is False
    assert cli.normalized_policy(raw) != policy


def test_publication_retry_does_not_duplicate_release(tmp_path, monkeypatch):
    repo = repository(tmp_path / "retry")
    (repo / "nebula.toml").write_text('[project]\nrepository="Example/project"\n')
    (repo / "VERSION").write_text("0.1.0\n")
    (repo / "docs").mkdir()
    (repo / "docs/CHANGELOG.md").write_text("# Changelog\n\n## v0.1.0\n\n- A change\n")
    commit(repo, "chore(release): v0.1.0 (#1)")
    subprocess.run(["git", "-C", str(repo), "tag", "v0.1.0"], check=True)
    monkeypatch.chdir(repo)
    original = cli.run
    releases = []

    def run(*args, **kwargs):
        if args[:2] in [("git", "fetch"), ("git", "merge-base"), ("git", "push")]:
            return ""
        return original(*args, **kwargs)

    def api(path, method="GET", data=None):
        if method == "POST":
            releases.append({**data, "html_url": "https://example.invalid/release"})
            return releases[-1]
        return releases

    monkeypatch.setattr(cli, "run", run)
    monkeypatch.setattr(cli, "api", api)
    cli.publish()
    cli.publish()
    assert len(releases) == 1


def test_invalid_notes_do_not_create_a_tag(tmp_path, monkeypatch):
    repo = repository(tmp_path / "invalid-notes")
    (repo / "nebula.toml").write_text('[project]\nrepository="Example/project"\n')
    (repo / "VERSION").write_text("0.1.0\n")
    (repo / "docs").mkdir()
    (repo / "docs/CHANGELOG.md").write_text("# Changelog\n")
    commit(repo, "chore(release): v0.1.0 (#1)")
    monkeypatch.chdir(repo)
    original = cli.run

    def run(*args, **kwargs):
        if args[:2] in [("git", "fetch"), ("git", "merge-base")]:
            return ""
        return original(*args, **kwargs)

    monkeypatch.setattr(cli, "run", run)
    with pytest.raises(ValueError, match="Changelog"):
        cli.publish()
    assert not cli.git("tag", "--list", "v0.1.0")


def test_changelog_refresh_after_release_preserves_main_and_retries(tmp_path, monkeypatch):
    repo = repository(tmp_path / "refresh")
    remote = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(remote)], check=True)
    (repo / "nebula.toml").write_text(
        '[project]\nrepository="Example/project"\n[git]\nauthor_name="Fixture"\nauthor_email="fixture@example.invalid"\n'
    )
    (repo / "docs").mkdir()
    target = repo / "docs/CHANGELOG.md"
    target.write_text("Original generated history\n")
    commit(repo, "feat(repository): initialize")
    subprocess.run(
        ["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "switch", "-c", "chore/changelog"], check=True, capture_output=True
    )
    target.write_text("Unreleased generated history\n")
    commit(repo, "chore(changelog): refresh accepted history")
    subprocess.run(
        ["git", "-C", str(repo), "push", "-u", "origin", "chore/changelog"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(repo), "switch", "main"], check=True, capture_output=True)
    target.write_text("Released generated history\n")
    (repo / "application.txt").write_text("Accepted main change\n")
    commit(repo, "chore(release): v0.1.0")
    subprocess.run(["git", "-C", str(repo), "push"], check=True, capture_output=True)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli, "cliff", lambda *args: "Complete generated history")
    monkeypatch.setattr(
        cli, "api", lambda path, *args: [{"number": 1, "html_url": "https://example.invalid/pr"}]
    )
    assert cli.prepare_pr("changelog") == 1
    assert target.read_text() == "Complete generated history\n"
    assert (repo / "application.txt").read_text() == "Accepted main change\n"
    first = cli.git("rev-parse", "HEAD")
    subprocess.run(["git", "switch", "main"], check=True, capture_output=True)
    assert cli.prepare_pr("changelog") == 1
    assert cli.git("rev-parse", "HEAD") == first


def test_outgoing_scan_covers_refs_other_than_head(tmp_path, monkeypatch):
    repo = repository(tmp_path / "refs")
    shutil.copy2(Path.cwd() / ".gitleaks.toml", repo / ".gitleaks.toml")
    commit(repo, "chore(test): initialize fixture")
    monkeypatch.chdir(repo)
    cli.git("switch", "-c", "feature/leaky")
    (repo / "fixture.txt").write_text("NEBULA_" + "TEST_SECRET_" + "A" * 24)
    commit(repo, "feat(test): add synthetic fixture")
    cli.git("switch", "-c", "feature/clean", "HEAD~1")
    with pytest.raises(subprocess.CalledProcessError):
        cli.secrets("outgoing")


def test_gitleaks_rejects_release_that_vouches_for_itself(tmp_path, monkeypatch):
    # A replaced release ships a matching checksum manifest; only the pinned digest catches it.
    fake = tmp_path / "gitleaks"
    fake.write_text(f"#!/bin/sh\necho {cli.GITLEAKS_VERSION}\n")
    fake.chmod(0o755)
    real_run = cli.run

    def download(*args, **kwargs):
        if args[0] != "curl":
            return real_run(*args, **kwargs)
        target, url = Path(args[-2]), args[-1]
        if url.endswith(".tar.gz"):
            with tarfile.open(target, "w:gz") as archive:
                archive.add(fake, "gitleaks")
        else:
            archive = next(target.parent.glob("*.tar.gz"))
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            target.write_text(f"{digest}  {archive.name}\n")
        return ""

    monkeypatch.setattr(cli, "TOOLS", tmp_path / "tools")
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(cli, "run", download)
    with pytest.raises(ValueError, match="checksum mismatch"):
        cli.gitleaks()
    assert not (tmp_path / "tools/bin/gitleaks").exists()


def test_message_hook_accepts_a_real_merge_but_not_trailers(tmp_path):
    repo = repository(tmp_path / "merge")
    commit(repo, "chore(test): initialize fixture")

    def g(*args, check=True):
        return subprocess.run(["git", "-C", str(repo), *args], check=check, capture_output=True)

    g("switch", "-c", "feature/side")
    (repo / "side.txt").write_text("side")
    commit(repo, "feat(test): add side")
    g("switch", "-c", "feature/work", "HEAD~1")
    (repo / "work.txt").write_text("work")
    commit(repo, "feat(test): add work")
    hook = repo / ".git/hooks/commit-msg"
    tooling = Path(cli.__file__).resolve().parents[1]
    hook.write_text(
        f'#!/bin/sh\nPYTHONPATH="{tooling}" "{sys.executable}" -m nebula message "$1"\n'
    )
    hook.chmod(0o755)
    trailer = "Merge side\n\nCo-authored-by: A <a@example.invalid>"
    assert g("merge", "feature/side", "-m", trailer, check=False).returncode != 0
    g("merge", "--abort")
    g("merge", "--no-edit", "feature/side")
    assert g("commit", "--allow-empty", "-m", "Merge by hand", check=False).returncode != 0


@pytest.mark.parametrize("is_template", [True, False])
def test_release_pins_readme_versions_only_in_a_template(tmp_path, monkeypatch, is_template):
    repo = repository(tmp_path / "pins")
    remote = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    (repo / "nebula.toml").write_text(
        '[project]\nrepository="Example/project"\n[git]\nauthor_name="Fixture"\nauthor_email="fixture@example.invalid"\n'
    )
    (repo / "docs").mkdir()
    (repo / "docs/CHANGELOG.md").write_text("old\n")
    readme = "copy --vcs-ref v0.1.0 x\nmake template-update REF=v0.0.9\nrequires tool v9.9.9\n"
    (repo / "README.md").write_text(readme)
    if is_template:
        (repo / "copier.yml").write_text("project_name:\n  type: str\n")
    commit(repo, "feat(repository): initialize")
    monkeypatch.chdir(repo)
    cli.git("remote", "add", "origin", str(remote))
    cli.git("push", "-u", "origin", "main")
    monkeypatch.setattr(cli, "cliff", lambda *args: "history")
    monkeypatch.setattr(cli, "next_version", lambda bump: "v0.2.0")
    monkeypatch.setattr(
        cli,
        "api",
        lambda path, *args: (
            [] if "state=open" in path else {"number": 1, "html_url": "https://example.invalid/pr"}
        ),
    )
    assert cli.prepare_pr("release") == 1
    expected = readme.replace("v0.1.0", "v0.2.0").replace("v0.0.9", "v0.2.0")
    assert cli.git("show", "HEAD:README.md") + "\n" == (expected if is_template else readme)
    assert not cli.git("status", "--porcelain")


@pytest.mark.parametrize("stale", [[{"number": 9}], []])
def test_release_closes_the_stale_changelog_pr_after_merging(monkeypatch, stale):
    commands = []

    def api(path, *args):
        if "state=open" in path:
            assert path.endswith("head=Example:chore/changelog")
            return stale
        if path.endswith("check-runs"):
            return {"check_runs": [{"name": name} for name in cli.CHECKS]}
        return {"head": {"sha": "abc"}}

    monkeypatch.setattr(cli, "prepare_pr", lambda *args: 1)
    monkeypatch.setattr(cli, "config", lambda: {"project": {"repository": "Example/project"}})
    monkeypatch.setattr(cli, "api", api)
    monkeypatch.setattr(cli, "run", lambda *args, **kwargs: commands.append(args))
    cli.release("release", "auto")
    closed = ("gh", "pr", "close", "9", "--repo", "Example/project", "--delete-branch")
    assert (closed in commands) == bool(stale)
    if stale:
        assert commands.index(closed) > [c[:3] for c in commands].index(("gh", "pr", "merge"))
