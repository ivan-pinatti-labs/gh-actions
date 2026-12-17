# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Ivan Pinatti
"""Tests for the image age check, which refuses a bump to an older build.

In process, like the hash locked tests, because the check asks each image's
registry and every request has to be stubbed: nothing in this suite touches
the network. The registry client is tested against canned answers in the
shapes Docker Hub, GHCR and Quay give.
"""

import email.message
import io
import json
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# E402: the import has to follow the sys.path line above.
import pin_only  # noqa: E402

OLD = "sha256:" + "1" * 64
NEW = "sha256:" + "2" * 64
OTHER = "sha256:" + "3" * 64

CONFIG = """\
allowed_paths:
  - versions.env
  - Dockerfile
image_age: {image_age}
image_age_history: {history}
rules:
  - path: versions.env
    grammars: [digest_strip, version]
  - path: Dockerfile
    grammars: [docker_image_pin]
"""


def _diff(*lines: str) -> str:
    # Joined rather than written as one string literal, since a diff's
    # context lines start with a single space.
    return "\n".join(lines) + "\n"


ENV_DIFF = _diff(
    "diff --git a/versions.env b/versions.env",
    "--- a/versions.env",
    "+++ b/versions.env",
    "@@ -1,3 +1,3 @@",
    " # renovate: depName=docker.io/linuxserver/mylar3 versioning=loose",
    f"-MYLAR_VERSION=v0.11.0-ls277@{OLD}",
    f"+MYLAR_VERSION=3ea9b997-ls249@{NEW}",
    " NGINX_VERSION=stable-alpine",
)

DOCKERFILE_DIFF = _diff(
    "diff --git a/Dockerfile b/Dockerfile",
    "--- a/Dockerfile",
    "+++ b/Dockerfile",
    "@@ -1,2 +1,2 @@",
    f"-FROM docker.io/library/alpine:3.23@{OLD}",
    f"+FROM docker.io/library/alpine:3.24@{NEW}",
    " RUN true",
)

MAY = datetime(2026, 5, 1, tzinfo=UTC)
OCTOBER = datetime(2026, 10, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def no_cached_tokens(monkeypatch):
    """Each test starts with no registry token cached by another."""
    monkeypatch.setattr(pin_only, "_TOKENS", {})


@pytest.fixture
def built(monkeypatch):
    """Stub the registry with a table of build dates, recording every query."""
    table: dict[tuple[str, str], object] = {}
    calls: list[tuple[str, str]] = []

    def fake(image: str, digest: str) -> pin_only.BuildDate:
        calls.append((image, digest))
        answer = table[(image, digest)]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, datetime):
            return pin_only.BuildDate(answer)
        return answer

    monkeypatch.setattr(pin_only, "_image_created", fake)
    table["calls"] = calls
    return table


MYLAR = "docker.io/linuxserver/mylar3"


def _run(monkeypatch, capsys, tmp_path, diff, image_age="true", *flags, history="[]"):
    (tmp_path / ".github").mkdir(exist_ok=True)
    (tmp_path / ".github" / "pin-only.yml").write_text(
        CONFIG.format(image_age=image_age, history=history)
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(diff))
    code = pin_only.main(["--repo-root", str(tmp_path), *flags])
    return code, capsys.readouterr().out


# ---------------------------------------------------------------------------
# The verdict
# ---------------------------------------------------------------------------


def test_refuses_a_bump_to_an_older_build(tmp_path, monkeypatch, capsys, built):
    image = "docker.io/linuxserver/mylar3"
    built[(image, OLD)] = OCTOBER
    built[(image, NEW)] = MAY

    code, out = _run(monkeypatch, capsys, tmp_path, ENV_DIFF)

    assert code == 1
    assert f"moves {image} to a build from 2026-05-01" in out
    assert "older than the current one from 2026-10-01" in out


@pytest.mark.parametrize("new", [OCTOBER, MAY], ids=["newer", "same"])
def test_accepts_a_bump_to_a_build_no_older(tmp_path, monkeypatch, capsys, built, new):
    built[("docker.io/linuxserver/mylar3", OLD)] = MAY
    built[("docker.io/linuxserver/mylar3", NEW)] = new

    code, out = _run(monkeypatch, capsys, tmp_path, ENV_DIFF)

    assert code == 0, out


NOW = datetime(2026, 11, 1, 12, tzinfo=UTC)


@pytest.fixture
def clock(monkeypatch):
    """Set the time of the check to NOW."""
    monkeypatch.setattr(pin_only, "_utc_now", lambda: NOW)


@pytest.mark.parametrize("side", ["new", "old"])
@pytest.mark.parametrize("history", [False, True], ids=["created", "history"])
def test_refuses_a_build_dated_more_than_a_day_ahead(
    tmp_path, monkeypatch, capsys, built, clock, side, history
):
    # A date in the future orders above every real build, so a decoy
    # stamped ahead would pass for an update.
    ahead = NOW + timedelta(days=1, seconds=1)
    dates = {"old": MAY, "new": ahead} if side == "new" else {"old": ahead, "new": MAY}
    built[(MYLAR, OLD)] = pin_only.BuildDate(dates["old"], from_history=history)
    built[(MYLAR, NEW)] = pin_only.BuildDate(dates["new"], from_history=history)

    code, out = _run(monkeypatch, capsys, tmp_path, ENV_DIFF, history=f"[{MYLAR}]")

    assert code == 1
    assert (
        f"one of {MYLAR}'s two builds is dated 2026-11-02T12:00:01+00:00, "
        "more than a day after this check"
    ) in out


def test_refuses_a_build_dated_at_the_end_of_the_calendar(
    tmp_path, monkeypatch, capsys, built, clock
):
    # Year 10000 in UTC, so it is reported in its own zone, not converted.
    last = pin_only._build_date("9999-12-31T23:59:59-01:00")
    built[(MYLAR, OLD)] = MAY
    built[(MYLAR, NEW)] = last

    code, out = _run(monkeypatch, capsys, tmp_path, ENV_DIFF)

    assert code == 1
    assert "is dated 9999-12-31T23:59:59-01:00, more than a day after" in out


@pytest.mark.parametrize(
    "new",
    [NOW, NOW + timedelta(hours=14), NOW + timedelta(days=1)],
    ids=["now", "fourteen hours ahead", "a day ahead"],
)
def test_accepts_a_build_dated_up_to_a_day_ahead(
    tmp_path, monkeypatch, capsys, built, clock, new
):
    built[(MYLAR, OLD)] = MAY
    built[(MYLAR, NEW)] = new

    code, out = _run(monkeypatch, capsys, tmp_path, ENV_DIFF)

    assert code == 0, out


def test_utc_now_is_the_time_in_utc():
    before = datetime.now(UTC)
    assert before <= pin_only._utc_now() <= datetime.now(UTC)


def test_refuses_builds_dated_alike_by_history(tmp_path, monkeypatch, capsys, built):
    image = "docker.io/linuxserver/mylar3"
    built[(image, OLD)] = pin_only.BuildDate(MAY, from_history=True)
    built[(image, NEW)] = pin_only.BuildDate(MAY, from_history=True)

    code, out = _run(monkeypatch, capsys, tmp_path, ENV_DIFF, history=f"[{MYLAR}]")

    assert code == 1
    assert f"{image}'s two builds are dated alike, 2026-05-01" in out


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (pin_only.BuildDate(MAY, from_history=True), pin_only.BuildDate(OCTOBER)),
        (pin_only.BuildDate(MAY), pin_only.BuildDate(OCTOBER, from_history=True)),
    ],
    ids=["old dated by history", "new dated by history"],
)
def test_refuses_builds_dated_by_different_fields(
    tmp_path, monkeypatch, capsys, built, old, new
):
    # The current build's history date may be its base's, so a July decoy
    # with a real `created` would pass for newer than an October build whose
    # history says May.
    image = "docker.io/linuxserver/mylar3"
    built[(image, OLD)] = old
    built[(image, NEW)] = new

    code, out = _run(monkeypatch, capsys, tmp_path, ENV_DIFF, history=f"[{MYLAR}]")

    assert code == 1
    assert f"one of {image}'s two builds is dated by `created`" in out


# The image as the pull request names it, and as the configuration might.
@pytest.mark.parametrize("listed", [MYLAR, "linuxserver/mylar3"])
def test_accepts_a_newer_build_dated_by_history(
    tmp_path, monkeypatch, capsys, built, listed
):
    built[(MYLAR, OLD)] = pin_only.BuildDate(MAY, from_history=True)
    built[(MYLAR, NEW)] = pin_only.BuildDate(OCTOBER, from_history=True)

    code, out = _run(monkeypatch, capsys, tmp_path, ENV_DIFF, history=f"[{listed}]")

    assert code == 0, out


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (pin_only.BuildDate(MAY, from_history=True), pin_only.BuildDate(OCTOBER)),
        (pin_only.BuildDate(MAY), pin_only.BuildDate(OCTOBER, from_history=True)),
        (
            pin_only.BuildDate(MAY, from_history=True),
            pin_only.BuildDate(OCTOBER, from_history=True),
        ),
    ],
    ids=["old dated by history", "new dated by history", "both"],
)
@pytest.mark.parametrize(
    "history", ["[]", "[docker.io/linuxserver/sonarr]", "null"], ids=str
)
def test_refuses_a_history_date_for_an_image_not_listed(
    tmp_path, monkeypatch, capsys, built, old, new, history
):
    # A build that changed its config alone carries its base image's date,
    # so only a person can say an image's history is to be trusted.
    built[(MYLAR, OLD)] = old
    built[(MYLAR, NEW)] = new

    code, out = _run(monkeypatch, capsys, tmp_path, ENV_DIFF, history=history)

    assert code == 1
    assert f"{MYLAR}'s `created` is the epoch" in out
    assert "image_age_history does not list it" in out


@pytest.mark.parametrize(
    "history",
    [
        "docker.io/library/ubuntu",
        "[1]",
        '[""]',
        "[docker.io/library/ubuntu:26.04]",
        "[ubuntu@sha256:abc]",
        "false",
        "0",
        '""',
        "{}",
        '["ubuntu:26.04/"]',
        '[" "]',
        '["library//ubuntu"]',
        '["Ubuntu"]',
        '["docker.io/library/ubuntu/"]',
        '["a..b/ubuntu"]',
        '["a.-b/ubuntu"]',
        '["a-.b/ubuntu"]',
        '[".a/ubuntu"]',
    ],
    ids=[
        "not a list",
        "not a name",
        "empty name",
        "a tag",
        "a digest",
        "false",
        "zero",
        "empty string",
        "empty map",
        "a tag before a slash",
        "a space",
        "an empty component",
        "uppercase",
        "a trailing slash",
        "an empty registry label",
        "a registry label starting with a hyphen",
        "a registry label ending with a hyphen",
        "a registry starting with a dot",
    ],
)
def test_refuses_an_image_age_history_that_is_not_names(
    tmp_path, monkeypatch, capsys, history
):
    with pytest.raises(SystemExit, match="image_age_history must list image names"):
        _run(monkeypatch, capsys, tmp_path, ENV_DIFF, history=history)


@pytest.mark.parametrize(
    "name", ["localhost:5000/base", "registry.example:5000/base", "a-b.c/base"]
)
def test_image_age_history_allows_a_registry_and_port(
    tmp_path, monkeypatch, capsys, built, name
):
    built[(MYLAR, OLD)] = MAY
    built[(MYLAR, NEW)] = OCTOBER

    code, out = _run(monkeypatch, capsys, tmp_path, ENV_DIFF, history=f"[{name}]")

    assert code == 0, out


def test_reads_the_image_from_the_line_when_it_names_one(
    tmp_path, monkeypatch, capsys, built
):
    built[("docker.io/library/alpine", OLD)] = MAY
    built[("docker.io/library/alpine", NEW)] = OCTOBER

    code, out = _run(monkeypatch, capsys, tmp_path, DOCKERFILE_DIFF)

    assert code == 0, out
    assert built["calls"] == [
        ("docker.io/library/alpine", OLD),
        ("docker.io/library/alpine", NEW),
    ]


@pytest.mark.parametrize("error", [OSError("unreachable"), ValueError("no date")])
def test_refuses_when_the_registry_cannot_confirm(
    tmp_path, monkeypatch, capsys, built, error
):
    built[("docker.io/linuxserver/mylar3", OLD)] = error

    code, out = _run(monkeypatch, capsys, tmp_path, ENV_DIFF)

    assert code == 1
    assert "could not confirm docker.io/linuxserver/mylar3's build dates" in out


def test_refuses_the_pins_left_when_the_budget_runs_out(monkeypatch, built):
    clock = iter([0, 0, pin_only.IMAGE_AGE_BUDGET + 1])
    monkeypatch.setattr(pin_only.time, "monotonic", lambda: next(clock))
    built[("a", OLD)] = MAY
    built[("a", NEW)] = OCTOBER
    bumps = [
        pin_only.ImageBump("Makefile", "a", OLD, NEW),
        pin_only.ImageBump("Makefile", "b", OLD, NEW),
    ]

    problems = pin_only._image_age_problems(bumps)

    assert problems == [
        f"the registry lookups ran past {pin_only.IMAGE_AGE_BUDGET}s with 1 "
        "image pin(s) unchecked, so they are not graded as pins"
    ]


def test_off_unless_asked(tmp_path, monkeypatch, capsys, built):
    code, out = _run(monkeypatch, capsys, tmp_path, ENV_DIFF, "false")

    assert code == 0, out
    assert built["calls"] == []


def test_the_flag_turns_it_on(tmp_path, monkeypatch, capsys, built):
    built[("docker.io/linuxserver/mylar3", OLD)] = OCTOBER
    built[("docker.io/linuxserver/mylar3", NEW)] = MAY

    code, out = _run(monkeypatch, capsys, tmp_path, ENV_DIFF, "false", "--image-age")

    assert code == 1
    assert "older than the current one" in out


def test_a_diff_already_refused_asks_no_registry(tmp_path, monkeypatch, capsys, built):
    diff = ENV_DIFF.replace("+MYLAR_VERSION=", "+MYLAR_IMAGE=")

    code, _ = _run(monkeypatch, capsys, tmp_path, diff)

    assert code == 1
    assert built["calls"] == []


def test_refuses_an_image_age_that_is_not_a_boolean(tmp_path, monkeypatch, capsys):
    with pytest.raises(SystemExit, match="image_age must be true or false"):
        _run(monkeypatch, capsys, tmp_path, ENV_DIFF, '"yes"')


# ---------------------------------------------------------------------------
# Which pins a diff moves
# ---------------------------------------------------------------------------


def _bumps(diff: str, paths=("versions.env", "Dockerfile", "Makefile")):
    return pin_only._image_bumps(diff.splitlines(), set(paths))


def test_refuses_a_run_of_unequal_length_holding_a_pin():
    diff = _diff(
        "diff --git a/Dockerfile b/Dockerfile",
        "@@ -1,2 +1,1 @@",
        f"-FROM ghcr.io/a/one:1@{OLD}",
        "-RUN true",
        f"+FROM ghcr.io/a/one:2@{NEW}",
    )
    bumps, problems = _bumps(diff)

    assert bumps == []
    assert problems == [
        "Dockerfile: a run of 2 removed and 1 added lines holds an image pin, "
        "so its old and new image cannot be paired"
    ]


def test_a_removed_line_reading_like_a_file_header_stays_in_its_run():
    # `-- x` removed reads `--- x` in the diff, which outside a hunk would be
    # a file header line.
    diff = _diff(
        "diff --git a/Dockerfile b/Dockerfile",
        "--- a/Dockerfile",
        "+++ b/Dockerfile",
        "@@ -1,2 +1,2 @@",
        f"-FROM ghcr.io/a/one:1@{OLD}",
        "--- x",
        f"+FROM ghcr.io/a/one:2@{NEW}",
        "+-- x",
    )
    bumps, problems = _bumps(diff)

    assert problems == []
    assert [(b.image, b.new) for b in bumps] == [("ghcr.io/a/one", NEW)]


def test_pairs_each_pin_in_a_run_with_its_replacement():
    diff = f"""\
diff --git a/Dockerfile b/Dockerfile
@@ -1,2 +1,2 @@
-FROM ghcr.io/a/one:1@{OLD}
-FROM quay.io/b/two:1@{OLD}
+FROM ghcr.io/a/one:2@{NEW}
+FROM quay.io/b/two:2@{OTHER}
"""
    bumps, problems = _bumps(diff)

    assert problems == []
    assert [(b.image, b.old, b.new) for b in bumps] == [
        ("ghcr.io/a/one", OLD, NEW),
        ("quay.io/b/two", OLD, OTHER),
    ]


def test_a_removed_line_after_an_added_one_starts_a_new_pair():
    diff = f"""\
diff --git a/Makefile b/Makefile
@@ -1,2 +1,2 @@
-A ?= alpine:1@{OLD}
+A ?= alpine:2@{NEW}
-B ?= ghcr.io/x/y@{OLD}
+B ?= ghcr.io/x/y@{OTHER}
"""
    bumps, _ = _bumps(diff)

    assert [(b.image, b.new) for b in bumps] == [
        ("alpine", NEW),
        ("ghcr.io/x/y", OTHER),
    ]


def test_skips_lines_without_a_moved_digest_and_files_not_asked_about():
    diff = f"""\
diff --git a/Dockerfile b/Dockerfile
@@ -1,3 +1,3 @@
-ARG TOOL_VERSION=1.0
+ARG TOOL_VERSION=1.1
-FROM alpine:3@{OLD}
+FROM alpine:3@{OLD}
diff --git a/other.env b/other.env
--- a/other.env
+++ b/other.env
@@ -1 +1 @@
-FROM alpine:3@{OLD}
+FROM alpine:4@{NEW}
"""
    assert _bumps(diff) == ([], [])


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (f"X=@{OLD}", f"X=@{NEW}"),
        (f"X=a:1@{OLD}", f"X=a:2@{NEW} b:2@{OTHER}"),
    ],
    ids=["no image", "a second image"],
)
def test_refuses_a_pin_whose_image_it_cannot_tell(old, new):
    diff = f"""\
diff --git a/Makefile b/Makefile
@@ -1 +1 @@
-{old}
+{new}
"""
    bumps, problems = _bumps(diff)

    assert bumps == []
    assert problems == [f"Makefile: could not tell which image this pin is: +{new}"]


def test_an_annotation_only_names_the_pin_directly_below_it():
    diff = _diff(
        "diff --git a/versions.env b/versions.env",
        "@@ -1,4 +1,4 @@",
        " # renovate: depName=docker.io/a/b",
        " A_VERSION=1",
        f"-B_VERSION=x:1@{OLD}",
        f"+B_VERSION=x:2@{NEW}",
    )
    bumps, _ = _bumps(diff)

    assert [b.image for b in bumps] == ["x"]


# ---------------------------------------------------------------------------
# The registry client
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ("alpine", ("registry-1.docker.io", "library/alpine")),
        ("docker.io/alpine", ("registry-1.docker.io", "library/alpine")),
        (
            "dotenvlinter/dotenv-linter",
            ("registry-1.docker.io", "dotenvlinter/dotenv-linter"),
        ),
        (
            "docker.io/linuxserver/mylar3",
            ("registry-1.docker.io", "linuxserver/mylar3"),
        ),
        ("ghcr.io/hotio/whisparr", ("ghcr.io", "hotio/whisparr")),
        ("localhost/x", ("localhost", "x")),
    ],
)
def test_registry_and_repository(image, expected):
    assert pin_only._registry_and_repository(image) == expected


def _redirect(target: str) -> urllib.request.Request | None:
    request = urllib.request.Request(
        "https://registry.example/v2/x/blobs/y", headers={"Authorization": "Bearer t"}
    )
    handler = pin_only._NoAuthOnRedirect()
    return handler.redirect_request(request, None, 307, "Redirect", {}, target)


def test_a_redirect_to_another_host_drops_the_token():
    assert not _redirect("https://storage.example/blob").has_header("Authorization")


def test_a_redirect_on_the_same_host_keeps_the_token():
    assert _redirect("https://registry.example/other").has_header("Authorization")


def test_a_redirect_off_https_is_refused():
    with pytest.raises(ValueError, match="non https"):
        _redirect("http://storage.example/blob")


class _Response:
    def __init__(self, body: bytes):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return self.body


def test_fetch_sends_the_headers_through_the_opener(monkeypatch):
    seen = {}

    class Opener:
        def open(self, request, timeout):
            seen["accept"] = request.get_header("Accept")
            seen["timeout"] = timeout
            return _Response(b"body")

    monkeypatch.setattr(pin_only, "_OPENER", Opener())

    assert pin_only._fetch("https://x/y", {"Accept": "a/b"}) == b"body"
    assert seen == {"accept": "a/b", "timeout": pin_only.REGISTRY_TIMEOUT}


def _http_error(code: int, challenge: str = "") -> urllib.error.HTTPError:
    headers = email.message.Message()
    if challenge:
        headers["WWW-Authenticate"] = challenge
    return urllib.error.HTTPError("https://x", code, "error", headers, None)


CHALLENGE = (
    'Bearer realm="https://auth.example/token",service="registry.example",'
    'scope="repository:a/b:pull"'
)


def test_registry_get_answers_a_bearer_challenge(monkeypatch):
    requests = []

    def fake(url, headers):
        requests.append((url, headers.get("Authorization")))
        if url.startswith("https://auth.example/token?"):
            return json.dumps({"token": "t0k"}).encode()
        if headers.get("Authorization") is None:
            raise _http_error(401, CHALLENGE)
        return b"manifest"

    monkeypatch.setattr(pin_only, "_fetch", fake)

    assert (
        pin_only._registry_get("registry.example", "a/b", "manifests/x", "*/*")
        == b"manifest"
    )
    assert requests == [
        ("https://registry.example/v2/a/b/manifests/x", None),
        (
            "https://auth.example/token?service=registry.example"
            "&scope=repository%3Aa%2Fb%3Apull",  # cspell:disable-line
            None,
        ),
        ("https://registry.example/v2/a/b/manifests/x", "Bearer t0k"),
    ]


def test_registry_get_reuses_a_token_and_replaces_a_refused_one(monkeypatch):
    requests = []
    tokens = iter(["first", "second"])

    def fake(url, headers):
        auth = headers.get("Authorization")
        requests.append((url.rsplit("/", 1)[-1], auth))
        if url.startswith("https://auth.example/token?"):
            return json.dumps({"token": next(tokens)}).encode()
        if auth in (None, "Bearer expired"):
            raise _http_error(401, CHALLENGE)
        return b"ok"

    monkeypatch.setattr(pin_only, "_fetch", fake)

    for path in ("manifests/x", "blobs/y"):
        pin_only._registry_get("registry.example", "a/b", path, "*/*")
    pin_only._TOKENS[("registry.example", "a/b")] = "expired"
    pin_only._registry_get("registry.example", "a/b", "blobs/z", "*/*")

    challenged = [r for r in requests if r[0].startswith("token?")]
    assert len(challenged) == 2
    assert ("y", "Bearer first") in requests
    assert requests[-1] == ("z", "Bearer second")


def test_registry_get_needs_no_token_when_none_is_asked(monkeypatch):
    monkeypatch.setattr(pin_only, "_fetch", lambda url, headers: b"open")

    assert pin_only._registry_get("r", "a", "manifests/x", "*/*") == b"open"


def test_registry_get_raises_any_other_error(monkeypatch):
    def fake(url, headers):
        raise _http_error(404)

    monkeypatch.setattr(pin_only, "_fetch", fake)

    with pytest.raises(urllib.error.HTTPError):
        pin_only._registry_get("r", "a", "manifests/x", "*/*")


@pytest.mark.parametrize("key", ["token", "access_token"])
def test_bearer_token_reads_either_key(monkeypatch, key):
    monkeypatch.setattr(
        pin_only, "_fetch", lambda url, headers: json.dumps({key: "t"}).encode()
    )

    assert pin_only._bearer_token(CHALLENGE) == "t"


@pytest.mark.parametrize(
    ("challenge", "answer", "message"),
    [
        ('Basic realm="https://x"', {}, "unsupported registry challenge"),
        ('Bearer realm="http://auth.example/token"', {}, "realm is not https"),
        (CHALLENGE, {}, "carries no token"),
    ],
)
def test_bearer_token_refuses(monkeypatch, challenge, answer, message):
    monkeypatch.setattr(
        pin_only, "_fetch", lambda url, headers: json.dumps(answer).encode()
    )

    with pytest.raises(ValueError, match=message):
        pin_only._bearer_token(challenge)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-10-23T09:30:34Z", datetime(2026, 10, 23, 9, 30, 34, tzinfo=UTC)),
        (
            "2026-10-23T09:30:34.123456789Z",
            datetime(2026, 10, 23, 9, 30, 34, tzinfo=UTC),
        ),
        ("2026-10-23T11:30:34+02:00", datetime(2026, 10, 23, 9, 30, 34, tzinfo=UTC)),
    ],
)
def test_build_date(value, expected):
    assert pin_only._build_date(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        None,
        1,
        "yesterday",
        "1970-01-01T00:00:00Z",
        "2026-02-31T00:00:00Z",
        "2026-10-01T00:00:00+00:60",
        "2026-10-23T09:30:34Z\n",
        # The year in Arabic-Indic digits, which `\d` would take outside ASCII.
        "٢٠٢٦-10-23T09:30:34Z",
    ],
)
def test_build_date_refuses_what_is_not_a_real_date(value):
    with pytest.raises(ValueError, match="build date"):
        pin_only._build_date(value)


EPOCH = "1970-01-01T00:00:00Z"
BASE = "2026-10-25T10:26:07.097258483Z"
FINISHED = "2026-11-23T15:48:40.777644806Z"


def _history(*dates: object, empty: tuple[int, ...] = (), layers=None) -> dict:
    """A history dated `dates`, the entries at `empty` adding no layer.

    The layers are as many as the entries that add one, unless `layers` says.
    """
    entries = [
        {"created": date, **({"empty_layer": True} if index in empty else {})}
        for index, date in enumerate(dates)
    ]
    count = len(dates) - len(empty) if layers is None else layers
    return {
        "history": entries,
        "rootfs": {
            "type": "layers",
            "diff_ids": [f"sha256:{index}" for index in range(count)],
        },
    }


def _entries(*entries: object, layers: int) -> dict:
    return {
        "history": list(entries),
        "rootfs": {"diff_ids": [f"sha256:{index}" for index in range(layers)]},
    }


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (
            {"created": EPOCH, **_history(BASE, FINISHED)},
            pin_only.BuildDate(
                datetime(2026, 11, 23, 15, 48, 40, tzinfo=UTC), from_history=True
            ),
        ),
        (
            # Docker Hub's ubuntu: ARG and LABEL steps add no layer, one ADD
            # does, and CMD finishes the image.
            {"created": EPOCH, **_history(BASE, BASE, BASE, FINISHED, empty=(0, 1, 3))},
            pin_only.BuildDate(
                datetime(2026, 11, 23, 15, 48, 40, tzinfo=UTC), from_history=True
            ),
        ),
        (
            # An earlier step stamped with the epoch, or undated, says
            # nothing about order; `empty_layer: false` is a layer.
            {
                "created": EPOCH,
                **_entries(
                    {"created": EPOCH},
                    {"empty_layer": False},
                    {"created": FINISHED},
                    layers=3,
                ),
            },
            pin_only.BuildDate(
                datetime(2026, 11, 23, 15, 48, 40, tzinfo=UTC), from_history=True
            ),
        ),
        (
            {"created": "1970-01-01T00:00:00.000-00:00", **_history(FINISHED)},
            pin_only.BuildDate(
                datetime(2026, 11, 23, 15, 48, 40, tzinfo=UTC), from_history=True
            ),
        ),
        (
            {"created": "2026-10-23T09:30:34Z", **_history(BASE, FINISHED, layers=5)},
            pin_only.BuildDate(datetime(2026, 10, 23, 9, 30, 34, tzinfo=UTC)),
        ),
    ],
    ids=[
        "epoch, last entry read",
        "epoch, steps adding no layer",
        "epoch, earlier steps undated",
        "epoch with a fraction and -00:00",
        "real date, history not read",
    ],
)
def test_config_date(config, expected):
    assert pin_only._config_date(config) == expected


@pytest.mark.parametrize(
    "config",
    [
        {"created": EPOCH, **_entries(layers=0)},
        {"created": EPOCH, **_entries({}, layers=1)},
        # A base image's real date, followed by the derived image's own epoch
        # step: the base's date is not taken for this image's.
        {"created": EPOCH, **_history(BASE, EPOCH)},
        {"created": EPOCH, **_history("yesterday")},
        {"created": EPOCH, **_history("2026-10-01T00:00:00+00:60")},
        {"created": EPOCH, **_history(FINISHED + "\n")},
    ],
    ids=[
        "empty history",
        "undated entry",
        "epoch last entry after a dated base",
        "unreadable last entry",
        "last entry with an offset out of range",
        "last entry with a final newline",
    ],
)
def test_config_date_refuses_when_the_last_entry_has_no_real_date(config):
    with pytest.raises(ValueError, match="last history entry's"):
        pin_only._config_date(config)


@pytest.mark.parametrize(
    "config",
    [
        {"created": EPOCH},
        {"created": EPOCH, "history": None, "rootfs": {"diff_ids": []}},
        {"created": EPOCH, "history": [{"created": FINISHED}]},
        {"created": EPOCH, "history": [{"created": FINISHED}], "rootfs": []},
        {
            "created": EPOCH,
            "history": [{"created": FINISHED}],
            "rootfs": {"diff_ids": None},
        },
    ],
    ids=[
        "no history",
        "null history",
        "no rootfs",
        "rootfs not a map",
        "no layer list",
    ],
)
def test_config_date_refuses_with_no_history_and_layers(config):
    with pytest.raises(ValueError, match="no history and layers"):
        pin_only._config_date(config)


@pytest.mark.parametrize(
    "config",
    [
        # A layer added with no entry: the last entry is the base image's,
        # and says nothing about when this one was built.
        {"created": EPOCH, **_history(BASE, FINISHED, layers=3)},
        {"created": EPOCH, **_history(BASE, FINISHED, layers=1)},
    ],
    ids=["a layer with no entry", "an entry with no layer"],
)
def test_config_date_refuses_a_history_that_does_not_match_the_layers(config):
    with pytest.raises(ValueError, match=r"accounts for \d+ of its \d+ layers"):
        pin_only._config_date(config)


@pytest.mark.parametrize(
    "entries",
    [
        # Counted as layers, these would match two diff_ids.
        ("not an entry", {"created": FINISHED}),
        ({"created": FINISHED}, "not an entry"),
        ({"created": BASE}, {"created": FINISHED, "empty_layer": "true"}),
        ({"created": BASE}, {"created": FINISHED, "empty_layer": 1}),
        ({"created": BASE, "empty_layer": None}, {"created": FINISHED}),
    ],
    ids=[
        "not an entry, then a dated one",
        "a dated entry, then not an entry",
        "empty_layer a string",
        "empty_layer a number",
        "empty_layer null",
    ],
)
def test_config_date_refuses_a_history_entry_it_cannot_read(entries):
    with pytest.raises(ValueError, match="not a map with a boolean empty_layer"):
        pin_only._config_date({"created": EPOCH, **_entries(*entries, layers=2)})


@pytest.mark.parametrize(
    "earlier",
    ["garbage", "1999-01-01T00:00:00Z", "1970-01-01T00:00:00.5Z", 7],
    ids=["unreadable", "before 2000", "half a second past the epoch", "a number"],
)
def test_config_date_refuses_an_earlier_entry_with_no_real_date(earlier):
    # Only an absent or epoch date says nothing about order; anything else
    # that is no date leaves the order unchecked, so it is refused.
    with pytest.raises(ValueError, match="an earlier history entry's"):
        pin_only._config_date(
            {
                "created": EPOCH,
                **_entries({"created": earlier}, {"created": FINISHED}, layers=2),
            }
        )


def test_config_date_refuses_a_history_out_of_order():
    with pytest.raises(ValueError, match="out of order: an entry from 2026-11-23"):
        pin_only._config_date({"created": EPOCH, **_history(FINISHED, BASE)})


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"created": "2026-10-23T09:30:34+0000", **_history(FINISHED)},
        {"created": "1970-02-31T00:00:00Z", **_history(FINISHED)},
        {"created": "1999-01-01T00:00:00Z", **_history(FINISHED)},
        {"created": "1970-01-01T01:00:00+01:00", **_history(FINISHED)},
        {"created": "1970-01-01T01:00:00+00:60", **_history(FINISHED)},
        {"created": "1970-01-01T00:00:00.5Z", **_history(FINISHED)},
        {"created": EPOCH + "\n", **_history(FINISHED)},
    ],
    ids=[
        "no created",
        "unreadable created",
        "no such day",
        "pre-2000, not the epoch",
        "the epoch, written in another zone",
        "an offset out of range",
        "half a second past the epoch",
        "the epoch with a final newline",
    ],
)
def test_config_date_falls_back_only_from_the_epoch(config):
    # The refusal is `created`'s own, not the history's.
    with pytest.raises(ValueError, match=r"build date in the image \((?!created)"):
        pin_only._config_date(config)


def _registry(monkeypatch, objects: dict[str, object]) -> list[str]:
    asked = []

    def fake(host, repository, path, accept):
        asked.append(path)
        return json.dumps(objects[path]).encode()

    monkeypatch.setattr(pin_only, "_registry_get", fake)
    return asked


def test_image_created_reads_the_amd64_image_of_an_index(monkeypatch):
    asked = _registry(
        monkeypatch,
        {
            f"manifests/{OLD}": {
                "manifests": [
                    {
                        "digest": "arm",
                        "platform": {"os": "linux", "architecture": "arm64"},
                    },
                    {"digest": "attestation"},
                    {
                        "digest": "amd",
                        "platform": {"os": "linux", "architecture": "amd64"},
                    },
                ]
            },
            "manifests/amd": {"config": {"digest": "cfg"}},
            "blobs/cfg": {"created": "2026-10-23T09:30:34Z"},
        },
    )

    created = pin_only._image_created("docker.io/linuxserver/mylar3", OLD)

    assert created == pin_only.BuildDate(datetime(2026, 10, 23, 9, 30, 34, tzinfo=UTC))
    assert asked == [f"manifests/{OLD}", "manifests/amd", "blobs/cfg"]


def test_image_created_reads_a_single_image(monkeypatch):
    _registry(
        monkeypatch,
        {
            f"manifests/{OLD}": {"config": {"digest": "cfg"}},
            "blobs/cfg": {"created": "2021-11-29T03:51:34Z"},
        },
    )

    assert pin_only._image_created("alpine", OLD).when.year == 2021


def test_image_created_dates_an_epoch_stamped_image_by_its_last_step(monkeypatch):
    # The shape of Docker Hub's ubuntu:26.04: `created` is the epoch, the
    # history is dated.
    _registry(
        monkeypatch,
        {
            f"manifests/{OLD}": {"config": {"digest": "cfg"}},
            "blobs/cfg": {"created": EPOCH, **_history(BASE, FINISHED)},
        },
    )

    assert pin_only._image_created("docker.io/library/ubuntu", OLD) == (
        pin_only.BuildDate(
            datetime(2026, 11, 23, 15, 48, 40, tzinfo=UTC), from_history=True
        )
    )


@pytest.mark.parametrize(
    ("objects", "message"),
    [
        (
            {
                f"manifests/{OLD}": {
                    "manifests": [
                        {
                            "digest": "arm",
                            "platform": {"os": "linux", "architecture": "arm64"},
                        }
                    ]
                }
            },
            "no linux/amd64 image",
        ),
        ({f"manifests/{OLD}": {"layers": []}}, "unexpected answer"),
        ({f"manifests/{OLD}": []}, "unexpected answer"),
    ],
    ids=["no amd64", "no config", "not a mapping"],
)
def test_image_created_refuses_an_answer_it_cannot_read(monkeypatch, objects, message):
    _registry(monkeypatch, objects)

    with pytest.raises(ValueError, match=message):
        pin_only._image_created("alpine", OLD)
