"""Single source of truth for T2Y application version and GitHub Releases coordinates."""

from __future__ import annotations

APP_NAME = "T2Y"
APP_VERSION = "1.0.10"
DEFAULT_UPDATE_REPO = "yangda611/zidongbanyun"
TRUSTED_UPDATE_REPOS = frozenset({DEFAULT_UPDATE_REPO.lower()})
RELEASE_ASSET_PREFIX = "T2Y-windows-x64"
