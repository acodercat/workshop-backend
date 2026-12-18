"""
Auto-import every module in this package so all SQLAlchemy models are
registered with `Base.metadata`. This is what Alembic autogenerate relies on —
adding a new file under `app/models/` requires no manual edits here.
"""

import importlib
import pkgutil

from app.database import Base

for module_info in pkgutil.iter_modules(__path__):
    importlib.import_module(f"{__name__}.{module_info.name}")

from app.models.check_in import CheckIn  # re-exports for convenience
from app.models.connector_category import ConnectorCategory
from app.models.email_draft_outcome import (
    EmailDraftAction,
    EmailDraftOutcome,
    EmailDraftOutcomeStatus,
)
from app.models.expert import Expert, ExpertStatus
from app.models.identity_session import IdentitySession
from app.models.im_account import ImAccount, ImAccountStatus
from app.models.im_conversation import ImConversation
from app.models.im_inbound import ImInbound
from app.models.invite_code import InviteCode, InviteCodeOrigin
from app.models.invite_redemption import InviteRedemption
from app.models.library_file import LibraryFile, LibraryFileOrigin
from app.models.mail_account import MailAccount
from app.models.mcp_server import MCPServer, MCPServerAuthType
from app.models.mcp_server_catalog import MCPServerCatalogEntry
from app.models.message import Message
from app.models.message_feedback import MessageFeedback
from app.models.project import Project
from app.models.project_file import ProjectFile, ProjectFileOrigin
from app.models.project_mcp_server import ProjectMCPServer
from app.models.queued_message import QueuedMessage
from app.models.sandbox import Sandbox
from app.models.schedule import (
    Schedule,
    ScheduleFrequency,
    ScheduleRun,
    ScheduleSkipReason,
    ScheduleStatus,
)
from app.models.schedule_mail_account import ScheduleMailAccount
from app.models.schedule_mcp_server import ScheduleMCPServer
from app.models.session import Session
from app.models.session_context import SessionContext
from app.models.session_files import SessionFile
from app.models.session_mail_account import SessionMailAccount
from app.models.session_mcp_server import SessionMCPServer
from app.models.session_share import SessionShare
from app.models.sidebar_layout import SidebarLayout
from app.models.skill import Skill, SkillOrigin
from app.models.skill_category import SkillCategory
from app.models.staff import Staff, StaffStatus
from app.models.team import Team
from app.models.team_invitation import TeamInvitation
from app.models.team_member import TeamMember, TeamRole
from app.models.team_skill_submission import TeamSkillSubmission, TeamSkillSubmissionStatus
from app.models.user import User, UserStatus
from app.models.user_feedback import FeedbackStatus, UserFeedback
from app.models.user_identity import UserIdentity
from app.models.user_skill_preference import UserSkillPreference
from app.models.workspace import Workspace

__all__ = [
    "Base",
    "CheckIn",
    "ConnectorCategory",
    "EmailDraftAction",
    "EmailDraftOutcome",
    "EmailDraftOutcomeStatus",
    "Expert",
    "ExpertStatus",
    "FeedbackStatus",
    "IdentitySession",
    "ImAccount",
    "ImAccountStatus",
    "ImConversation",
    "ImInbound",
    "InviteCode",
    "InviteCodeOrigin",
    "InviteRedemption",
    "LibraryFile",
    "LibraryFileOrigin",
    "MailAccount",
    "MCPServer",
    "MCPServerAuthType",
    "MCPServerCatalogEntry",
    "Message",
    "MessageFeedback",
    "Project",
    "ProjectFile",
    "ProjectFileOrigin",
    "ProjectMCPServer",
    "QueuedMessage",
    "Sandbox",
    "Schedule",
    "ScheduleFrequency",
    "ScheduleMCPServer",
    "ScheduleMailAccount",
    "ScheduleRun",
    "ScheduleSkipReason",
    "ScheduleStatus",
    "Session",
    "SessionContext",
    "SessionFile",
    "SessionMailAccount",
    "SessionMCPServer",
    "SessionShare",
    "SidebarLayout",
    "Skill",
    "SkillCategory",
    "SkillOrigin",
    "Staff",
    "StaffStatus",
    "Team",
    "TeamInvitation",
    "TeamMember",
    "TeamRole",
    "TeamSkillSubmission",
    "TeamSkillSubmissionStatus",
    "User",
    "UserFeedback",
    "UserIdentity",
    "UserSkillPreference",
    "UserStatus",
    "Workspace",
]
