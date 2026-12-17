# The Merge Pipeline

<!-- cspell:words coderabbit coderabbitai -->

What happens between opening a pull request against this repository and it
landing on `main`. Ported from `ivan-pinatti-labs/rsync-crypt`'s document of
the same name, trimmed to what this repository actually has: no app build and
no Dockerfile to ship, so there is no `Docker Build` job here, unlike that
repository. Where the reasoning is identical it is only summarized, not
restated; see rsync-crypt's `docs/MERGE_PIPELINE.md` for the fuller version
this one was trimmed from, and `ivan-pinatti-labs/.github`'s
`docs/MERGE_PIPELINE.md` for a smaller worked example of the same kind of
trim, for a repository with no merge queue and no `Pin Only` at all. This
repository sits between the two: it has no app code like `.github`, but it
does have a merge queue and a dependency-bot fast lane, like rsync-crypt, so
it carries `Pin Only` and `bot-auto-merge.yml`'s full owner-approval and
bot-approval mechanics that `.github`'s copy does not need.

This repository is also a GitHub template (`is_template: true`): every file
this document describes ships to a repository created from it. What does
and does not follow automatically is called out at the end, in "Using this
pipeline from a repository created from this template."

## Every required status context

| Context | What it actually proves | Who publishes it |
| --- | --- | --- |
| `Pre-commit` | The full pre-commit hook set passed over every file | `pull-request.yml`, as a job |
| `Tests` | The pytest suite passed, including the equivalence suite that proves the shared library grades every consumer the way its own script did | `pull-request.yml`, as a job |
| `SonarQube` | SonarQube Cloud analyzed the pull request and its quality gate passed, and `make coverage` held the Python and the shell at 100%; on a merge queue commit it passes without analyzing, see below | `sonarqube.yml`, as a job |
| `Pin Only` | A dependency bot's diff changes nothing but a version in a pin position; `success` with a "not a dependency bot pull request" description on everything else | `coderabbit-gate.yml`, published directly onto the head SHA |
| `Review Verified` | CodeRabbit's actual review outcome, not merely that it reported something | `coderabbit-gate.yml`, published directly onto the head SHA |

`Pre-commit`, `Tests` and `SonarQube` are ordinary workflow jobs: GitHub
reports a job's own pass or fail as the check. The other two are commit
statuses, written directly by a workflow step rather than read off a job's
outcome, for the same reason as in rsync-crypt: a status a workflow chooses
whether to write, and what to write, does not read as passed merely because it
was skipped.

There is no `Docker Build` job: this repository has nothing to build a
container image from. Every place rsync-crypt's document reasons about it,
this one simply drops.

## SonarQube Cloud

`SonarQube` is the `sonarqube.yml` job. It runs a SonarQube Cloud analysis on
every pull request and every push to `main`, and fails when the project's
quality gate does (`sonar.qualitygate.wait=true`). Settings live in
`sonar-project.properties`. SonarQube Cloud's own GitHub App posts a second
check, `SonarCloud Code Analysis`, which is deliberately not required: that
app never posts on a merge queue commit, so requiring it would stall the
queue. It replaced CodeQL, which only ever analyzed the Python here; see
[SECURITY.md](../SECURITY.md) for what scans what.

On a `merge_group` run the job passes without analyzing, because the pull
request head was already analyzed and gated and SonarQube Cloud has no pull
request to attach a queue commit to; the push to `main` right after the merge
analyzes the result. A fork's pull request fails the job with an explanation,
since GitHub withholds `SONAR_TOKEN` from it; a maintainer pushes the
contributor's commits to a branch here and opens a pull request from that.

The job also holds coverage at 100%, above the quality gate's fixed 80% on new
code: `make coverage` measures the Python under `src/` and `tools/` (lines and
branches, coverage.py) and every shell script outside `tests/`, found by the
Makefile rather than listed (lines, kcov), each in a podman container, and the
job fails after the scan if either falls short. The same target runs as a
pre-push hook. The bash inline in the workflows under `.github/workflows/` is
not measured by either tool and has no coverage figure: it only runs inside
GitHub Actions. Keep logic out of those `run:` blocks where it can live in a
tested script instead.

## A human pull request

Open it as a **draft** first. `Pre-commit` runs the full hook set over every
file, and CodeRabbit does not review a draft at all: `.coderabbit.yaml` sets
`drafts: false` on purpose, so a review is not spent on a diff the
mechanical linters have not finished cleaning up yet.

**Mark it ready for review** once `Pre-commit`, `Tests` and `SonarQube` are
green. That is what starts CodeRabbit. Address what it raises, pushing fixes
as needed; each push re-runs all three jobs and gets a fresh review.

Once every required check reads green and a maintainer has approved it, the
pull request is eligible for the merge queue, but entering it still needs
someone to select **Merge when ready** (or enable auto-merge); nothing here
enqueues it on its own. Once enqueued, it merges when the queue's own run of
the same check set passes on the commit the queue actually builds; see "The
merge queue" below.

## The repository owner's own pull request

The owner is the only account with write access, and GitHub refuses to let
an account approve its own pull request, which would otherwise be a genuine
deadlock once the queue is live: `gh pr merge --admin` skips the queue
entirely, and arming auto-merge on an unapproved pull request leaves it
enqueued forever with no `merge_group` run, because `enforce_admins: false`
exempts the owner from performing a merge without approval, not from the
approval the queue itself requires to accept the pull request at all. Both
failure modes were confirmed empirically on `ivan-pinatti-labs/rsync-crypt`,
not assumed.

`bot-auto-merge.yml`'s `approve-owner` job is the fix: once `Pre-commit`,
`Tests`, `SonarQube`, `Pin Only` and `Review Verified` are all green, it
supplies the approval that makes the pull request queue eligible. It does not
arm auto-merge, deliberately: the owner still decides when to enqueue, which
is the "check everything is fine, then merge" step the rest of this pipeline
takes away from nobody else. This approval is not evidence a human read the
diff; it is issued the moment the five contexts settle, with no review of
their content, which is exactly why it waits for `Review Verified` rather than
for `Pin Only` alone. `Review Verified` is what actually carries "a review
happened," and nothing else in this pipeline does. A contributor or a fork
gets no approval from this job and still needs a genuine human review, same as
always.

`Review Verified` is realistically the slowest of the five contexts to settle,
since it waits on CodeRabbit's own review, which is why this job also reacts
to `coderabbit-gate.yml` or `sonarqube.yml` finishing a run (a `workflow_run`
trigger, not `pull_request_target` alone), re-checking every open
owner-authored pull request each time rather than only the one that happened
to prompt it. See rsync-crypt's fuller document for why it is `workflow_run`
and not a `status` trigger on `Review Verified` itself (`GITHUB_TOKEN`
publishes that status, and GitHub does not start new workflow runs from events
a `GITHUB_TOKEN` creates).

## A dependency bot pull request

Dependabot and Renovate open pull requests unattended. For the ones that are
pin only:

1. **`Pin Only` is graded,** on the surfaces `.github/pin-only.yml` allows,
   by the grammar its rule names for each path. On
   `.pre-commit-config.yaml`, `.github/workflows/`,
   `.devcontainer/l2/Dockerfile`, the Makefile's image digests and the
   `requirements.in` files, `src/pin_only.py` checks that every changed line
   differs from its counterpart in nothing but a version in a pin position;
   a number that is not a pin does not count as one. The hash locked
   `requirements.txt` files are graded whole instead: the same packages, no
   change but versions, hashes and the indented `# via` comments, and every
   new hash one PyPI publishes for that release. `coderabbit-gate.yml`
   publishes the verdict as the `Pin Only` status. The status holds only
   its first line; the grade job's log holds all of it, with the reasons
   for a refusal.
2. **Renovate asks for the merge by label.** Patch and minor bumps, the L2
   image and Makefile image digests, and the weekly lock refresh
   (lockFileMaintenance) carry the `automerge` label
   (`.github/renovate.json5`); a major does not. A lock refresh needs no
   reader because the lock's own `--exclude-newer=P7D` keeps everything it
   resolves at least seven days old, and the hash lock grading refuses a
   package added or removed.
3. **The approval is supplied, conditionally.** `bot-auto-merge.yml` waits
   for `Pin Only` to read `success` and then supplies the approving review
   branch protection requires. A diff that is not pin-only gets no approval
   and waits for a person, same as a major bump does.
4. **GitHub enqueues and merges it** once every required check, including
   `Review Verified`, is green and the approval is in place, the same as
   any other pull request.

`scripts/coderabbit-review-verdict.py`'s bot lane resolves `Review Verified`
straight to `success` with the description "pin-only diff, nothing to
review" the moment `Pin Only` reads `success`, and CodeRabbit is never asked
for an opinion; see rsync-crypt's document, "What actually gets reviewed,
and what does not," for the fuller reasoning, unchanged here. Renovate's
`minimumReleaseAge: "7 days"` in `.github/renovate.json5` is this
repository's own copy of the actual defence against a release that is well
formed and malicious: `Pin Only` can tell a line changed nothing but a
version, but it cannot tell a good release from a backdoored one.

## `Review Verified`, and the bug it exists to fix

Ported unchanged in reasoning from rsync-crypt, itself ported from
`docker-torrent-box-with-vpn`: a green `CodeRabbit` check does not mean a
review happened, because CodeRabbit posts through the legacy commit status
API, which offers only `error`, `failure`, `pending` and `success`, with no
fifth state for "green, but not for the reason you think." An exhausted
review quota, a skipped draft, and an actual completed review all read
`success`. Three pull requests merged with no review having actually
happened on `docker-torrent-box-with-vpn` as a direct result (its #114).

`scripts/coderabbit-review-verdict.py`, published as `Review Verified` by
`coderabbit-gate.yml`, is the fix: it reads the actual description behind
the `CodeRabbit` status rather than its color, and grades in three lanes (a
draft is `pending`; a clean pin-only bot pull request is `success` with no
review at all; everything else is `success` only for the literal
description `Review completed`, `pending` while a review is queued or
running, and `failure` otherwise). See the script's own docstring for the
full reasoning behind each lane; it is the authoritative version, not this
document.

Since late October 2026 CodeRabbit reports a review as a `CodeRabbit`
check run, with no commit status at all, measured on
devcontainer-airlock#195: an automatic review and one asked for with
`@coderabbitai review` alike. The check run carries the same words, as its
title while it runs and on the first line of its summary once it ends
(`Result: Success - Review completed`). So the gate reads both, and
`src/coderabbit_report.py` hands the verdict the newer report, counting
only a status whose creator is `coderabbitai[bot]` and a check run whose
app is `coderabbitai`. Reading check runs needs no permission on a public
repository (measured with a token holding only metadata), so the gate asks
for none, and a pin bump alone gives a consumer the new reading of
CodeRabbit's reports. The bump does not add the `check_run` trigger, though:
until a consumer adds `check_run: types: [completed]` to its own
`coderabbit-gate.yml`, a finished review is graded at the next event or
sweep rather than at once.

After the base branch is merged into a pull request (which GitHub's auto
merge asks for when `main` touched the same workflow file), CodeRabbit
reviews only what is new to the pull request, finds nothing, and reports
`No files to review`. That alone fails the gate, because a push touching
only files CodeRabbit ignores reports the same words. So on `No files to
review` the gate walks back through the pull request's commits (at most 20)
to the newest one CodeRabbit reported `Review completed` on, and asks
GitHub's three dot compare for the pull request's own diff at that commit
and at the head. `src/unchanged_since_review.py` passes it only when every
file, its status, its previous name and its added and removed lines are the
same in both; anything else, an ignored file included, still fails closed.
The verdict then reads the gate's own description for that case, never
CodeRabbit's bare words.

## Recovering a stuck `Review Verified`

`coderabbit-gate.yml`'s hourly schedule (`53 * * * *`, offset from
`ivan-pinatti-labs/rsync-crypt`'s and `ivan-pinatti-labs/.github`'s own
`47 * * * *` sweeps) is a real mitigation, not a guarantee: GitHub's own documentation
says scheduled workflows on public repositories are deprioritized under
load and can be skipped outright rather than merely delayed, and
rsync-crypt has already seen it happen twice in a row against its own
schedule. `workflow_dispatch` on `coderabbit-gate.yml` is the manual
recovery path, run by anyone with write access, either against a single
`pr_number` or, left blank, against every open pull request at once. See
rsync-crypt's fuller document, "Recovering a stuck `Review Verified`,
honestly," for the full reasoning; it applies here unchanged.

CodeRabbit never reviews a bot's pull request on its own, so one whose
`Pin Only` verdict failed needs an explicit `@coderabbitai review`. A clean
pin-only bump never needs one, because `Review Verified` already resolved to
`success` with no CodeRabbit involvement.

An hourly workflow used to post that comment. It was retired on 2026-09-21,
on cost rather than on capability: it posted with a personal access token, so
the comment came from a human account and CodeRabbit answered it within
seconds. What it cost was an organization secret scoped per repository that
fails silently when a repository is left off its visibility list, and a job
that could not see the shared review quota it was firing into. See
rsync-crypt's `AGENTS.md`, "Why the hourly nudge was retired". A person posts
it instead, which needs no stored credential:

```shell
gh pr comment <n> --body '@coderabbitai review'
```

## The merge queue

Branch protection on `main` requires `Pre-commit`, `Tests`, `SonarQube`, `Pin
Only` and `Review Verified`, one approval, dismissal of stale reviews,
approval of the last push, conversation resolution and a linear history.
`enforce_admins` is `false`, which matters for exactly one account: it lets
the owner merge without being blocked by rules an admin can bypass, but it
does not exempt the owner's own pull request from the approval the queue
itself requires to accept it, which is what makes "The repository owner's own
pull request" above necessary. `allow_auto_merge` has to be enabled, or the
queue cannot accept anything at all.

The merge queue ruleset carries no bypass actor, deliberately: `merge_group`
triggers on `pull-request.yml`, `sonarqube.yml` and `coderabbit-gate.yml`
exist so that every required context runs a second time against the queue's
own temporary commit before anything actually merges, and a bypass actor would
let a pull request skip that second run entirely.

## The bootstrap gap this pipeline was ported through

`coderabbit-gate.yml` and `bot-auto-merge.yml` both trigger on
`pull_request_target`, which runs the workflow file from the **base**
branch, not the pull request's own branch. On the pull request that first
adds these files to a repository's `main`, they do not exist on the base
branch yet, so neither one runs and `Pin Only` / `Review Verified` cannot be
published on that pull request. Branch protection cannot require either
context on that pull request either, for the same reason. This is the same
bootstrap rsync-crypt's own document describes ("ported ahead of need...
every job below was inert"), and it recurs every time this pipeline is
carried into a new repository, this one's own port PR included. Once that
one pull request merges, every later pull request runs against the version
of these files already on `main`, and the bootstrap gap closes for good.

## Using this pipeline from a repository created from this template

Every file this document describes is part of the template and ships to a
repository created from it. Five pieces of setup do not transfer
automatically. The first four are repository or organization settings; none
of them are files, so template creation has nothing to copy. The fifth is a
copied bot schedule whose slot must be reassigned to avoid collisions:

- **`REPO_OWNER_LOGIN`.** A repository variable, read by
  `bot-auto-merge.yml`'s `resolve-owner` job. This repository's own copy is
  set to `ivan-pinatti`, the personal account that opens pull requests here
  even though the repository itself lives under the `ivan-pinatti-labs`
  organization. A repository created from this template needs its own copy
  set to whichever account actually opens its owner's pull requests, or
  `resolve-owner` fails loudly (by design, rather than silently approving
  nothing) the first time it runs. This is a repository variable, not a
  file, so it is separate from the `REPLACE_ME_OWNER` text placeholder
  replaced in the README's "Using this template" step 2 (badges,
  `CITATION.cff`, `llms.txt`): that placeholder is this repository's own
  GitHub org or user, which is not necessarily the same account as the one
  set here.
- **Branch protection and the merge queue ruleset.** Apply both by hand to
  the new repository's `main`, the same shape described in "The merge
  queue" above, only after the port equivalent of this repository's own
  first pull request has merged (see "The bootstrap gap" above; it applies
  again, in full, to a brand-new repository).
- **The CodeRabbit and Renovate GitHub App installations.** Both are
  installed on the `ivan-pinatti-labs` organization with
  `repository_selection: selected`. A new repository needs adding to both
  installations' repository lists before either app does anything on it at
  all; until then, `CodeRabbit` posts no status and Renovate opens nothing.
- **Nothing, for the bot schedules.** Both Dependabot and Renovate run daily
  in every repository in this organization, so a repository created from this
  template needs no schedule picked for it and can collide with no sibling.

  This used to be a real setup step. Each repository's Dependabot took a
  different weekday out of a table in `ivan-pinatti-labs/.github`'s
  `docs/BOT_SCHEDULE.md`, so that two repositories' bots would not open pull
  requests in the same hour and queue behind each other for CodeRabbit's
  installation-wide review quota. The premise did not hold: a pin-only bump
  from *either* bot resolves `Review Verified` through
  `coderabbit-review-verdict.py`'s bot lane without CodeRabbit ever being
  asked, so neither competes for that quota. The table was dropped on
  2026-09-02 and Dependabot moved to daily alongside Renovate. See that
  repository's `README.md` under "Dependency policy".

---

See also: [README.md](../README.md)
