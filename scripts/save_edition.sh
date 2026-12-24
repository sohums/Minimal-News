#!/usr/bin/env bash
# Commit data/ to main as a single bot commit.
#
# If main ends in bot commits, they are replaced by one new commit; if it ends
# in anyone else's commit, a new bot commit goes on top. Only commits authored
# by the bot at the very end of main are ever rewritten.
# Needs the full history: amending in a shallow clone would drop the parents.
set -euo pipefail

BOT="minimal-news-bot"
git config user.name "$BOT"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"

if [ "$(git rev-parse --is-shallow-repository)" = "true" ]; then
  echo "refusing to run in a shallow clone (set fetch-depth: 0)" >&2
  exit 1
fi

git add data
if git diff --cached --quiet; then echo "nothing new"; exit 0; fi
git commit -qm "Edition $(date -u +%Y-%m-%dT%H:%MZ)"
edition=$(git rev-parse HEAD)
message=$(git log -1 --format=%B)

for attempt in 1 2 3; do
  git fetch -q origin +main:refs/remotes/origin/main
  tip=$(git rev-parse origin/main)

  # main may have moved during the build, so put the edition on its latest commit
  git reset -q --hard "$tip"
  if ! git cherry-pick "$edition" >/dev/null; then
    git cherry-pick --abort || git reset -q --hard "$tip"
    echo "another run already saved this edition; keeping theirs"
    exit 0
  fi

  # step back over the bot commits at the end of main
  base=$tip
  while [ "$(git log -1 --format=%an "$base")" = "$BOT" ]; do
    base=$(git rev-parse "$base^")
  done
  git reset -q --soft "$base"
  git commit -qm "$message"

  # the lease rejects the push if anyone pushed since the fetch above
  if git push --force-with-lease="main:$tip" origin HEAD:main; then
    if [ -n "${GITHUB_OUTPUT:-}" ]; then echo "saved=true" >> "$GITHUB_OUTPUT"; fi
    exit 0
  fi
  echo "main moved during the push (attempt $attempt)"
done
echo "could not push the edition" >&2
exit 1
