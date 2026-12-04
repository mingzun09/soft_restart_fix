#!/usr/bin/env python3
"""Validate release metadata using an explicit, read-only advertised snapshot.

Tag workflows must supply main/update.json fetched from the remote main branch,
not the potentially stale update.json in the tagged source. Non-tag builds only
validate local metadata. This helper performs no network requests or writes.
Requires Python 3.11+ (available on ubuntu-latest).
"""

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys
import tomllib
from typing import Optional, Sequence


class ValidationError(ValueError):
    """Metadata cannot safely be used for a release."""


@dataclass(frozen=True)
class ReleaseVersion:
    version: str
    version_code: int


def read_local_version(module_content: str, cargo_content: str) -> ReleaseVersion:
    props = {}
    for line in module_content.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if key in ("version", "versionCode") and key in props:
            raise ValidationError(f"Duplicate module.prop {key}.")
        props[key] = value

    version = props.get("version", "")
    code_text = props.get("versionCode", "")
    if not re.fullmatch(r"[0-9]+", code_text) or int(code_text) <= 0:
        raise ValidationError("module.prop versionCode must be a positive integer.")

    try:
        cargo = tomllib.loads(cargo_content)
    except tomllib.TOMLDecodeError as error:
        raise ValidationError(f"Invalid Cargo.toml: {error}") from error
    package = cargo.get("package", {})
    cargo_version = package.get("version") if isinstance(package, dict) else None
    if not isinstance(cargo_version, str) or not cargo_version:
        raise ValidationError("Cargo.toml must declare a package.version string.")
    if version != f"v{cargo_version}":
        raise ValidationError("module.prop version must equal 'v' + Cargo.toml package.version.")
    return ReleaseVersion(version, int(code_text))


def read_advertised_version(content: str) -> ReleaseVersion:
    try:
        manifest = json.loads(content)
    except json.JSONDecodeError as error:
        raise ValidationError(f"Invalid advertised update.json: {error}") from error
    if not isinstance(manifest, dict):
        raise ValidationError("Advertised update.json must be a JSON object.")
    version = manifest.get("version")
    code = manifest.get("versionCode")
    if not isinstance(version, str) or not version or version != version.strip():
        raise ValidationError("Advertised update.json version must be a nonempty string.")
    # bool is an int subclass; it is not a valid version code.
    if type(code) is not int or code <= 0:
        raise ValidationError("Advertised update.json versionCode must be a positive integer.")
    return ReleaseVersion(version, code)


def check_release(
    module_content: str,
    cargo_content: str,
    tag: Optional[str] = None,
    advertised_content: Optional[str] = None,
) -> str:
    local = read_local_version(module_content, cargo_content)
    if tag is None:
        if advertised_content is not None:
            raise ValidationError("An advertised snapshot requires an explicit release tag.")
        return "Local versions are consistent; no tag, release comparison skipped."
    if tag != local.version:
        raise ValidationError("Release tag must match module.prop version.")
    if advertised_content is None:
        raise ValidationError("Tag validation requires the remote main advertised update.json.")
    advertised = read_advertised_version(advertised_content)

    if local.version == advertised.version:
        if local.version_code != advertised.version_code:
            raise ValidationError("Rerunning the same release must preserve its versionCode.")
        return f"Release preflight passed: {tag} is an idempotent rerun ({local.version_code})."
    if local.version_code <= advertised.version_code:
        raise ValidationError(
            "A new release versionCode must be greater than the advertised "
            f"{advertised.version_code} ({advertised.version})."
        )
    return f"Release preflight passed: {tag} increases versionCode to {local.version_code}."


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module-prop", type=Path, default=Path("module.prop"))
    parser.add_argument("--cargo-toml", type=Path, default=Path("Cargo.toml"))
    parser.add_argument("--tag", help="Exact release tag; omit for branch/PR builds.")
    parser.add_argument(
        "--advertised-json",
        help="Explicit remote main update.json snapshot, or '-' to read it from stdin.",
    )
    args = parser.parse_args(argv)
    try:
        advertised = None
        if args.advertised_json is not None:
            advertised = (
                sys.stdin.read()
                if args.advertised_json == "-"
                else Path(args.advertised_json).read_text(encoding="utf-8")
            )
        message = check_release(
            args.module_prop.read_text(encoding="utf-8"),
            args.cargo_toml.read_text(encoding="utf-8"),
            args.tag,
            advertised,
        )
    except (ValidationError, OSError, UnicodeError) as error:
        print(f"Release preflight failed: {error}", file=sys.stderr)
        return 1
    print(message)
    return 0


if __name__ == "__main__":
    sys.exit(main())
