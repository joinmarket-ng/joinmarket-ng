#!/usr/bin/env bash
# Fast-forward a pull request's base branch to the exact commit a maintainer named.
#
# The comment event does not say which commit was reviewed, and the pull request
# head can move before this runs. Only the commit in the comment is ever pushed.
set -euo pipefail

: "${COMMENT_BODY:?}" "${COMMENTER:?}" "${PR_NUMBER:?}" "${GITHUB_REPOSITORY:?}"

reply() {
    gh api --silent "repos/${GITHUB_REPOSITORY}/issues/${PR_NUMBER}/comments" -f body="$1"
}

refuse() {
    echo "Refused: $1" >&2
    reply "Not merged: $1"
    exit 1
}

permission=$(gh api "repos/${GITHUB_REPOSITORY}/collaborators/${COMMENTER}/permission" --jq .permission)
case "$permission" in
    admin | write) ;;
    *)
        echo "Ignored: ${COMMENTER} cannot push to this repository" >&2
        exit 1
        ;;
esac

read -r -d '' -a words <<<"${COMMENT_BODY//$'\r'/ }" || true
if [[ ${#words[@]} -ne 2 || ${words[0]} != /fast-forward || ! ${words[1]} =~ ^[0-9a-f]{40}$ ]]; then
    refuse "comment \`/fast-forward <commit>\` and nothing else, with the full 40-character hash of the commit you reviewed."
fi
commit=${words[1]}

IFS=$'\t' read -r state head base < <(
    gh api "repos/${GITHUB_REPOSITORY}/pulls/${PR_NUMBER}" --jq '[.state, .head.sha, .base.ref] | @tsv'
)
[[ $state == open ]] || refuse "the pull request is not open."
[[ $head == "$commit" ]] || refuse "\`${commit}\` is not the current head of this pull request. Review the new commits first."

git fetch --quiet origin "$commit" "+refs/heads/${base}:refs/remotes/origin/${base}"
git merge-base --is-ancestor "refs/remotes/origin/${base}" "$commit" ||
    refuse "\`${base}\` has commits that are not in \`${commit}\`. Rebase the pull request."

git push origin "${commit}:refs/heads/${base}" || refuse "the push to \`${base}\` failed. See the workflow log."
reply "Fast-forwarded \`${base}\` to \`${commit}\`."
