#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Ivan Pinatti
"""Refuse a unified diff that changes anything but a dependency pin.

Read a diff on stdin and exit non-zero unless every changed file is one of the
pin surfaces the configuration allows, and every changed line differs from its
counterpart in nothing but a version.

This is the shared implementation of a check that ran as six separate copies
across this organization until 2026-09-21. It exists because approving a bot's
pull request on the strength of its author means the bot identity holds write
access to `main`, and a diff that is not actually pin-only is exactly the shape
a compromised or misconfigured bot would take. A path allowlist alone would not
be much of a fence, since `.github/workflows/` and `.pre-commit-config.yaml`
are executable surfaces on their own; the line comparison below is what makes
it one.

The comparison normalizes both sides and requires them to match line for line
per file, duplicates counted. A line whose structure changed has no counterpart
and the diff is refused, which covers `uses: actions/checkout@v7` becoming
`uses: evil/checkout@v7` as much as it covers an added `curl | sh`. Anything
this refuses is not broken, it just waits for a person.

What it deliberately does not catch: a bump to a version that exists but is
malicious. `alpine:3.24` becoming `alpine:3.25` is the change this file exists
to permit, and no amount of diff reading can tell a good release from a
backdoored one.

## Configuration

Two surfaces that a consumer can never widen from inside a pull request,
because the workflow that runs this reads both from the default branch:

  - a YAML file, by default `.github/pin-only.yml`
  - command line flags, which override the file key by key

Both are read; flags win. See docs/CONFIGURATION.md for the schema and
docs/GRAMMARS.md for what each named grammar matches.
"""

import argparse
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

RELEASE = r"v?[0-9][0-9A-Za-z.+_-]*"

# A pre-commit hook `rev:`. The prefix is captured and put back, so that a
# pin changing shape rather than value still reads as a difference.
#
# GitHub Actions pins are handled separately below rather than through this
# same released-version grammar: this repository, like the one it was ported
# from, pins every action to a full commit SHA rather than a tag (see any
# `uses:` line in .github/workflows/), so the immutable shape to require
# there is a SHA, not a release number.
REV_PIN = re.compile(r"(?P<prefix>\brev:[ \t]+)" + RELEASE)

# A GitHub Actions pin, always a full 40 character commit SHA in this
# repository (the dependency bot updates it that way), optionally followed
# by a trailing release comment (`# v7`, `# v4.38.0`), which the bot
# rewrites on the same bump whenever the tag it resolves the SHA from
# changes.
#
# Both have to normalize together, and this script did not do that until
# now: it normalized only the SHA and left the comment as ordinary text, so
# an ordinary bump that also moved `# v4.37.9` to `# v4.38.0` compared as
# `@<version> # v4.37.9` against `@<version> # v4.38.0`, read as a
# structural change, and `Pin Only` refused it. Since every Renovate action
# bump rewrites that comment, no action SHA bump could ever be approved
# here: the only four pull requests ever merged unattended in this
# repository were three asdf tool version bumps (from the `.tool-versions`
# file that asdf's removal deleted) and one `.pre-commit-config.yaml` rev
# bump, and #105 is the one that finally
# surfaced it. github-template,
# pre-commit-checklists and pre-commit-checklists-demo have carried the
# fix below for some time; this copy had simply never received it, and its
# own tests pinned `# v7` on both sides of the bump, so nothing caught the
# shape that actually occurs.
#
# The comment is folded into the same placeholder only when it is a release
# token, so a change to unrelated trailing text after the SHA is still
# caught as structural. The negative lookahead stops a
# 40 character prefix of a longer hex run from matching and silently
# swallowing the character that would have made the shapes differ.
#
# Case-insensitive (`[0-9a-fA-F]`, not `[0-9a-f]`): GitHub resolves a
# `uses:` SHA the same way regardless of case, so an uppercase or
# mixed-case SHA is just as real a pin as a lowercase one, and matching
# only lowercase left a gap a CodeRabbit review of BARE_ACTION_VERSION
# below found: an uppercase SHA on a first-time pin's new side fell
# through ACTION_SHA entirely and was accepted by BARE_ACTION_VERSION's
# generic RELEASE grammar instead, which does not check that a
# first-time pin's target is SHA-shaped at all.
#
# Anchored to a genuine `uses:` field at the start of the line, the same
# anchor BARE_ACTION_VERSION uses, rather than a bare `@<sha>` matched
# anywhere: a follow-up CodeRabbit finding on this exact pattern pointed
# out the original, unanchored ACTION_SHA matched a 40 character hex run
# on ANY changed workflow line, `run:` step content included, so a `run:`
# command could change while its normalized form stayed equal, as long as
# the line still ended in something SHA-shaped. `prefix` now captures the
# full `uses: owner/repo@` text, not only `@`, so the dependency name
# stays literal to the left exactly as it already did.
ACTION_SHA = re.compile(
    r"(?P<prefix>^(?:[ \t]*-[ \t]+)?[ \t]*uses:[ \t]+[\w.-]+/[\w./-]+@)"
    r"[0-9a-fA-F]{40}(?![0-9a-fA-F])"
    r"(?P<comment>[ \t]+#[ \t]*" + RELEASE + r")?"
)

BARE_ACTION_VERSION = re.compile(
    r"(?P<action_prefix>^(?:[ \t]*-[ \t]+)?[ \t]*uses:[ \t]+[\w.-]+/[\w./-]+)@"
    r"(?P<bare_version>" + RELEASE + r")$"
)


# way a swapped owner is for a `uses:` pin.
IMAGE_DIGEST = re.compile(
    r"(?P<prefix>^ARG [A-Z0-9_]+=[\w./-]+(?::[\w.-]+)?@)sha256:[0-9a-f]{64}$"
)

# Both paths may contain " b/", and the split is at the last one that leaves a
# nonempty new path, as a greedy `(?P<old>.+) b/(?P<new>.+)$` splits. The new
# path is written so it cannot run past another " b/" except as its own last
# three characters, so every split point is tried once and the match stays
# linear instead of scanning the rest of the line again for each " b/".
FILE_HEADER = re.compile(
    r"^diff --git a/(?P<old>.+) b/(?P<new>(?:(?! b/).)+(?: b/)?| b/)$"
)
# The blob ids a diff's preamble names for each side, and a hunk's starting
# line and length on each side (a length of one is written by omitting it).
INDEX_LINE = re.compile(
    r"^index (?P<old>[0-9a-f]{7,64})\.\.[0-9a-f]{7,64}(?: [0-7]{6})?$"
)
HUNK_HEADER = re.compile(
    r"^@@ -(?P<old_start>\d+)(?:,(?P<old_len>\d+))? "
    r"\+(?P<new_start>\d+)(?:,(?P<new_len>\d+))? @@"
)

# real step. Confirmed with PyYAML before the fix.
BLOCK_SCALAR_OPENER = re.compile(
    r"(?::|^[ \t]*-)(?:[ \t]+[&!]\S*)*\s*[|>](?:[+-][1-9]?|[1-9][+-]?)?"
    r"(?:[ \t]+#.*)?\s*$"
)
# The sequence markers leading a line, each a dash followed by whitespace,
# and the node properties (anchors, tags) that may lead a node after one.
SEQUENCE_MARKER = re.compile(r"-[ \t]+")
NODE_PROPERTIES = re.compile(r"(?:[&!]\S*(?:[ \t]+|$))*")
# A block scalar indicator alone on its line, optionally after node
# properties: the value of the key on an earlier line. `run: &body` or a
# bare `run:` followed by an indented `|` is as much a block scalar as
# `run: |` (confirmed with PyYAML), and its content may sit at the very
# column of that `|`. A CodeRabbit review found the scan missed it.
STANDALONE_INDICATOR = re.compile(
    r"^[ \t]*(?:[&!]\S*[ \t]+)*[|>](?:[+-][1-9]?|[1-9][+-]?)?"
    r"(?:[ \t]+#.*)?\s*$"
)


# Grammars that only one repository needed until these copies were merged.
# Each is kept as its own named rule rather than folded into a more general
# one, because these decide what a dependency bot is allowed to merge
# unattended: a regex that quietly matches more than its old copy did would
# widen that lane without anyone reading a diff about it. Converging them is a
# later change, with a differential test to prove it changes no verdict.

# A Dockerfile base image pinned by tag and digest together, on a `FROM` or on
# an `ARG ...BASE_IMAGE=`. Both the tag and the digest move on a bump.
DOCKER_IMAGE_PIN = re.compile(
    r"(?P<prefix>^(?:FROM[ \t]+(?:--platform=\S+[ \t]+)?"
    r"|ARG[ \t]+[A-Za-z0-9_]*BASE_IMAGE=)"
    r"[A-Za-z0-9._/-]+:)"
    r"[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}[ \t]*$"
)

# A pip requirement pinned with `==`, optionally carrying extras.
REQUIREMENT_LINE = re.compile(
    r"^(?P<prefix>[A-Za-z0-9][A-Za-z0-9._-]*"
    r"(?:\[[A-Za-z0-9,._-]+\])?==)" + RELEASE + r"[ \t]*$"
)

# A whole requirements file locked with hashes, as `uv pip compile
# --generate-hashes` writes it. Graded as a file rather than line by line; see
# `_hash_locked_problems`.
HASH_LOCKED = "hash_locked_requirements"

# One logical requirement of such a file, its continuation lines already
# joined: a name, optional extras, an exact version, an optional environment
# marker, then one or more sha256 hashes and nothing else.
LOCKED_REQUIREMENT = re.compile(
    r"^(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)"
    r"(?P<extras>\[[A-Za-z0-9,._ -]*\])?"
    r"==(?P<version>[0-9][0-9A-Za-z.!+_-]*)"
    r"(?P<marker>[ \t]*;[^\\#]*?)?"
    r"(?P<hashes>(?:[ \t]+--hash=sha256:[0-9a-f]{64})+)$"
)
LOCKED_HASH = re.compile(r"--hash=sha256:(?P<digest>[0-9a-f]{64})")

# Where PyPI publishes the files of one release, with their sha256 digests.
PYPI_RELEASE_JSON = "https://pypi.org/pypi/{name}/{version}/json"

# An `ARG NAME=<release>` whose name an annotation above it made eligible.
ARG_PIN = re.compile(
    r"^(?P<prefix>ARG[ \t]+(?P<name>[A-Z][A-Z0-9_]*)=)" + RELEASE + r"[ \t]*$"
)

# A release pinned together with the commit it must resolve to, the way a
# build that clones a tag and refuses one that moved is pinned:
# `ARG AGENT_POLICY_REF=v0.6.12@<40 hex>`. Both halves are replaced by their
# own placeholders, so dropping the commit, adding one, or putting anything
# but a release and a full commit in either half is a structural change.
ARG_TAG_COMMIT = re.compile(
    r"^(?P<prefix>ARG[ \t]+(?P<name>[A-Z][A-Z0-9_]*)=)"
    + RELEASE
    + r"@[0-9a-f]{40}[ \t]*$"
)

# A shell assignment of a container image pinned by tag and digest together,
# `NAME=registry/name:tag@sha256:<64 hex>`, bare or in double quotes, whose
# name an annotation above it made eligible: the scanner and tool images a
# script runs, which Renovate's regex managers bump in place. The name, the
# image and the quoting are kept, so a renamed variable, another image or a
# quote added or dropped is a structural change; the tag and the digest are
# replaced by one placeholder, since both move on a bump. Nothing but the
# assignment may sit on the line, so no command, expansion or second
# statement can ride along with one.
SHELL_IMAGE_PIN = re.compile(
    r'^(?P<prefix>(?P<name>[A-Z][A-Z0-9_]*)=(?P<quote>"?)[A-Za-z0-9._/-]+:)'
    r"[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}(?P=quote)[ \t]*$"
)

# A container image reference pinned by tag and digest together,
# `[registry/]name:tag@sha256:<64 hex>`, wherever it stands on a line: the image a
# workflow step or a hook entry runs with `docker run`, which Renovate's regex
# managers bump in place. Only a reference carrying a full digest qualifies,
# so an image pinned by tag alone, or not at all, stays a structural change.
# The registry and name are kept and the tag and digest replaced by one
# placeholder, since both move on a bump, so another image is a structural
# change too, and so is everything else on the line: a flag added beside the
# reference, or a command after it, has no counterpart. The reference has to
# be a whole token: no word, path, `$`, `:` or `@` character on either side of
# it, so it cannot be a piece of a longer word or variable. A registry with a
# port does not match at all and fails closed. A bare name (`alpine:3`, a
# Docker Hub official image) is still a reference.
IMAGE_REF_PIN = re.compile(
    r"(?<![\w./:@$-])(?P<prefix>[A-Za-z0-9][A-Za-z0-9._/-]*:)"
    r"[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}(?![\w./:@$-])"
)

# A VS Code extension pinned to an exact release, one per line, the way
# `code --install-extension` takes it: `publisher.name@1.2.3`. The identifier
# is kept, so another extension (or another publisher's copy of one) is a
# structural change. The version is three dot separated numbers and nothing
# else, the only shape the Marketplace publishes, so no suffix can ride along.
VSCODE_EXTENSION_PIN = re.compile(
    r"^(?P<prefix>[A-Za-z0-9][A-Za-z0-9-]*\.[A-Za-z0-9][A-Za-z0-9-]*@)"
    r"[0-9]+\.[0-9]+\.[0-9]+[ \t]*$"
)

# A bare digest anywhere in the line.
DIGEST = re.compile(r"@sha256:[0-9a-f]{7,}")

# An action ref that is not a SHA pin: a first time pin's unpinned side.
ACTION_REF_VERSION = re.compile(
    r"(?P<prefix>^(?:[ \t]*-[ \t]+)?[ \t]*uses:[ \t]+[\w.-]+/[\w./-]+)"
    r"@[0-9A-Za-z][0-9A-Za-z.+_-]*$"
)

# The broad operator-anchored version grammar docker-torrent-box-with-vpn
# carried. Deliberately the widest rule in this file, and deliberately
# opt-in: it normalizes a version after `==`, `>=`, `rev:`, a `VERSION=`
# assignment, or a bare `:` after a non-space. Nothing enables it unless its
# configuration names it.
VERSION = re.compile(
    r"(?P<prefix>==|>=|(?<=VERSION)=|\brev:[ \t]+|(?<=\S):)"
    r"[0-9A-Za-z][0-9A-Za-z.+_-]*"
)

# `ARG NAME=` lines, and the annotation comment that can precede one.
ARG_LINE = re.compile(r"^ARG (?P<name>[A-Z0-9_]+)=(?P<value>\S*)$")
# A shell `NAME=` assignment, the other line an annotation can make eligible.
ASSIGNMENT_LINE = re.compile(r"^(?P<name>[A-Z][A-Z0-9_]*)=")
ARG_VALUE = re.compile(r"(?P<prefix>^ARG [A-Z0-9_]+=)\S*$")


def _normalize_action_pin(match: re.Match[str]) -> str:
    """Collapse a `@<sha>` pin and its optional trailing release comment."""
    normalized = f"{match.group('prefix')}<version>"
    if match.group("comment"):
        normalized += " # <version>"
    return normalized


def _normalize_bare_action_version(match: re.Match[str]) -> str:
    # `# <version>` is appended here too, matching what _normalize_action_pin
    # produces for the pinned side: a first-time pin gains its release
    # comment in the same edit that gains the SHA, so the placeholder has to
    # carry one for the two sides to compare equal.
    if len(match.group("bare_version")) == 40:
        return match.group(0)
    return f"{match.group('action_prefix')}@<version> # <version>"


# A `uses:` reference and the ref it points at, either side of the `@`. Used
# only by the depin check below, which needs the raw ref rather than the
# normalized placeholder the grammars produce.
ACTION_REF = re.compile(r"uses:[ \t]*(?P<action>[\w.-]+/[\w./-]+)@(?P<ref>[^\s'\"#]+)")
SHA_REF = re.compile(r"^[0-9a-fA-F]{40}$")


def _action_refs(lines: list[str]) -> list[tuple[str, bool]]:
    """Every `uses:` reference in file order, with whether it is SHA pinned."""
    refs = []
    for line in lines:
        match = ACTION_REF.search(line)
        if match:
            refs.append(
                (match.group("action"), bool(SHA_REF.match(match.group("ref"))))
            )
    return refs


def _depinned_actions(diff_lines: list[str]) -> list[str]:
    """Steps a diff moves off a commit SHA and onto a mutable ref.

    `bare_action_version` normalizes a bare `@v8` to the same placeholder
    `action_sha` produces for `@<sha> # v8`, and that is deliberate: it is
    what lets Renovate's first-time pin, `@v7` becoming `@<sha> # v7`, grade
    as a pin bump rather than as a structural change.

    Normalization is symmetric, so on its own it accepts that edit backwards.
    `@<sha> # v7` becoming `@v8` normalizes to the identical placeholder on
    both sides and reads as pin-only, while replacing an immutable pin with a
    tag the upstream owner can move at will.

    Compared by position, and by name as well as pin state. Three earlier
    attempts were each too weak, which is worth recording because each looked
    sufficient:

    * intersecting action names refused a legitimate diff that bumped one
      occurrence SHA to SHA and another tag to tag;
    * counting pinned occurrences per action allowed a swap between two
      occurrences of the same action, totals unchanged;
    * comparing pin state per position allowed a swap between two *different*
      actions, the pin-state vector unchanged while one of them still lost its
      SHA.

    So a position whose action changed at all is refused outright: that is a
    structural edit, not a pin bump, whatever happened to the pins.

    A file whose base cannot be reconstructed gets every changed `uses:` line
    refused instead. `parse` already refuses unreconstructed files under
    `.github/workflows/`, but an allowed path outside it grades with the same
    action grammars and would otherwise skip this check entirely.
    """
    problems = []
    reconstructed = _reconstructed_files(diff_lines)

    # Changed `uses:` lines per file, for the files reconstruction could not
    # reach. Read from the raw diff, since there is no proven base to compare.
    unproven: dict[str, int] = {}
    path = ""
    for line in diff_lines:
        if line.startswith("diff --git "):
            path = line.split(" b/", 1)[-1] if " b/" in line else ""
            continue
        if not line or line[0] not in "+-" or line.startswith(("---", "+++")):
            continue
        if path in reconstructed:
            continue
        if ACTION_REF.search(line[1:]):
            unproven[path] = unproven.get(path, 0) + 1

    for path in sorted(unproven):
        problems.append(
            f"{path}: a `uses:` pin changed in a file whose base could not be "
            f"proven, so whether it kept its commit SHA cannot be checked"
        )

    for path, (base, head) in sorted(reconstructed.items()):
        before = _action_refs(base)
        after = _action_refs(head)
        if len(before) != len(after):
            # A step was added or removed. That is a structural change the
            # line comparison refuses on its own; saying so twice would only
            # be noise.
            continue
        for index, ((was_action, was_pinned), (now_action, now_pinned)) in enumerate(
            zip(before, after, strict=True), start=1
        ):
            where = f"the {_ordinal(index)} `uses:` in the file"
            if was_action != now_action:
                problems.append(
                    f"{path}: {where} changed action, {was_action} to "
                    f"{now_action}, which is a structural change, not a pin bump"
                )
            elif was_pinned and not now_pinned:
                problems.append(
                    f"{path}: {where} ({was_action}) moves off its commit SHA "
                    f"and onto a mutable ref, which is a depin, not a pin bump"
                )
    return problems


def _ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }".replace(" ", "")


def _annotated_arg_names(
    path: Path, annotation: re.Pattern[str], line_pattern: re.Pattern[str] = ARG_LINE
) -> frozenset[str]:
    """Read the names an annotation comment makes eligible in one file.

    `ARG NAME=` lines by default; `ASSIGNMENT_LINE` reads shell `NAME=` ones.

    Read from the file rather than from the diff on purpose. The workflow that
    runs this checks out the default branch, so these names come from the
    reviewed copy; letting a pull request introduce its own annotation and then
    be graded against it would let a bump annotate whatever it liked.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return frozenset()
    names, annotated = set(), False
    for line in lines:
        if annotation.match(line.strip()):
            annotated = True
            continue
        arg = line_pattern.match(line)
        if arg and annotated:
            names.add(arg.group("name"))
        annotated = False
    return frozenset(names)


@dataclass(frozen=True)
class ArgSource:
    """A Dockerfile whose annotated ARG names are pin eligible."""

    file: str
    annotations: tuple[str, ...]


@dataclass(frozen=True)
class Grammar:
    """One grammar in a rule, and when it applies.

    `when` is `always` or `outside_block_scalar`. The second exists because a
    block scalar (`run: |`) holds shell, not YAML, and most repositories do not
    want an action-pin grammar rewriting script text. It is per grammar rather
    than per rule because docker-torrent-box-with-vpn deliberately keeps its
    digest and version grammars running inside block scalars while skipping the
    action ones, and a rule-level flag could not say that.
    """

    name: str
    when: str = "always"

    def applies(self, in_block_scalar: bool) -> bool:
        return not (in_block_scalar and self.when == "outside_block_scalar")


@dataclass(frozen=True)
class PathRule:
    """What to do with a changed line, keyed by the path it is in.

    `match` is an exact path, a prefix when it ends in `/`, or a suffix when it
    starts with `*`. The first matching rule wins, in configuration order, so a
    specific path can sit above a directory prefix.
    """

    match: str
    grammars: tuple[Grammar, ...] = ()
    raw: bool = False

    def matches(self, path: str) -> bool:
        if self.match.endswith("/"):
            return path.startswith(self.match)
        if self.match.startswith("*"):
            return path.endswith(self.match[1:])
        return path == self.match


@dataclass(frozen=True)
class Config:
    """Everything about one repository's pin surfaces."""

    allowed_paths: tuple[str, ...] = ()
    default_grammars: tuple[Grammar, ...] = ()
    rules: tuple[PathRule, ...] = ()
    arg_sources: tuple[ArgSource, ...] = ()
    repo_root: Path = Path(".")
    # Ask each changed image pin's registry whether the bump moves to an
    # older build; see `_image_age_problems`.
    image_age: bool = False
    # Images whose `created` may be the epoch and whose history this
    # repository trusts to date them instead; see `_config_date`.
    image_age_history: tuple[str, ...] = ()

    def rule_for(self, path: str) -> PathRule | None:
        for rule in self.rules:
            if rule.matches(path):
                return rule
        return None


# Every grammar this script knows, by the name a configuration uses for it.
# A name that is not in here is a configuration error rather than a silent
# no-op: a typo in a grammar name would otherwise quietly stop grading the
# thing it was meant to grade, which fails open.
GRAMMARS: dict[str, object] = {
    "rev_pin": lambda line, cfg: REV_PIN.sub(r"\g<prefix><version>", line),
    "action_sha": lambda line, cfg: ACTION_SHA.sub(_normalize_action_pin, line),
    "bare_action_version": lambda line, cfg: BARE_ACTION_VERSION.sub(
        _normalize_bare_action_version, line
    ),
    "action_ref_version": lambda line, cfg: ACTION_REF_VERSION.sub(
        r"\g<prefix>@<version>", line
    ),
    "image_digest": lambda line, cfg: IMAGE_DIGEST.sub(r"\g<prefix><digest>", line),
    "docker_image_pin": lambda line, cfg: DOCKER_IMAGE_PIN.sub(
        lambda m: f"{m.group('prefix')}<version>", line
    ),
    "image_ref_pin": lambda line, cfg: IMAGE_REF_PIN.sub(r"\g<prefix><version>", line),
    "digest": lambda line, cfg: DIGEST.sub("@sha256:<digest>", line),
    "digest_strip": lambda line, cfg: DIGEST.sub("", line),
    "action_sha_strip": lambda line, cfg: ACTION_SHA_STRIP.sub(_strip_action_sha, line),
    "bare_action_version_strip": lambda line, cfg: BARE_ACTION_VERSION_STRIP.sub(
        _strip_bare_action_version, line
    ),
    "requirement_line": lambda line, cfg: REQUIREMENT_LINE.sub(
        r"\g<prefix><version>", line
    ),
    "version": lambda line, cfg: VERSION.sub(r"\g<prefix><version>", line),
    "vscode_extension_pin": lambda line, cfg: VSCODE_EXTENSION_PIN.sub(
        r"\g<prefix><version>", line
    ),
    # File level, not line level: see `_hash_locked_problems`. Line by line it
    # changes nothing, and `main` grades a file under it as a whole instead of
    # comparing its lines.
    HASH_LOCKED: lambda line, cfg: line,
    "annotated_arg": lambda line, cfg: _normalize_annotated_arg(line, cfg),
    "arg_tag_commit": lambda line, cfg: ARG_TAG_COMMIT.sub(
        lambda m: (
            f"{m.group('prefix')}<version>@<commit>"
            if m.group("name") in _eligible_arg_names(cfg)
            else m.group(0)
        ),
        line,
    ),
    "arg_pin": lambda line, cfg: ARG_PIN.sub(
        lambda m: (
            f"{m.group('prefix')}<version>"
            if m.group("name") in _eligible_arg_names(cfg)
            else m.group(0)
        ),
        line,
    ),
    "shell_image_pin": lambda line, cfg: SHELL_IMAGE_PIN.sub(
        lambda m: (
            f"{m.group('prefix')}<version>{m.group('quote')}"
            if m.group("name") in _eligible_arg_names(cfg, ASSIGNMENT_LINE)
            else m.group(0)
        ),
        line,
    ),
}


# docker-torrent-box-with-vpn's variants of the two action grammars and the
# digest one. They are not cosmetic differences: where the grammars above
# substitute a placeholder for the pin, these three remove it outright. Running
# one repository's diff through the other's grammar changes what counts as a
# matching line, so both live here under distinct names until a differential
# test proves one can replace the other.
ACTION_SHA_STRIP = re.compile(
    r"(?P<uses_prefix>^(?:[ \t]*-[ \t]+)?[ \t]*uses:[ \t]+[\w.-]+/[\w./-]+)"
    r"@[0-9a-fA-F]{40}(?![0-9a-fA-F])(?P<comment>[ \t]+#[ \t]*" + RELEASE + r")?$"
)

BARE_ACTION_VERSION_STRIP = re.compile(
    r"(?P<action_prefix>^(?:[ \t]*-[ \t]+)?[ \t]*uses:[ \t]+[\w.-]+/[\w./-]+)@"
    r"(?P<bare_version>" + RELEASE + r")$"
)


def _strip_action_sha(match: re.Match[str]) -> str:
    """Strip a `@<sha>` action pin, normalizing its trailing release comment."""
    prefix = match.group("uses_prefix")
    if match.group("comment"):
        return f"{prefix} # <version>"
    return prefix


def _strip_bare_action_version(match: re.Match[str]) -> str:
    """Strip a bare `@<version>` ref, leaving a 40 character SHA alone."""
    if len(match.group("bare_version")) == 40:
        return match.group(0)
    return f"{match.group('action_prefix')} # <version>"


def _eligible_arg_names(
    cfg: Config, line_pattern: re.Pattern[str] = ARG_LINE
) -> frozenset[str]:
    """Every name an annotation makes pin eligible, across all sources.

    ARG names by default, shell assignment names with `ASSIGNMENT_LINE`. The
    two are read apart, so annotating a script cannot make an ARG of the same
    name eligible, or the other way round.
    """
    eligible: set[str] = set()
    for source in cfg.arg_sources:
        for annotation in source.annotations:
            eligible |= _annotated_arg_names(
                cfg.repo_root / source.file, re.compile(annotation), line_pattern
            )
    return frozenset(eligible)


def _normalize_annotated_arg(line: str, cfg: Config) -> str:
    """Normalize an ARG whose name an annotation made eligible, and nothing else."""
    arg = ARG_LINE.match(line)
    if not arg:
        return line
    eligible = _eligible_arg_names(cfg)
    if arg.group("name") in eligible and re.fullmatch(RELEASE, arg.group("value")):
        return ARG_VALUE.sub(r"\g<prefix><version>", line)
    # Not eligible, or the value is not a release on its own: returned
    # unchanged either way, so the edit shows up as a structural mismatch
    # instead of being waved through.
    return line


# `hash_locked_requirements`: a requirements file locked with hashes.
#
# A line grammar cannot grade one. A bump moves the version line and replaces
# that package's whole run of `--hash=sha256:` lines, often with a different
# number of them (a release publishes as many wheels as it publishes), and may
# move transitive packages and their `# via` comments along with it. Line by
# line that is a pile of unmatched hashes, and the only thing that can say
# whether a new hash is legitimate is the index that published it. So the file
# is read whole on both sides and graded as a lock:
#
# * every package keeps its name, extras and marker, and none is added or
#   removed (a new transitive dependency is new code, and waits for a person);
# * nothing else in the file changes, header and options included, except the
#   `# via` comments under each package;
# * every hash of a package whose version or hashes changed is one PyPI
#   publishes for that exact name and version.
#
# Any failure, including PyPI being unreachable, refuses the diff. The check
# fetches from the network, so it runs wherever this file does: the runner of
# the reusable gate or the composite action, which reach pypi.org directly.


class _LockError(ValueError):
    """A hash locked file that cannot be read as one."""


@dataclass(frozen=True)
class LockedRequirement:
    """One package of a hash locked requirements file."""

    # The canonical name, extras and marker: what a bump may not change.
    key: str
    # The name as written, for the PyPI query.
    name: str
    version: str
    hashes: frozenset[str]


def _canonical_name(name: str) -> str:
    """A package name as PyPI compares it (PEP 503)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _logical_lines(lines: list[str]) -> list[str]:
    """Join continued lines, and drop the indented `# via` comments.

    A comment never continues a line, and one inside a continued requirement
    is refused rather than interpreted: no lock generator writes one, and
    pip's own reading of that case is subtle enough not to guess at.
    """
    logical: list[str] = []
    pending: list[str] | None = None
    for number, line in enumerate(lines, start=1):
        is_comment = line.lstrip().startswith("#")
        if pending is None and is_comment and line[:1] in (" ", "\t"):
            continue
        if pending is not None and is_comment:
            raise _LockError(f"line {number}: a comment inside a continued line")
        if not is_comment and line.rstrip().endswith("\\"):
            pending = [*(pending or []), line.rstrip()[:-1]]
            continue
        if pending is None:
            logical.append(line)
        else:
            logical.append(" ".join(piece.strip() for piece in [*pending, line]))
            pending = None
    if pending is not None:
        raise _LockError("the file ends inside a continued line")
    return logical


def _read_lock(
    lines: list[str],
) -> tuple[list[tuple[str, str]], list[LockedRequirement]]:
    """Split a hash locked file into its shape and its requirements.

    The shape is every logical line in order, a requirement standing in as
    its key: what a version bump may not change. A line that is neither a
    comment, an option nor a requirement pinned with `==` and hashes is
    refused, so an unpinned or unhashed line can never pass as a bump.
    """
    shape: list[tuple[str, str]] = []
    requirements: list[LockedRequirement] = []
    for text in _logical_lines(lines):
        stripped = text.strip()
        if not stripped or stripped.startswith(("#", "-")):
            shape.append(("line", text))
            continue
        match = LOCKED_REQUIREMENT.match(stripped)
        if not match:
            raise _LockError(f"not pinned with `==` and hashes: {stripped[:80]}")
        marker = (match.group("marker") or "").strip()
        key = _canonical_name(match.group("name")) + (match.group("extras") or "")
        if marker:
            key += " " + marker
        requirements.append(
            LockedRequirement(
                key=key,
                name=match.group("name"),
                version=match.group("version"),
                hashes=frozenset(
                    h.group("digest")
                    for h in LOCKED_HASH.finditer(match.group("hashes"))
                ),
            )
        )
        shape.append(("requirement", key))
    return shape, requirements


def _pypi_sha256s(name: str, version: str) -> frozenset[str]:
    """Every sha256 PyPI publishes for the files of one release.

    Raises OSError when PyPI cannot be reached or answers with an error, and
    ValueError when its answer is not the JSON this expects.
    """
    url = PYPI_RELEASE_JSON.format(
        name=urllib.parse.quote(name, safe=""),
        version=urllib.parse.quote(version, safe=""),
    )
    request = urllib.request.Request(  # noqa: S310 (a fixed https URL)
        url, headers={"Accept": "application/json", "User-Agent": "pin-only"}
    )
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        data = json.load(response)
    try:
        return frozenset(str(entry["digests"]["sha256"]) for entry in data["urls"])
    except (KeyError, TypeError) as error:
        raise ValueError(f"unexpected answer from PyPI: {error!r}") from error


def _unpublished_hashes(path: str, requirement: LockedRequirement) -> list[str]:
    """Refuse a requirement carrying a hash PyPI does not list for it."""
    pin = f"{requirement.name}=={requirement.version}"
    try:
        published = _pypi_sha256s(requirement.name, requirement.version)
    except (OSError, ValueError) as error:
        return [
            f"{path}: could not confirm {pin}'s hashes with PyPI ({error}), "
            "so it is not graded as a pin"
        ]
    unknown = sorted(requirement.hashes - published)
    if unknown:
        return [
            f"{path}: {pin} carries {len(unknown)} hash(es) PyPI does not "
            f"publish for that release, the first sha256:{unknown[0]}"
        ]
    return []


def _hash_locked_file_problems(
    path: str, base: list[str], head: list[str]
) -> list[str]:
    """Grade both whole sides of one hash locked requirements file."""
    try:
        base_shape, base_requirements = _read_lock(base)
        head_shape, head_requirements = _read_lock(head)
    except _LockError as error:
        return [f"{path}: {error}"]

    was = {r.key for r in base_requirements}
    now = {r.key for r in head_requirements}
    problems = [
        f"{path}: adds package {key}, which is not a version bump"
        for key in sorted(now - was)
    ] + [
        f"{path}: removes package {key}, which is not a version bump"
        for key in sorted(was - now)
    ]
    if problems:
        return problems
    if base_shape != head_shape:
        return [
            f"{path}: changes something other than a version, its hashes or "
            "a `# via` comment"
        ]

    # Equal shapes put the same key at the same position on both sides.
    for old, new in zip(base_requirements, head_requirements, strict=True):
        if (old.version, old.hashes) != (new.version, new.hashes):
            problems.extend(_unpublished_hashes(path, new))
    return problems


def _is_hash_locked(path: str, cfg: Config) -> bool:
    rule = cfg.rule_for(path)
    return rule is not None and any(g.name == HASH_LOCKED for g in rule.grammars)


def _hash_locked_problems(diff_lines: list[str], paths: set[str]) -> list[str]:
    """Grade every hash locked file in the diff as a whole.

    Both sides are needed whole, so a file whose base cannot be proven to be
    the diff's own (see `_reconstructed_files`) is refused outright.
    """
    if not paths:
        return []
    reconstructed = _reconstructed_files(diff_lines)
    problems: list[str] = []
    for path in sorted(paths):
        if path not in reconstructed:
            problems.append(
                f"{path}: its base on main could not be proven to be this "
                "diff's, so its hashes cannot be graded"
            )
            continue
        base, head = reconstructed[path]
        problems.extend(_hash_locked_file_problems(path, base, head))
    return problems


# Image age: a bump may not move an image pin to an older build.
#
# The line grammars prove a diff changes nothing but versions. They cannot
# tell a release from a decoy: an image's tag history can hold a tag that
# orders above the real version line and is an old build. A dependency bot
# offered `docker.io/linuxserver/qbittorrent` `5.2.2 -> 20.04.1`, a build four
# years older that passed a whole integration suite, and `mylar3`
# `v0.11.0-ls277 -> 3ea9b997-ls249`, an older build from another branch. Both
# are refused here by asking the registry when each side was built. Off unless
# the configuration or `--image-age` turns it on, which the reusable gate does.

# An image reference pinned by digest, with or without a tag,
# `[registry/]name[:tag]@sha256:<64 hex>`, as a whole token. A registry with a
# port does not match, and its digest is then refused as unidentified.
IMAGE_DIGEST_REF = re.compile(
    r"(?<![\w./:@$-])(?P<image>[A-Za-z0-9][A-Za-z0-9._/-]*)"
    r"(?::[A-Za-z0-9._-]+)?@(?P<digest>sha256:[0-9a-f]{64})"
)
PIN_DIGEST = re.compile(r"@(?P<digest>sha256:[0-9a-f]{64})")
# The Renovate annotation naming the image of a bare `NAME=tag@sha256:...`
# pin on the line below it, the way docker-torrent-box-with-vpn's versions.env
# is written.
DEP_NAME = re.compile(r"#\s*renovate:.*?\bdepName=(?P<image>\S+)")

# Docker Hub serves its registry API from a host of its own.
REGISTRY_HOSTS = {"docker.io": "registry-1.docker.io"}
MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
# Anchored to the start of a word, so a long header with no `="` in it scans
# in linear time rather than retrying from every character of each word.
CHALLENGE_PARAM = re.compile(r'(?<!\w)(\w+)="([^"]*)"')
# Each registry request's timeout, and the whole check's budget. The gate's
# grade job has five minutes, so a slow registry is refused rather than
# cancelling the job before it publishes a verdict.
REGISTRY_TIMEOUT = 10
IMAGE_AGE_BUDGET = 120
# How far past the time of the check a build date may sit. A builder's clock
# drifts, and one that writes local time as UTC runs up to fourteen hours
# ahead; a date beyond a day is a broken clock or a forged one.
IMAGE_AGE_FUTURE = timedelta(days=1)
# An image config's `created`, to the second. Fractions are dropped, since Go
# writes nine digits and two builds in one second order as equal, which this
# allows. An offset's minutes stop at 59, since parsing would carry `+00:60`
# into the hour rather than refuse it. ASCII digits only, and `\Z` rather than
# `$`, which would let a final newline through.
CREATED = re.compile(
    r"^(?P<second>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(?P<fraction>\d+))?"
    r"(?P<zone>Z|[+-]\d{2}:[0-5]\d)\Z",
    re.ASCII,
)
# An image name for `image_age_history`, without a tag or digest: an optional
# registry (a port allowed), then path components in Docker's lowercase
# grammar, `ubuntu`, `linuxserver/mylar3`, `localhost:5000/base`. A registry is
# dot separated labels, each starting and ending with a letter or digit.
_PATH_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
_DOMAIN_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
IMAGE_NAME = re.compile(
    rf"^(?:{_DOMAIN_LABEL}(?:\.{_DOMAIN_LABEL})*(?::[0-9]+)?/)?"
    rf"{_PATH_COMPONENT}(?:/{_PATH_COMPONENT})*\Z",
    re.ASCII,
)


@dataclass(frozen=True)
class ImageBump:
    """One image pin a diff moves from one digest to another."""

    path: str
    image: str
    old: str
    new: str


def _digest_refs(line: str, above: str) -> list[tuple[str, str]]:
    """Every (image, digest) a line pins.

    An annotation directly above names the image of a bare `tag@digest`, and
    wins over reading the line, where such a pin would otherwise parse as an
    image named after its tag.
    """
    annotated = DEP_NAME.search(above)
    digests = PIN_DIGEST.findall(line)
    if annotated and len(digests) == 1:
        return [(annotated.group("image"), digests[0])]
    return [
        (m.group("image"), m.group("digest")) for m in IMAGE_DIGEST_REF.finditer(line)
    ]


def _image_bumps(
    diff_lines: list[str], paths: set[str]
) -> tuple[list[ImageBump], list[str]]:
    """Pair each removed image pin with the added line that replaces it.

    Within a run of removed lines followed by added ones, the nth removed line
    pairs with the nth added one, which is how a bot rewrites a pin in place.
    The line grammars prove the two sides match per file, not per run, so a
    run of unequal length holding a pin is refused rather than paired.
    """
    bumps: list[ImageBump] = []
    problems: list[str] = []
    path = None
    in_hunk = False
    above = ""
    removed: list[tuple[str, str]] = []
    added: list[str] = []

    def flush() -> None:
        if len(removed) != len(added) and any(
            PIN_DIGEST.search(line) for line in [*(r[0] for r in removed), *added]
        ):
            problems.append(
                f"{path}: a run of {len(removed)} removed and {len(added)} added "
                "lines holds an image pin, so its old and new image cannot be paired"
            )
            removed.clear()
            added.clear()
            return
        for (old_line, above_it), new_line in zip(removed, added, strict=True):
            if not PIN_DIGEST.search(old_line + new_line):
                continue
            old_refs = _digest_refs(old_line, above_it)
            new_refs = _digest_refs(new_line, above_it)
            if not old_refs or len(old_refs) != len(new_refs):
                problems.append(
                    f"{path}: could not tell which image this pin is: +{new_line}"
                )
                continue
            for (image, old), (_, new) in zip(old_refs, new_refs, strict=True):
                if old != new:
                    bumps.append(ImageBump(path, image, old, new))
        removed.clear()
        added.clear()

    for line in diff_lines:
        header = FILE_HEADER.match(line)
        if header:
            flush()
            path = header.group("new") if header.group("new") in paths else None
            in_hunk = False
            above = ""
            continue
        # The `---`/`+++` pair and the index line come before the first hunk.
        # Inside one, `--- x` is a removed line reading `-- x`, as `parse`
        # also knows, and skipping it would drop it from its run.
        if path is None or line.startswith("@@") or not in_hunk:
            flush()
            in_hunk = in_hunk or line.startswith("@@")
            above = ""
            continue
        if line.startswith("-"):
            if added:
                flush()
            removed.append((line[1:], removed[-1][0] if removed else above))
        elif line.startswith("+"):
            added.append(line[1:])
        else:
            flush()
            above = line[1:]
    flush()
    return bumps, problems


def _registry_and_repository(image: str) -> tuple[str, str]:
    """The registry API host and repository for an image name."""
    first, _, rest = image.partition("/")
    if rest and ("." in first or first == "localhost"):
        registry, repository = first, rest
    else:
        registry, repository = "docker.io", image
    if registry == "docker.io" and "/" not in repository:
        repository = "library/" + repository
    return REGISTRY_HOSTS.get(registry, registry), repository


class _NoAuthOnRedirect(urllib.request.HTTPRedirectHandler):
    """Follow a registry's redirect, but never carry its token elsewhere.

    Blob downloads redirect to a storage host, which must not receive the
    registry's bearer token, and some refuse a request that carries one.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        if target.scheme != "https":
            raise ValueError(f"registry redirected to a non https URL: {newurl}")
        # The base class raises rather than returning None for a redirect it
        # will not follow, so `new` is always a request here.
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if target.netloc != urllib.parse.urlsplit(req.full_url).netloc:
            new.remove_header("Authorization")
        return new


_OPENER = urllib.request.build_opener(_NoAuthOnRedirect)


def _fetch(url: str, headers: dict[str, str]) -> bytes:
    request = urllib.request.Request(url, headers=headers)  # noqa: S310
    with _OPENER.open(request, timeout=REGISTRY_TIMEOUT) as response:
        return response.read()


# A pull token per (host, repository), reused for every object of one image
# rather than asked for again on each request. A 401 replaces it.
_TOKENS: dict[tuple[str, str], str] = {}


def _bearer_token(challenge: str) -> str:
    """A pull token for the scope a registry's 401 challenge names."""
    scheme, _, params = challenge.partition(" ")
    if scheme.lower() != "bearer":
        raise ValueError(f"unsupported registry challenge: {scheme!r}")
    fields = dict(CHALLENGE_PARAM.findall(params))
    realm = fields.pop("realm", "")
    if urllib.parse.urlsplit(realm).scheme != "https":
        raise ValueError(f"registry token realm is not https: {realm!r}")
    answer = json.loads(
        _fetch(f"{realm}?{urllib.parse.urlencode(fields)}", {"User-Agent": "pin-only"})
    )
    token = answer.get("token") or answer.get("access_token")
    if not token:
        raise ValueError("the registry's token answer carries no token")
    return token


def _registry_get(host: str, repository: str, path: str, accept: str) -> bytes:
    """GET one object, answering an anonymous bearer challenge if asked."""
    url = f"https://{host}/v2/{repository}/{path}"
    headers = {"Accept": accept, "User-Agent": "pin-only"}
    key = (host, repository)
    cached = _TOKENS.get(key)
    try:
        if cached:
            return _fetch(url, {**headers, "Authorization": f"Bearer {cached}"})
        return _fetch(url, headers)
    except urllib.error.HTTPError as error:
        if error.code != 401:
            raise
        challenge = error.headers.get("WWW-Authenticate", "")
    _TOKENS[key] = _bearer_token(challenge)
    return _fetch(url, {**headers, "Authorization": f"Bearer {_TOKENS[key]}"})


def _build_date(value: object) -> datetime:
    """A build date from an image config, refused when it is not a real date.

    Reproducible builds stamp the Unix epoch, which says nothing about age.
    """
    match = CREATED.match(value) if isinstance(value, str) else None
    if not match:
        raise ValueError(f"no build date in the image ({value!r})")
    zone = "+00:00" if match.group("zone") == "Z" else match.group("zone")
    try:
        created = datetime.fromisoformat(match.group("second") + zone)
    except ValueError:
        raise ValueError(f"no build date in the image ({value!r})") from None
    if created.year < 2000:
        raise ValueError(f"no real build date in the image ({value})")
    return created


@dataclass(frozen=True)
class BuildDate:
    """When an image was built, and whether its history said so."""

    when: datetime
    from_history: bool = False


def _is_epoch(value: object) -> bool:
    """Whether a date is written as the Unix epoch itself, in UTC.

    Read from the text rather than parsed, since a parsed date has dropped
    its fraction and moved its zone: only `1970-01-01T00:00:00`, with no
    fraction but zeros, in `Z`, `+00:00` or `-00:00`, is the epoch.
    """
    match = CREATED.match(value) if isinstance(value, str) else None
    if match is None:
        return False
    return (
        match.group("second") == "1970-01-01T00:00:00"
        and not (match.group("fraction") or "").strip("0")
        and match.group("zone") in ("Z", "+00:00", "-00:00")
    )


def _config_date(config: dict) -> BuildDate:
    """An image config's build date.

    `created`, or, when that is the epoch, the date of the config's last
    history entry. Some reproducible builds stamp `created` with the epoch and
    still date their history (Docker Hub's `ubuntu` does). The last entry is
    normally the step that finished this image, after the entries a base image
    brought, where a label or an annotation is inherited outright. History is
    optional, though, so it is read only when every entry is a map, every
    layer has an entry of its own, and no dated entry is newer than the last:
    a tool that added a layer without an entry, leaving the base's last, is
    refused, and so is a history out of order or an earlier entry dated with
    neither a real date, the epoch nor nothing. A config changed with no entry
    and no layer still carries its base's date, which then dates the content,
    whatever age its config is; so
    `_image_age_problems` uses a date from history only for an image listed
    under `image_age_history`, compares it only with another one, and asks it
    to be strictly newer. Only the epoch falls back; any other `created` that
    is no real date is refused as before, and so is a last entry with none.
    """
    created = config.get("created")
    try:
        return BuildDate(_build_date(created))
    except ValueError:
        if not _is_epoch(created):
            raise
    history = config.get("history")
    rootfs = config.get("rootfs")
    layers = rootfs.get("diff_ids") if isinstance(rootfs, dict) else None
    if not isinstance(history, list) or not isinstance(layers, list):
        raise ValueError(
            f"no real build date in the image (created {created}, and no "
            "history and layers to date it by)"
        )
    if not all(
        isinstance(entry, dict) and isinstance(entry.get("empty_layer", False), bool)
        for entry in history
    ):
        raise ValueError(
            f"no real build date in the image (created {created}, and a "
            "history entry that is not a map with a boolean empty_layer)"
        )
    entered = sum(1 for entry in history if not entry.get("empty_layer", False))
    if entered != len(layers):
        raise ValueError(
            f"no real build date in the image (created {created}, and its "
            f"history accounts for {entered} of its {len(layers)} layers, so "
            "its last entry may be a base image's)"
        )
    stamped = history[-1].get("created") if history else None
    try:
        last = _build_date(stamped)
    except ValueError:
        raise ValueError(
            f"no real build date in the image (created {created}, and its "
            f"last history entry's {stamped!r})"
        ) from None
    for entry in history[:-1]:
        stamp = entry.get("created")
        if stamp is None or _is_epoch(stamp):
            # An undated or epoch step says nothing about order.
            continue
        try:
            earlier = _build_date(stamp)
        except ValueError:
            raise ValueError(
                f"no real build date in the image (created {created}, and an "
                f"earlier history entry's {stamp!r})"
            ) from None
        if earlier > last:
            raise ValueError(
                f"no real build date in the image (created {created}, and its "
                f"history is out of order: an entry from {earlier:%Y-%m-%d} "
                f"comes before its last, from {last:%Y-%m-%d})"
            )
    return BuildDate(last, from_history=True)


def _image_created(image: str, digest: str) -> BuildDate:
    """When the linux/amd64 image behind one digest was built."""
    host, repository = _registry_and_repository(image)
    try:
        manifest = json.loads(
            _registry_get(host, repository, f"manifests/{digest}", MANIFEST_TYPES)
        )
        if "manifests" in manifest:
            chosen = next(
                (
                    entry["digest"]
                    for entry in manifest["manifests"]
                    if (entry.get("platform") or {}).get("os") == "linux"
                    and entry["platform"].get("architecture") == "amd64"
                ),
                None,
            )
            if chosen is None:
                raise ValueError("no linux/amd64 image behind the digest")
            manifest = json.loads(
                _registry_get(host, repository, f"manifests/{chosen}", MANIFEST_TYPES)
            )
        config = json.loads(
            _registry_get(
                host, repository, f"blobs/{manifest['config']['digest']}", "*/*"
            )
        )
        return _config_date(config)
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"unexpected answer from the registry: {error!r}") from error


def _utc_now() -> datetime:
    """The time of the check, a function of its own so a test can set it.

    `timezone.utc` rather than `datetime.UTC`, which is Python 3.11 on: the
    composite action runs the runner's own `python3`.
    """
    return datetime.now(timezone.utc)  # noqa: UP017


def _image_age_problems(
    bumps: list[ImageBump], history_trusted: tuple[str, ...] = ()
) -> list[str]:
    """Refuse a bump whose new image was built before the one it replaces.

    A build dated by its history is compared only for an image listed in
    `history_trusted` (`image_age_history`): a build that changed its config
    alone, adding no layer and no entry, carries its base image's date, and
    only a person can vouch that an image's publisher does not.
    """
    trusted = {_registry_and_repository(name) for name in history_trusted}
    problems: list[str] = []
    latest = _utc_now() + IMAGE_AGE_FUTURE
    deadline = time.monotonic() + IMAGE_AGE_BUDGET
    for index, bump in enumerate(bumps):
        if time.monotonic() > deadline:
            problems.append(
                f"the registry lookups ran past {IMAGE_AGE_BUDGET}s with "
                f"{len(bumps) - index} image pin(s) unchecked, so they are not "
                "graded as pins"
            )
            break
        try:
            was = _image_created(bump.image, bump.old)
            now = _image_created(bump.image, bump.new)
        except (OSError, ValueError) as error:
            problems.append(
                f"{bump.path}: could not confirm {bump.image}'s build dates "
                f"with its registry ({error}), so the bump is not graded as a pin"
            )
            continue
        if (now.from_history or was.from_history) and (
            _registry_and_repository(bump.image) not in trusted
        ):
            problems.append(
                f"{bump.path}: {bump.image}'s `created` is the epoch, so only "
                "its history could date it, and image_age_history does not "
                "list it"
            )
        elif now.from_history != was.from_history:
            # A history date may be a base image's, so it cannot be set
            # against a real `created`: either way round, a downgrade could
            # pass for an update.
            problems.append(
                f"{bump.path}: one of {bump.image}'s two builds is dated by "
                "`created` and the other by its history (its `created` is the "
                "epoch), so they cannot be compared"
            )
        elif max(now.when, was.when) > latest:
            # A date in the future would order above every real build, so a
            # decoy stamped ahead would pass for an update.
            # Written in its own zone: one late in year 9999 with a negative
            # offset would overflow on the way to UTC.
            ahead = max(now.when, was.when)
            problems.append(
                f"{bump.path}: one of {bump.image}'s two builds is dated "
                f"{ahead.isoformat()}, more than a day after this check, so its "
                "date cannot be trusted"
            )
        elif now.when < was.when:
            problems.append(
                f"{bump.path}: moves {bump.image} to a build from "
                f"{now.when:%Y-%m-%d}, older than the current one from "
                f"{was.when:%Y-%m-%d}. "
                "A newer tag on an older image is a decoy, not an update"
            )
        elif now.when == was.when and now.from_history:
            # Two builds dated alike by history may both be dated by their
            # base image's last step, so their order is unknown.
            problems.append(
                f"{bump.path}: {bump.image}'s two builds are dated alike, "
                f"{now.when:%Y-%m-%d}, by their history (`created` is the "
                "epoch), so which is newer cannot be told"
            )
    return problems


def _grammars(entries: list) -> tuple[Grammar, ...]:
    """Read a grammar list, where each entry is a name or a {name, when} map."""
    out: list[Grammar] = []
    for entry in entries:
        if isinstance(entry, str):
            out.append(Grammar(name=entry))
        elif isinstance(entry, dict) and "name" in entry:
            out.append(
                Grammar(
                    name=str(entry["name"]),
                    when=str(entry.get("when", "always")),
                )
            )
        else:
            sys.exit(
                "pin-only: a grammar entry must be a name or a mapping with "
                f"`name`, got: {entry!r}"
            )
    return tuple(out)


def _require_yaml():
    try:
        import yaml
    except ModuleNotFoundError:  # pragma: no cover - environment dependent
        sys.exit(
            "pin-only: PyYAML is required to read a configuration file. "
            "Install python3-yaml, or pass the configuration with flags."
        )
    return yaml


def load_config(
    path: Path | None,
    repo_root: Path,
    overrides: dict[str, object] | None = None,
) -> Config:
    """Build a Config from a YAML file, then apply flag overrides key by key.

    A missing file is only an error when it was named explicitly. The default
    location being absent means "this repository configures everything by
    flag", which is a legitimate way to use this.
    """
    data: dict[str, object] = {}
    if path is not None:
        if path.is_file():
            data = _require_yaml().safe_load(path.read_text(encoding="utf-8")) or {}
            if not isinstance(data, dict):
                sys.exit(f"pin-only: {path} does not contain a YAML mapping.")
        elif overrides is None or "config_was_explicit" in (overrides or {}):
            sys.exit(f"pin-only: no such configuration file: {path}")

    rules: list[PathRule] = []
    for raw in data.get("rules", []) or []:
        if not isinstance(raw, dict) or "path" not in raw:
            sys.exit("pin-only: every entry under `rules` needs a `path`.")
        rules.append(
            PathRule(
                match=str(raw["path"]),
                grammars=_grammars(raw.get("grammars", []) or []),
                raw=bool(raw.get("raw", False)),
            )
        )

    arg_sources: list[ArgSource] = []
    for raw in data.get("arg_sources", []) or []:
        if not isinstance(raw, dict) or "file" not in raw:
            sys.exit("pin-only: every entry under `arg_sources` needs a `file`.")
        arg_sources.append(
            ArgSource(
                file=str(raw["file"]),
                annotations=tuple(str(a) for a in raw.get("annotations", []) or []),
            )
        )

    image_age = data.get("image_age", False)
    if not isinstance(image_age, bool):
        sys.exit(f"pin-only: image_age must be true or false, got: {image_age!r}")

    image_age_history = data.get("image_age_history")
    if image_age_history is None:
        image_age_history = []
    if not isinstance(image_age_history, list) or not all(
        isinstance(name, str) and IMAGE_NAME.match(name) for name in image_age_history
    ):
        sys.exit(
            "pin-only: image_age_history must list image names, without a tag "
            f"or digest, got: {image_age_history!r}"
        )

    config = Config(
        allowed_paths=tuple(data.get("allowed_paths", []) or []),
        default_grammars=_grammars(data.get("default_grammars", []) or []),
        rules=tuple(rules),
        arg_sources=tuple(arg_sources),
        repo_root=repo_root,
        image_age=image_age,
        image_age_history=tuple(image_age_history),
    )

    for key, value in (overrides or {}).items():
        if key == "allowed_paths" and value:
            config = replace(config, allowed_paths=tuple(value))
        elif key == "default_grammars" and value:
            config = replace(config, default_grammars=_grammars(list(value)))
        elif key == "image_age" and value:
            config = replace(config, image_age=True)

    _validate(config)
    return config


def _validate(config: Config) -> None:
    """Refuse a configuration that would grade less than it looks like it does."""
    if not config.allowed_paths:
        sys.exit(
            "pin-only: no allowed_paths configured, so every diff would be "
            "refused. Set them in the configuration file or with --allowed-path."
        )
    named = {g.name for g in config.default_grammars}
    for rule in config.rules:
        named |= {g.name for g in rule.grammars}
    unknown = sorted(named - set(GRAMMARS))
    if unknown:
        sys.exit(
            "pin-only: unknown grammar(s): "
            + ", ".join(unknown)
            + ". Known: "
            + ", ".join(sorted(GRAMMARS))
        )
    # A file level grammar has nothing to share a rule with: the file is not
    # read line by line at all, so any other grammar beside it would look
    # configured and grade nothing.
    if any(g.name == HASH_LOCKED for g in config.default_grammars):
        sys.exit(
            f"pin-only: {HASH_LOCKED} grades a whole file, so it belongs in a "
            "`rules` entry for that path, not in default_grammars."
        )
    for rule in config.rules:
        names = [g.name for g in rule.grammars]
        if HASH_LOCKED in names and (len(names) > 1 or rule.raw):
            sys.exit(
                f"pin-only: {HASH_LOCKED} grades a whole file, so it has to be "
                f"the only grammar of its rule, without `raw` ({rule.match})."
            )
    for grammar in config.default_grammars + tuple(
        g for rule in config.rules for g in rule.grammars
    ):
        if grammar.when not in {"always", "outside_block_scalar"}:
            sys.exit(
                f"pin-only: grammar {grammar.name!r} has when={grammar.when!r}; "
                "expected 'always' or 'outside_block_scalar'."
            )


# The configuration the module-level helpers read when none is passed in.
_ACTIVE = Config()


def _line_indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _block_scalar_floor(line: str) -> int:
    """The indentation a block scalar opened on `line` has to exceed.

    For `key: |` that is the key's own column. After a sequence marker,
    `- name: |`, it is still the key's column rather than the dash's: YAML
    reads a line starting at that column as the key's sibling, not as
    scalar content (confirmed with PyYAML), so a step's `uses:` beside a
    `- name: |` is ordinary structure. Only when the sequence item itself
    is the scalar, `- |` or `- &body |`, is the dash the floor. Properties
    leading a compact mapping, `- &step name: |`, belong to the mapping,
    which starts where they do, so they are skipped before deciding.
    """
    column = _line_indent(line)
    rest = line[column:]
    while True:
        marker = SEQUENCE_MARKER.match(rest)
        if not marker:
            return column
        after = rest[marker.end() :]
        value = after[NODE_PROPERTIES.match(after).end() :]
        if not value or value[0] in "|>":
            return column
        column += marker.end()
        rest = after


def _standalone_floor() -> int:
    """The floor of a block scalar whose indicator stands alone on its line.

    None at all: every later line in the file counts as its content. Which
    node owns a lone indicator, and so where its content may start, depends
    on lines above it (a bare `- &body`, a property on a line of its own, an
    explicit indentation digit measured from that owner), and each attempt
    to derive it from them was found to under-mark some valid YAML, fuzzed
    against PyYAML. No workflow here uses a lone indicator, so treating the
    rest of the file as content costs nothing today and only ever refuses
    more: a pin below one waits for a person.
    """
    return -1


def _block_scalar_lines(lines: list[str]) -> list[bool]:
    """Mark every line of a whole YAML file as inside a block scalar or not.

    Walks the file top to bottom. After a line opening a block scalar,
    every following line that is blank or indented deeper than the opener
    is that scalar's literal content, until a non-blank line at or below
    the opener's own indentation closes it. Content is never read as an
    opener itself, which three lines of diff context never could
    guarantee: a `uses:` nested under an `if` inside a `run: |` block is
    content here, however deep. A line that merely looks like an opener
    marks what follows as content, which only ever refuses more; comment
    lines are the exception and are skipped (see below).
    """
    marks: list[bool] = []
    floor: int | None = None
    for line in lines:
        if floor is not None:
            if not line.strip() or _line_indent(line) > floor:
                marks.append(True)
                continue
            floor = None
        marks.append(False)
        # Outside a scalar, a line starting with `#` is a comment, never an
        # opener: reading `# note: |` as one would mark what follows as its
        # content, and a real opener among those lines would go unseen.
        # Fuzzing against PyYAML found exactly that.
        if line.lstrip().startswith("#"):
            continue
        if BLOCK_SCALAR_OPENER.search(line):
            floor = _block_scalar_floor(line)
        elif STANDALONE_INDICATOR.match(line):
            floor = _standalone_floor()
    return marks


def _git_blob_id(data: bytes) -> str:
    # git's own object id, recomputed to compare against the diff's `index`
    # line. It identifies a file version rather than guarding one: what
    # actually holds `_apply_hunks` honest is that every context and removed
    # line must match the base, which no hash collision can fake.
    header = b"blob %d\0" % len(data)
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()


def _base_lines(path: str, blob: str) -> list[str] | None:
    """The file's base side read from the checkout, or None if it is not
    provably the same file the diff was taken against.

    coderabbit-gate.yml checks out the default branch, never the pull
    request's head, so this reads the file as it stands on main. That is
    the diff's own base only while main has not moved the file since the
    pull request branched, which is what comparing the git blob id against
    the diff's `index` line proves. If main has moved it, or the path
    leaves the checkout, the answer is None and every pin in the file is
    refused.
    """
    root = _ACTIVE.repo_root.resolve()
    target = (root / path).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        return None
    data = target.read_bytes()
    if not _git_blob_id(data).startswith(blob):
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _apply_hunks(
    base: list[str], hunks: list[tuple[re.Match[str], list[str]]]
) -> list[str] | None:
    """Rebuild the file's head side from its base and the diff's hunks.

    Every context and removed line has to match the base where the hunk
    header says it sits, every hunk has to land where its header says it
    does on the head side too, and each hunk body has to carry exactly the
    line counts its header declares on both sides. Any disagreement means
    the diff and the base are not describing the same file, or the diff
    was cut short, and the answer is None.
    """
    head: list[str] = []
    cursor = 0
    for header, body in hunks:
        old_len = int(header.group("old_len") or 1)
        new_len = int(header.group("new_len") or 1)
        start = int(header.group("old_start")) - (1 if old_len else 0)
        if start < cursor:
            return None
        head.extend(base[cursor:start])
        if len(head) != int(header.group("new_start")) - (1 if new_len else 0):
            return None
        position = start
        added = 0
        for line in body:
            tag, content = (line[:1], line[1:]) if line else (" ", "")
            if tag in (" ", "-"):
                if position >= len(base) or base[position] != content:
                    return None
                position += 1
                if tag == " ":
                    head.append(content)
                    added += 1
            elif tag == "+":
                head.append(content)
                added += 1
            elif tag != "\\":
                return None
        if position - start != old_len or added != new_len:
            return None
        cursor = position
    head.extend(base[cursor:])
    return head


def _whole_file_block_scalars(
    diff_lines: list[str],
) -> dict[str, tuple[list[bool], list[bool]]]:
    """Block scalar marks for each side of every workflow file whose base
    can be read whole and proven to be the diff's own.

    Keyed by path; each value holds the base side's marks and the head
    side's, indexed by line number minus one. A file missing from the
    result has every line treated as block scalar content, so any pin in it
    is refused (see `parse`). Only `.github/workflows/` is read, the one
    place `normalize` consults the answer.
    """
    return {
        path: (_block_scalar_lines(base), _block_scalar_lines(head))
        for path, (base, head) in _reconstructed_files(diff_lines).items()
        if path.startswith(".github/workflows/")
    }


def _reconstructed_files(
    diff_lines: list[str],
) -> dict[str, tuple[list[str], list[str]]]:
    """Both sides of every file whose base can be read and proven whole.

    A file is present only when its `index` line's blob id matches the copy in
    the checkout and its hunks apply cleanly, which is what says the diff and
    the base describe the same file. Everything else is absent, and each
    caller decides what an absent file means for it.
    """
    files: dict[str, tuple[str | None, list[tuple[re.Match[str], list[str]]]]] = {}
    path = None
    for line in diff_lines:
        header = FILE_HEADER.match(line)
        if header:
            same = header.group("old") == header.group("new")
            path = header.group("new") if same else None
            if path is not None:
                files[path] = (None, [])
            continue
        if path is None:
            continue
        blob, hunks = files[path]
        hunk = HUNK_HEADER.match(line)
        if hunk:
            hunks.append((hunk, []))
        elif hunks:
            hunks[-1][1].append(line)
        else:
            index = INDEX_LINE.match(line)
            if index:
                files[path] = (index.group("old"), hunks)

    sides: dict[str, tuple[list[str], list[str]]] = {}
    for path, (blob, hunks) in files.items():
        if not blob or not hunks or not blob.strip("0"):
            continue
        base = _base_lines(path, blob)
        if base is None:
            continue
        head = _apply_hunks(base, hunks)
        if head is None:
            continue
        sides[path] = (base, head)
    return sides


def normalize(
    line: str,
    path: str = "",
    in_block_scalar: bool = False,
    config: Config | None = None,
) -> str:
    """Reduce a line to everything about it that a version bump may not change."""
    cfg = config if config is not None else _ACTIVE
    rule = cfg.rule_for(path)

    # A rule marked `raw` grades its file by exact text. That is the strictest
    # setting, not the loosest: nothing is normalized, so any edit at all
    # inside that file is a structural mismatch.
    if rule is not None and rule.raw:
        return line

    grammars = rule.grammars if rule is not None else cfg.default_grammars
    for grammar in grammars:
        if grammar.applies(in_block_scalar):
            line = GRAMMARS[grammar.name](line, cfg)
    return line


def parse(diff: str) -> tuple[dict[str, tuple[Counter, Counter]], list[str]]:
    """Group removed and added lines by file, and collect structural changes."""
    changes: dict[str, tuple[Counter, Counter]] = {}
    structural: list[str] = []
    path = None
    in_hunk = False
    # Whole-file marks where the base could be proven, and each side's
    # current line number (zero based) to look a line up in them by. With no
    # marks, every line counts as block scalar content: three lines of diff
    # context cannot prove a line sits outside a `run: |` body, and judging
    # from them was a documented gap (a `uses:` line under an `if` inside
    # one read as a step). A workflow diff whose base cannot be proven is
    # therefore refused, and waits for the dependency bot to rebase it onto
    # main, where it can be.
    diff_lines = diff.splitlines()
    whole_file = _whole_file_block_scalars(diff_lines)
    marks = None
    old_number = new_number = 0

    for line in diff_lines:
        header = FILE_HEADER.match(line)
        if header:
            old, new = header.group("old"), header.group("new")
            path = new
            in_hunk = False
            marks = whole_file.get(path) if old == new else None
            # Refused as a whole, not only by withholding pin normalization
            # from its lines: a workflow also carries pins no block scalar
            # check guards (a pip pin in a `run:` step, say), and none of
            # them is graded without a proven base.
            if marks is None and path.startswith(".github/workflows/"):
                structural.append(
                    f"{path}: its base on main could not be proven to be this "
                    "diff's, so nothing in it is graded as a pin until the "
                    "branch is rebased onto main"
                )
            changes.setdefault(path, (Counter(), Counter()))
            if old != new:
                structural.append(f"{old} renamed to {new}")
            continue

        if line.startswith("@@"):
            in_hunk = True
            hunk = HUNK_HEADER.match(line)
            if hunk:
                old_number = int(hunk.group("old_start")) - 1
                new_number = int(hunk.group("new_start")) - 1
            else:
                marks = None
            continue

        # Everything between a file header and its first hunk is preamble: the
        # index line, the ---/+++ pair, and any mode line. Recognizing those
        # only here is what stops a content line impersonating one. Inside a
        # hunk, `+++foo` is an added line reading `++foo`, and skipping it as
        # a file header would drop it from the comparison, which fails open.
        if not in_hunk:
            if line.startswith(
                ("new file ", "deleted file ", "old mode ", "new mode ")
            ):
                structural.append(f"{path}: {line.strip()}")
            continue

        if path is None:
            continue

        # `True` when the marks are missing, but only for the files the marks
        # are computed for at all. _whole_file_block_scalars only reads
        # `.github/workflows/`, so for every other path the absence of marks
        # means "not a file with block scalars in it", not "could not tell".
        # Defaulting those to True said the opposite, and a configuration whose
        # grammars are all `outside_block_scalar` then normalized nothing
        # outside a workflow: a plain `rev:` bump in .pre-commit-config.yaml was
        # refused under examples/devcontainer-images.yml while passing under
        # examples/rsync-crypt.yml. Safe, in that it refuses rather than
        # approves, and still wrong: the lane the file exists to permit stopped
        # working.
        graded_for_scalars = path.startswith(".github/workflows/")

        if line.startswith("-"):
            content = line[1:]
            in_scalar = marks[0][old_number] if marks else graded_for_scalars
            changes[path][0][normalize(content, path, in_scalar)] += 1
            old_number += 1
        elif line.startswith("+"):
            content = line[1:]
            in_scalar = marks[1][new_number] if marks else graded_for_scalars
            changes[path][1][normalize(content, path, in_scalar)] += 1
            new_number += 1
        elif line.startswith(" ") or line == "":
            # An unchanged context line: not compared itself, but it moves
            # both sides' line numbers along.
            old_number += 1
            new_number += 1

    return changes, structural


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="pin-only",
        description="Refuse a unified diff that changes anything but a dependency pin.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="YAML configuration (default: .github/pin-only.yml under --repo-root)",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path("."),
        help="Repository root the configuration's paths resolve against.",
    )
    parser.add_argument(
        "--allowed-path",
        action="append",
        default=[],
        dest="allowed_paths",
        help="Override allowed_paths. Repeatable.",
    )
    parser.add_argument(
        "--grammar",
        action="append",
        default=[],
        dest="default_grammars",
        help="Override default_grammars. Repeatable.",
    )
    parser.add_argument(
        "--image-age",
        action="store_true",
        help="Refuse an image pin bump to an older build, asking each registry.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    global _ACTIVE
    args = _parse_args(sys.argv[1:] if argv is None else argv)

    explicit = args.config is not None
    config_path = args.config or (args.repo_root / ".github" / "pin-only.yml")
    overrides: dict[str, object] = {
        "allowed_paths": args.allowed_paths,
        "default_grammars": args.default_grammars,
        "image_age": args.image_age,
    }
    if explicit:
        overrides["config_was_explicit"] = True
    _ACTIVE = load_config(config_path, args.repo_root, overrides)

    diff = sys.stdin.read()
    if not diff.strip():
        print("REFUSED: the diff is empty, so there is nothing to approve.")
        return 1

    changes, problems = parse(diff)

    # Output that parsed into nothing is not a clean bill of health. Truncated
    # output, a binary diff, or anything that arrives without a `diff --git`
    # header would otherwise leave the change set empty and read as "no
    # problems found", approving a diff nobody managed to read.
    if not changes:
        print("REFUSED: no file headers in the diff, so nothing could be checked.")
        return 1

    for path in changes:
        if not path.startswith(_ACTIVE.allowed_paths):
            problems.append(f"{path}: not a dependency pin file")

    for path, (removed, added) in changes.items():
        if not removed and not added:
            problems.append(
                f"{path}: no readable changed lines, so nothing was checked"
            )

    problems.extend(_depinned_actions(diff.splitlines()))

    # Graded as whole files instead of line by line, and only once allowed:
    # a path outside the allowlist is refused already, and asking PyPI about
    # it would only spend a request.
    locked = {
        path
        for path in changes
        if path.startswith(_ACTIVE.allowed_paths) and _is_hash_locked(path, _ACTIVE)
    }
    problems.extend(_hash_locked_problems(diff.splitlines(), locked))

    for path, (removed, added) in changes.items():
        if path in locked:
            continue
        # Counter subtraction drops non-positive counts, so each direction has
        # to be asked separately to see both halves of a mismatch.
        for line in removed - added:
            problems.append(f"{path}: removed a line that was not re-added: -{line}")
        for line in added - removed:
            problems.append(
                f"{path}: added a line that was not a version bump: +{line}"
            )

    # Asked last and only of a diff that is otherwise pin-only, so a refused
    # diff spends no registry requests.
    if not problems and _ACTIVE.image_age:
        bumps, unidentified = _image_bumps(
            diff.splitlines(), {path for path in changes if path not in locked}
        )
        problems.extend(unidentified)
        problems.extend(_image_age_problems(bumps, _ACTIVE.image_age_history))

    if problems:
        print("REFUSED: this diff changes more than dependency pins.")
        for problem in problems:
            print(f"  {problem}")
        print(
            "\nNothing is broken. The automated approval is skipped and the pull "
            "request waits for a person, which is what should happen when a "
            "dependency bot reaches outside its lane."
        )
        return 1

    files = ", ".join(sorted(changes)) or "nothing"
    print(f"Pin-only diff confirmed: {files}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
