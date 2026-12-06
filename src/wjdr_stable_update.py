"""Opt-in portable downloads from this project's explicitly promoted releases."""

from dataclasses import dataclass
import hashlib
import json
import re


REPOSITORY = "eistinlandfrank/wujindongri-mumu-assistant"
LATEST_RELEASE = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
STABLE_LABEL = "WJDR Stable"
VERSION_PATTERN = r"(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}"
MAX_PORTABLE_BYTES = 512 * 1024 * 1024
DOWNLOAD_MIRROR = "https://ghfast.top/"
MAX_DELTA_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class UpdateAsset:
    filename: str
    url: str
    size: int
    sha256: str


@dataclass(frozen=True)
class StableRelease:
    version: str
    filename: str
    url: str
    size: int
    sha256: str
    delta: UpdateAsset | None = None


def delta_filename(current: str, version: str) -> str:
    return f"WJDRMuMuAssistant_v{current}_to_v{version}.delta"


def read_stable_release(payload: bytes, current: str) -> StableRelease | None:
    release = json.loads(payload)
    if not isinstance(release, dict):
        raise ValueError("Invalid GitHub release metadata")
    if release.get("draft") is not False or release.get("prerelease") is not False:
        return None
    tag = release.get("tag_name")
    if not isinstance(tag, str) or not re.fullmatch(f"v{VERSION_PATTERN}", tag):
        return None
    version = tag[1:]
    if tuple(map(int, version.split("."))) <= tuple(map(int, current.split("."))):
        return None

    filename = f"WJDRMuMuAssistant_{tag}_Portable.exe"
    url = f"https://github.com/{REPOSITORY}/releases/download/{tag}/{filename}"
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise ValueError("Invalid GitHub release assets")
    for asset in assets:
        if not isinstance(asset, dict) or asset.get("name") != filename:
            continue
        if asset.get("label") != STABLE_LABEL:
            continue
        digest = asset.get("digest")
        size = asset.get("size")
        if (
            asset.get("state") != "uploaded"
            or asset.get("browser_download_url") != url
            or type(size) is not int
            or not 0 < size <= MAX_PORTABLE_BYTES
            or not isinstance(digest, str)
            or not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest)
        ):
            raise ValueError("Invalid stable portable asset")
        delta = _release_delta(assets, current, version, size)
        return StableRelease(version, filename, url, size, digest[7:].lower(), delta)
    return None


def _release_delta(assets: list, current: str, version: str, full_size: int) -> UpdateAsset | None:
    if not re.fullmatch(VERSION_PATTERN, current):
        return None
    name = delta_filename(current, version)
    url = f"https://github.com/{REPOSITORY}/releases/download/v{version}/{name}"
    for asset in assets:
        if not isinstance(asset, dict) or asset.get("name") != name:
            continue
        size = asset.get("size")
        digest = asset.get("digest")
        if (asset.get("state") == "uploaded" and asset.get("browser_download_url") == url
                and type(size) is int and 0 < size < min(full_size, MAX_DELTA_BYTES)
                and isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest)):
            return UpdateAsset(name, url, size, digest[7:].lower())
    return None


class PortableVerification:
    def __init__(self, release: StableRelease | UpdateAsset) -> None:
        self.release = release
        self.size = 0
        self.digest = hashlib.sha256()

    def add(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if self.size > self.release.size:
            raise ValueError("Unexpected portable size")
        self.digest.update(chunk)

    def complete(self) -> bool:
        return self.size == self.release.size and self.digest.hexdigest() == self.release.sha256
