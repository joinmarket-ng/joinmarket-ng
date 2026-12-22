"""The /fast-forward comment may only merge the commit the maintainer named."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / ".github" / "scripts" / "fast-forward.sh"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "fast-forward-merge.yaml"

# Answers like the GitHub API, including a head that moves right after it is read.
FAKE_GH = """#!/usr/bin/env bash
case "$*" in
    *collaborators/*) echo "$FAKE_PERMISSION" ;;
    */pulls/*)
        printf 'open\\t%s\\tmain\\n' "$(git -C "$ORIGIN" rev-parse refs/pull/7/head)"
        if [[ -n "${MOVE_HEAD_TO:-}" ]]; then
            git -C "$ORIGIN" update-ref refs/pull/7/head "$MOVE_HEAD_TO"
        fi
        ;;
    */comments*) echo "$*" >>"$REPLIES" ;;
esac
"""


class Repo:
    def __init__(self, tmp_path: Path) -> None:
        self.origin = tmp_path / "origin.git"
        self.clone = tmp_path / "clone"
        self.replies = tmp_path / "replies"
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        (self.bin / "gh").write_text(FAKE_GH)
        (self.bin / "gh").chmod(0o755)
        self.git(tmp_path, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git(tmp_path, "clone", "-q", str(self.origin), str(self.clone))
        self.base = self.commit("base")
        self.git(self.clone, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.reviewed = self.commit("reviewed")
        self.unreviewed = self.commit("unreviewed")
        self.git(self.clone, "push", "-q", "origin", "HEAD:refs/heads/fork")
        self.set_head(self.reviewed)

    def git(self, cwd: Path, *args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        command = ["git", *identity, "-c", "commit.gpgsign=false", *args]
        result = subprocess.run(
            command, cwd=cwd, check=True, capture_output=True, text=True
        )
        return result.stdout.strip()

    def commit(self, message: str) -> str:
        self.git(self.clone, "commit", "-q", "--allow-empty", "-m", message)
        return self.git(self.clone, "rev-parse", "HEAD")

    def set_head(self, commit: str) -> None:
        self.git(self.origin, "update-ref", "refs/pull/7/head", commit)

    @property
    def main(self) -> str:
        return self.git(self.origin, "rev-parse", "main")

    def comment(
        self, body: str, permission: str = "write", move_head_to: str = ""
    ) -> bool:
        env = os.environ | {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "COMMENT_BODY": body,
            "COMMENTER": "someone",
            "PR_NUMBER": "7",
            "GITHUB_REPOSITORY": "o/r",
            "FAKE_PERMISSION": permission,
            "MOVE_HEAD_TO": move_head_to,
            "ORIGIN": str(self.origin),
            "REPLIES": str(self.replies),
        }
        result = subprocess.run(
            [str(SCRIPT)], cwd=self.clone, env=env, capture_output=True
        )
        return result.returncode == 0


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


@pytest.mark.parametrize("ending", ["", "\r\n"])
def test_merges_the_named_commit(repo: Repo, ending: str) -> None:
    assert repo.comment(f"/fast-forward {repo.reviewed}{ending}")
    assert repo.main == repo.reviewed


def test_refuses_when_the_head_moved_after_review(repo: Repo) -> None:
    repo.set_head(repo.unreviewed)
    assert not repo.comment(f"/fast-forward {repo.reviewed}")
    assert repo.main == repo.base


def test_head_moving_during_the_job_does_not_change_what_is_merged(repo: Repo) -> None:
    assert repo.comment(f"/fast-forward {repo.reviewed}", move_head_to=repo.unreviewed)
    assert repo.main == repo.reviewed


@pytest.mark.parametrize(
    "body",
    [
        "/fast-forward",
        "/fast-forward {short}",
        "/fast-forward {commit} after you fix the tests",
        "/fast-forwarded {commit}",
    ],
)
def test_refuses_anything_but_one_full_commit(repo: Repo, body: str) -> None:
    assert not repo.comment(body.format(commit=repo.reviewed, short=repo.reviewed[:12]))
    assert repo.main == repo.base
    assert "Not merged" in repo.replies.read_text()


def test_ignores_people_who_cannot_push(repo: Repo) -> None:
    assert not repo.comment(f"/fast-forward {repo.reviewed}", permission="read")
    assert repo.main == repo.base
    assert not repo.replies.exists()


def test_refuses_a_diverged_branch(repo: Repo) -> None:
    repo.git(repo.clone, "checkout", "-q", repo.base)
    other = repo.commit("other")
    repo.git(repo.clone, "push", "-q", "origin", f"{other}:refs/heads/main")
    assert not repo.comment(f"/fast-forward {repo.reviewed}")
    assert repo.main == other


def test_edited_comments_do_not_merge() -> None:
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    assert workflow["on"] == {"issue_comment": {"types": ["created"]}}
