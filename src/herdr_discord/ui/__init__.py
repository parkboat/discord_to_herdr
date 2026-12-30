"""Discord UI components for Herdr control and approval."""

from herdr_discord.ui.approval_view import ApprovalView, build_approval_embed
from herdr_discord.ui.control_view import (
    ArchiveControlView,
    ConfirmCloseAgentView,
    ConfirmCloseView,
    ConfirmDeleteArchivedView,
    GlobalControlView,
    WorkspaceControlView,
    build_global_control_embed,
    build_workspace_control_embed,
)

__all__ = [
    "ApprovalView",
    "ArchiveControlView",
    "ConfirmCloseAgentView",
    "ConfirmCloseView",
    "ConfirmDeleteArchivedView",
    "GlobalControlView",
    "WorkspaceControlView",
    "build_approval_embed",
    "build_global_control_embed",
    "build_workspace_control_embed",
]
