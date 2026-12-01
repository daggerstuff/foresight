"""Markdown mirror commands — regeneration and edit-as-proposal (FOR-51..FOR-54)."""

from __future__ import annotations

import argparse
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from foresight.markdown_mirror import read_proposals, submit_mirror_proposals, write_mirror
from foresight.reflect import UserScope
from foresight.server import _initialize_backend, get_current_account_id, init_db
from foresight_cli.parser import CommandSpec
from foresight_cli.utils import config as cfg, output as out


def _init_and_user(user_id_override: str | None = None):
    """Initialize DB backend and resolve user ID."""
    init_db()
    _initialize_backend()
    return cfg.get_user_id(user_id_override)


def _scope(user_id_override: str | None = None) -> UserScope:
    uid = _init_and_user(user_id_override)
    return UserScope(user_id=uid, tenant_id=get_current_account_id())


class MirrorSyncParams(BaseModel):
    """Arguments for :func:`sync`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    directory: str = Field(description="Markdown mirror root directory")
    user_id: str | None = Field(default=None, description="User ID override")


class MirrorProposalsParams(BaseModel):
    """Arguments for :func:`proposals`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    directory: str = Field(description="Markdown mirror root directory")
    user_id: str | None = Field(default=None, description="User ID override")


class MirrorSubmitParams(BaseModel):
    """Arguments for :func:`submit`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    directory: str = Field(description="Markdown mirror root directory")
    dry_run: bool = Field(default=False, description="Report proposals without writing them")
    user_id: str | None = Field(default=None, description="User ID override")


def sync(params: MirrorSyncParams) -> None:
    """Regenerate the mirror tree, reporting managed-block edits as proposals."""
    result = write_mirror(_scope(params.user_id), Path(params.directory))
    out.result_block(result, title="Markdown mirror sync")


def proposals(params: MirrorProposalsParams) -> None:
    """Diff the mirror's managed blocks against the last rendered baseline."""
    _init_and_user(params.user_id)
    found = read_proposals(Path(params.directory))
    out.result_block({"proposals": found, "count": len(found)}, title="Markdown mirror proposals")


def submit(params: MirrorSubmitParams) -> None:
    """Submit mirror edits as pending review-queue proposal memories."""
    result = submit_mirror_proposals(Path(params.directory), _scope(params.user_id), dry_run=params.dry_run)
    out.result_block(result, title="Markdown mirror proposals")


def _dir_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("directory", help="Markdown mirror root directory")
    parser.add_argument("--user-id", "-u", default=None, help="User ID override")


def _submit_parser(parser: argparse.ArgumentParser) -> None:
    _dir_parser(parser)
    parser.add_argument("--dry-run", action="store_true", help="Report proposals without writing them")


COMMANDS = {
    "sync": CommandSpec(sync, MirrorSyncParams, _dir_parser),
    "proposals": CommandSpec(proposals, MirrorProposalsParams, _dir_parser),
    "submit": CommandSpec(submit, MirrorSubmitParams, _submit_parser),
}
