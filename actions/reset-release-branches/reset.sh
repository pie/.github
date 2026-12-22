#!/usr/bin/env bash
# Runs after next-release is merged into the default branch (production or main).
set -euo pipefail
WAIT="${WAIT:-5}"
SUMMARY="${GITHUB_STEP_SUMMARY:-/dev/null}"
say() { echo "$1"; echo "- $1" >> "$SUMMARY"; }

# Prints the branch's commit, or nothing if there's no such branch. Any other error stops the run.
sha() {
  local out
  if out=$(gh api "repos/$REPO/git/ref/heads/$1" --jq .object.sha 2>&1); then echo "$out"
  elif [[ "$out" == *"HTTP 404"* ]]; then return 0
  else echo "$out" >&2; return 1; fi
}
create() { gh api -X POST "repos/$REPO/git/refs" -f ref="refs/heads/$1" -f sha="$2" > /dev/null; }

default=$(gh api "repos/$REPO" --jq .default_branch)

# Some repos push a version bump to the default branch after the merge. Start from that commit, not the merge.
if [[ -n "${WAIT_FOR:-}" ]]; then
  state=missing
  for ((i = 0; i < 60; i++)); do
    state=$(gh api "repos/$REPO/actions/workflows/$WAIT_FOR/runs?head_sha=$MERGE_SHA&per_page=1" \
      --jq 'if .workflow_runs[0] then (.workflow_runs[0] | if .status == "completed" then .conclusion else "running" end) else "missing" end')
    # A run can take a moment to appear, so allow a minute for that.
    [[ "$state" == running || ( "$state" == missing && $i -lt 6 ) ]] || break
    sleep "$((WAIT * 2))"
  done
  [[ "$state" == success ]] || say "$WAIT_FOR did not finish cleanly ($state): check that its version bump reached $default"
fi

# GitHub deletes next-release itself, a few seconds after the merge.
for _ in 1 2 3 4 5 6; do
  next=$(sha next-release)
  [[ -z "$next" ]] && break
  sleep "$WAIT"
done
if [[ -n "$next" ]]; then
  say "next-release is still there or has been recreated, so it was left as it is (${next:0:7})"
else
  # GitHub moves the open pull requests to the default branch after the delete. Let it finish first.
  sleep "$((WAIT * 3))"
  source=$(sha "$default")
  create next-release "$source"
  say "next-release recreated from $default (${source:0:7})"
fi

# Only pull requests that GitHub itself moved in this release. Hotfixes into the default branch stay put.
# shellcheck disable=SC2016 # GraphQL variables, not shell ones
query='query($owner:String!,$name:String!,$base:String!,$endCursor:String){repository(owner:$owner,name:$name){
  pullRequests(states:OPEN,baseRefName:$base,first:50,after:$endCursor){pageInfo{hasNextPage endCursor}
  nodes{number timelineItems(last:20,itemTypes:[AUTOMATIC_BASE_CHANGE_SUCCEEDED_EVENT]){nodes{
  ... on AutomaticBaseChangeSucceededEvent{createdAt oldBase newBase}}}}}}}'
moved=$(gh api graphql --paginate -f owner="${REPO%/*}" -f name="${REPO#*/}" -f base="$default" -f query="$query" |
  jq -r --arg since "$MERGED_AT" --arg base "$default" '.data.repository.pullRequests.nodes[]
    | select(any(.timelineItems.nodes[]; .oldBase=="next-release" and .newBase==$base and .createdAt>=$since)) | .number')
failed=0
for n in $moved; do
  if gh api -X PATCH "repos/$REPO/pulls/$n" -f base=next-release > /dev/null; then say "#$n pointed back at next-release"
  else say "#$n could not be pointed back at next-release: change its base by hand"; failed=1; fi
done

source=$(sha "$default")
review=$(sha review)
if [[ -z "$review" && -z "$DEPLOY" ]]; then
  say "There is no review branch, so nothing to reset"
elif [[ "$review" == "$source" ]]; then
  say "review already matches $default"
else
  if [[ -n "$review" ]]; then
    say "review was at $review (to get it back: git push origin $review:refs/heads/review --force)"
    gh api -X DELETE "repos/$REPO/git/refs/heads/review" > /dev/null
  fi
  # Never leave the repo without review because of one dropped request.
  for try in 1 2 3; do
    create review "$source" && break
    [[ $try == 3 ]] && { say "review could not be created: run this again"; exit 1; }
    sleep "$WAIT"
  done
  say "review recreated from $default (${source:0:7})"
fi

# Branches created by a workflow don't trigger other workflows, so start the deploy here. Do it even if review
# hadn't changed, so that running this again repairs a deploy that failed.
if [[ -n "$DEPLOY" ]]; then
  gh workflow run "$DEPLOY" --repo "$REPO" --ref review
  say "Started $DEPLOY on review"
fi
exit "$failed"
