"""Authorization for processed files and task results."""

import json
import os
from http import HTTPStatus
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TypedDict

from flask import abort
from flask_jwt_extended import get_jwt, get_jwt_identity

from ..auth.const import CLAIM_TOKEN_VERSION, PERM_VIEW_PRIVATE
from ..types import FilenameOrPath
from .auth import account_authorizes, has_permissions
from .util import get_tree_from_jwt


class Audience(TypedDict):
    """The requesting account, tree, and visibility used to produce a result."""

    user_id: str
    tree: str
    private: bool


def can_access_audience(audience: object) -> bool:
    """Check the recorded audience against the request and current account."""
    if not isinstance(audience, dict):
        return False
    user_id = audience.get("user_id")
    tree = audience.get("tree")
    private = audience.get("private")
    if not user_id or not tree or not isinstance(private, bool):
        return False
    if user_id != get_jwt_identity() or tree != get_tree_from_jwt():
        return False
    required = {PERM_VIEW_PRIVATE} if private else set()
    return has_permissions(required) and account_authorizes(
        user_id, tree, get_jwt().get(CLAIM_TOKEN_VERSION), required
    )


def decode_audience(value: str | bytes | None) -> object:
    """Read the JSON used by local sidecars and S3 object metadata."""
    if value is None:
        return None
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        return None


def _sidecar(file_path: FilenameOrPath) -> Path:
    path = Path(file_path)
    return path.with_name(f".{path.name}.audience.json")


def can_access_artifact(file_path: FilenameOrPath) -> bool:
    """Check the authorization stored alongside a local file."""
    try:
        data = _sidecar(file_path).read_bytes()
    except FileNotFoundError:
        return False
    return can_access_audience(decode_audience(data))


def require_artifact_access(file_path: FilenameOrPath) -> None:
    """Refuse downloads without a valid sidecar for the current requester."""
    if not can_access_artifact(file_path):
        abort(HTTPStatus.NOT_FOUND)


def record_artifact(file_path: FilenameOrPath, audience: Audience) -> None:
    """Atomically publish the sidecar after the processed file is complete."""
    path = _sidecar(file_path)
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as temp:
        try:
            json.dump(audience, temp)
            temp.close()
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)


def discard_artifact(file_path: FilenameOrPath) -> None:
    """Remove the sidecar for a deleted file."""
    _sidecar(file_path).unlink(missing_ok=True)
