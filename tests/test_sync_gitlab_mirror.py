"""Exercise the mirror's push and its pre-push hook against a real bare remote."""

import subprocess
import sys

import pytest

from scripts import sync_gitlab_mirror as sync


@pytest.mark.parametrize(
    "outcome", ["update", "create", "same-tip-race", "other-tip-race", "hook-refusal"]
)
def test_mirror_push(tmp_path, monkeypatch, outcome):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)

    def git(*args):
        return subprocess.run(
            ["git", *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-qb", "main")
    git("config", "user.name", "Mirror Test")
    git("config", "user.email", "mirror@example.invalid")
    for label in ["base", "competing", "desired"]:
        git("commit", "--allow-empty", "-qm", label)
    base, competing, desired = (git("rev-parse", rev) for rev in ("HEAD~~", "HEAD~", "HEAD"))
    remote = tmp_path / "mirror.git"
    git("clone", "-q", "--bare", ".", str(remote))
    git("remote", "add", sync.REMOTE, str(remote))
    git("--git-dir", str(remote), "update-ref", "refs/heads/main", base)
    ref = "refs/heads/mirror/main"
    if outcome != "create":
        git("--git-dir", str(remote), "update-ref", ref, base)
    # A background fetch left a misleading tracking ref; never lease against it.
    git("update-ref", "refs/remotes/gitlab-mirror/mirror/main", competing)

    hook = tmp_path / ".git/hooks/pre-push"
    hook_body = ""
    if outcome in ("same-tip-race", "other-tip-race", "hook-refusal"):
        # Another writer installs its commit after receive-pack advertised base.
        winner = competing if outcome == "other-tip-race" else desired
        hook_body = f'git --git-dir="$2" update-ref {ref} {winner} || exit 1\n'
    if outcome == "hook-refusal":
        hook_body += 'echo "secret pre-check refused" >&2\nexit 1\n'
    hook.write_text("#!/bin/sh\ncat > hook-input\n" + hook_body)
    hook.chmod(0o755)

    calls = []
    run = subprocess.run

    def record(args, **kwargs):
        calls.append(args)
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", record)
    monkeypatch.setattr(sys, "argv", ["sync_gitlab_mirror.py"])
    monkeypatch.setattr(sync, "token", lambda: "fixture")
    # Only a proven update may reach the API. Make the fixture merge conditional
    # on the same source SHA GitLab's merge endpoint requires when supplied.
    mr_calls = []

    def api(tok, method, path, payload=None):
        mr_calls.append((method, path))
        if method == "GET" and "?state=opened" in path:
            return 200, [{"iid": 1}]
        if method == "GET" and path.endswith("/merge_requests/1"):
            return 200, {"detailed_merge_status": "mergeable"}
        assert method == "PUT" and path.endswith("/merge_requests/1/merge")
        assert payload == {"sha": desired}
        git("--git-dir", str(remote), "update-ref", "refs/heads/main", desired, base)
        return 200, {"iid": 1}

    monkeypatch.setattr(sync, "api", api)
    if outcome in ("other-tip-race", "hook-refusal"):
        with pytest.raises(SystemExit) as error:
            sync.main()
        if outcome == "hook-refusal":
            assert "secret pre-check refused" in str(error.value)
        assert not mr_calls
    else:
        assert sync.main() == 0
        assert len(mr_calls) == 3

    pushes = [i for i, cmd in enumerate(calls) if cmd[:2] == ["git", "push"]]
    assert len(pushes) == 1  # never retry over a changed tip
    i = pushes[0]
    expected = "" if outcome == "create" else base
    assert calls[i - 1][:2] == ["git", "ls-remote"] and calls[i - 1][-2:] == [sync.REMOTE, ref]
    assert f"--force-with-lease={ref}:{expected}" in calls[i]
    assert f"{desired}:{ref}" in calls[i]
    assert (tmp_path / "hook-input").read_text().split()[1:] == [
        desired,
        ref,
        expected or "0" * len(base),
    ]
    assert git("--git-dir", str(remote), "rev-parse", ref) == (
        competing if outcome == "other-tip-race" else desired
    )
