#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""A release tag is signed and names the declared tagger.

  check-tag-identity.py config
  check-tag-identity.py object TAG
  check-tag-identity.py forge TAG --sha SHA (--repo OWNER/NAME | --tag-file FILE)
  check-tag-identity.py --self-test

The declared identity lives in scripts/release/release-tagger.json; a fork
replaces it with its own.

  config   the identity git would write into a new tag here is the declared one;
  object   the local TAG is an annotated tag by the declared tagger and
           `git verify-tag` accepts its signature;
  forge    the TAG on the forge points at SHA, names the declared tagger and
           the forge reports its signature as verified. --tag-file reads the
           tag object from a file instead (self-tests).

A good signature alone is not enough: the key signs whatever tagger the git
configuration names, and the forge then reports the tag as unverified.
Exit status: 0 accepted, 1 refused or unreadable, 2 usage.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess  # nosec B404 - runs git and gh with argument lists
import sys
import time
from pathlib import Path

DECLARED = Path(__file__).with_name("release-tagger.json")
IDENT = re.compile(r"(?P<name>.*) <(?P<email>[^<>]*)> \d+ [+-]\d{4}")
# HISS-02: deadline per call and a bounded wait for a tag pushed a moment ago.
CALL_TIMEOUT_S = 30
FORGE_ATTEMPTS = 5
FORGE_PAUSE_S = 3


def load_declared(doc: object) -> tuple[str, str]:
    """Name and email of a parsed identity file; ValueError when it is malformed."""
    if not isinstance(doc, dict) or set(doc) != {"schema", "name", "email"}:
        raise ValueError("release-tagger.json needs exactly schema, name and email")
    name, email = doc["name"], doc["email"]
    if doc["schema"] != 1 or not all(isinstance(v, str) and v for v in (name, email)):
        raise ValueError(
            "release-tagger.json needs schema 1 and a non-empty name and email"
        )
    return name, email


def identity_errors(
    name: object, email: object, declared: tuple[str, str]
) -> list[str]:
    """The tagger must equal the declared identity in both fields."""
    if (name, email) == declared:
        return []
    return [
        f"tagger is {name!r} <{email}>, declared is {declared[0]!r} <{declared[1]}>"
    ]


def ident_errors(ident: str, declared: tuple[str, str]) -> list[str]:
    """Check one `Name <email> time zone` line as git writes it."""
    match = IDENT.fullmatch(ident.strip())
    if match is None:
        return ["git names no readable tagger identity"]
    return identity_errors(match["name"], match["email"], declared)


def object_errors(text: str, declared: tuple[str, str]) -> list[str]:
    """Check the header of a raw `git cat-file tag` object."""
    for line in text.split("\n\n", 1)[0].splitlines():
        if line.startswith("tagger "):
            return ident_errors(line.removeprefix("tagger "), declared)
    return ["the tag object has no tagger"]


def forge_errors(
    doc: object, tag: str, sha: str, declared: tuple[str, str]
) -> list[str]:
    """Check the forge's tag object: name, target commit, tagger and verification."""
    if not isinstance(doc, dict):
        return ["the forge returned no tag object"]
    tagger, target, verification = (
        doc.get(k) for k in ("tagger", "object", "verification")
    )
    if not (
        isinstance(tagger, dict)
        and isinstance(target, dict)
        and isinstance(verification, dict)
    ):
        return ["the forge's tag object lacks tagger, object or verification"]
    errors = identity_errors(tagger.get("name"), tagger.get("email"), declared)
    if doc.get("tag") != tag:
        errors.append(f"the forge returned tag {doc.get('tag')!r}, expected {tag!r}")
    if target.get("type") != "commit" or target.get("sha") != sha:
        errors.append(
            f"the tag points at {target.get('type')} {target.get('sha')}, expected {sha}"
        )
    if verification.get("verified") is not True:
        errors.append(
            f"the forge reads the tag as unverified ({verification.get('reason')})"
        )
    return errors


def run(*command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # nosec B603 - git or gh argv, no shell  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit - git or gh argv, no shell
        command, check=False, capture_output=True, text=True, timeout=CALL_TIMEOUT_S
    )


def check_config(declared: tuple[str, str]) -> list[str]:
    done = run("git", "var", "GIT_COMMITTER_IDENT")
    if done.returncode != 0:
        return [f"git names no identity: {done.stderr.strip()}"]
    return ident_errors(done.stdout, declared)


def check_object(tag: str, declared: tuple[str, str]) -> list[str]:
    ref = f"refs/tags/{tag}"
    done = run("git", "cat-file", "tag", ref)
    if done.returncode != 0:
        return [f"{ref} is not an annotated tag"]
    errors = object_errors(done.stdout, declared)
    verified = run("git", "verify-tag", ref)
    if verified.returncode != 0:
        errors.append(
            f"git verify-tag refuses the signature: {verified.stderr.strip()}"
        )
    return errors


def fetch_forge_tag(repo: str, tag: str) -> object:
    """The forge's tag object, or OSError after a bounded number of attempts."""
    problem = ""
    for attempt in range(FORGE_ATTEMPTS):
        if attempt:
            time.sleep(FORGE_PAUSE_S)
        done = run("gh", "api", f"repos/{repo}/git/ref/tags/{tag}")
        if done.returncode == 0:
            target = json.loads(done.stdout)["object"]
            if target["type"] != "tag":
                raise OSError(
                    f"{tag} is a lightweight tag on the forge, it has no signature"
                )
            done = run("gh", "api", f"repos/{repo}/git/tags/{target['sha']}")
            if done.returncode == 0:
                return json.loads(done.stdout)
        problem = done.stderr.strip()
    raise OSError(f"cannot read tag {tag} from the forge: {problem}")


def _identity_failures(declared: tuple[str, str]) -> list[str]:
    name, email = declared
    stamp = "1766592414 +0100"
    good = f"{name} <{email}> {stamp}"
    cases = [
        ("declared tagger", good, False),
        ("wrong tagger", f"scratch <scratch@example.invalid> {stamp}", True),
        ("wrong name only", f"scratch <{email}> {stamp}", True),
        ("wrong email only", f"{name} <scratch@example.invalid> {stamp}", True),
        ("declared email inside a longer one", f"{name} <x{email}> {stamp}", True),
        ("empty identity", "", True),
    ]
    failures = []
    for label, ident, refused in cases:
        raw = f"object {'a' * 40}\ntype commit\ntag v1.2.3\ntagger {ident}\n\ntext\n"
        for errors in (ident_errors(ident, declared), object_errors(raw, declared)):
            if bool(errors) != refused:
                failures.append(
                    f"tag identity: {label} was {'accepted' if refused else 'refused'}"
                )
    if not object_errors(f"tag v1.2.3\n\ntagger {good}\n", declared):
        failures.append("tag identity: a tagger line in the message was accepted")
    return failures


def _forge_failures(declared: tuple[str, str]) -> list[str]:
    sha = "a" * 40
    good = {
        "tag": "v1.2.3",
        "tagger": {"name": declared[0], "email": declared[1]},
        "object": {"type": "commit", "sha": sha},
        "verification": {"verified": True, "reason": "valid"},
    }
    if errors := forge_errors(good, "v1.2.3", sha, declared):
        return [f"tag identity: the good forge tag was refused: {errors}"]
    scratch = {"name": "scratch", "email": "scratch@example.invalid"}
    planted = {
        "wrong tagger": {"tagger": scratch},
        "unsigned tag": {"verification": {"verified": False, "reason": "unsigned"}},
        "key of no known user": {
            "verification": {"verified": False, "reason": "no_user"}
        },
        "verified as text": {"verification": {"verified": "true"}},
        "no verification": {"verification": None},
        "another commit": {"object": {"type": "commit", "sha": "b" * 40}},
        "tag of a tag": {"object": {"type": "tag", "sha": sha}},
        "another tag": {"tag": "v1.2.4"},
    }
    failures = [
        f"tag identity: forge answer with {label} was accepted"
        for label, change in planted.items()
        if not forge_errors({**good, **change}, "v1.2.3", sha, declared)
    ]
    if not forge_errors([], "v1.2.3", sha, declared):
        failures.append("tag identity: an empty forge answer was accepted")
    return failures


def _declared_failures() -> list[str]:
    good = {"schema": 1, "name": "n", "email": "e"}
    failures = []
    for label, doc in {
        "a list": [],
        "schema 2": {**good, "schema": 2},
        "an empty email": {**good, "email": ""},
        "no name": {"schema": 1, "email": "e"},
        "an extra key": {**good, "extra": 1},
    }.items():
        try:
            load_declared(doc)
        except ValueError:
            continue
        failures.append(f"tag identity: an identity file with {label} was accepted")
    return failures


def self_test(declared: tuple[str, str]) -> list[str]:
    return (
        _identity_failures(declared) + _forge_failures(declared) + _declared_failures()
    )


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--self-test", action="store_true")
    modes = parser.add_subparsers(dest="mode")
    modes.add_parser("config")
    modes.add_parser("object").add_argument("tag")
    forge = modes.add_parser("forge")
    forge.add_argument("tag")
    forge.add_argument("--sha", required=True)
    source = forge.add_mutually_exclusive_group(required=True)
    source.add_argument("--repo")
    source.add_argument("--tag-file")
    args = parser.parse_args(argv)
    if not args.self_test and args.mode is None:
        parser.error("name a mode: config, object or forge")
    return args


def check(args: argparse.Namespace, declared: tuple[str, str]) -> list[str]:
    if args.self_test:
        return self_test(declared)
    if args.mode == "config":
        return check_config(declared)
    if args.mode == "object":
        return check_object(args.tag, declared)
    if args.tag_file:
        doc = json.loads(Path(args.tag_file).read_text(encoding="utf-8"))
    else:
        doc = fetch_forge_tag(args.repo, args.tag)
    return forge_errors(doc, args.tag, args.sha, declared)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    try:
        declared = load_declared(json.loads(DECLARED.read_text(encoding="utf-8")))
        errors = check(args, declared)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.TimeoutExpired,
    ) as problem:
        errors = [f"{type(problem).__name__}: {problem}"]
    for error in errors:
        print(f"::error::release tag identity: {error}", file=sys.stderr)
    if not errors:
        print(
            f"release tag identity: {'self-test' if args.self_test else args.mode} ok"
        )
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
