"""Beta-testing dataset: real records only.

Wipes every application row, then builds:

* the structural reference data (Central Campus, ICC and IGP, the three ICC
  wings, positions and vocabularies) and the generic ICC event checklist
  template that a new event's to-do list is made from;
* fourteen sign-in accounts, named by role, each with its own one-time
  password;
* only what the files in ``references/`` define, through the app's own
  importers: every event in the 2026 ICC events summary; the Coffee Meet &
  Greet volunteer list, actions, programme schedule, folder index and event
  report; and the International Summer School 2026 checklist, day-by-day
  itinerary and buddy pairs.

Nothing is invented: no sample people, money, approvals or history. Buddies
are recorded as people on the Summer School team without sign-in accounts or
phone numbers, so the importer does not provision real students' logins.
"""

from __future__ import annotations

import csv
import io
import secrets
from datetime import datetime, timezone
from pathlib import Path

from flask import current_app
from sqlalchemy import inspect as sa_inspect
from werkzeug.datastructures import FileStorage

from app.database import db
from app.models.erp import Person, ProjectSession, RoleAssignment, TeamAssignment, Wing
from app.models.production import NotificationPreference, Position
from app.models.project import BuddyAssignment, Project
from app.models.user import User
from app.services.imports import (
    SOURCE_PATHS,
    _reference_data,
    commit_batch,
    seed_icc_checklist_template,
    stage_supplied_source,
)

REFERENCES = Path(__file__).resolve().parents[2] / "references"
ITINERARY = REFERENCES / "Summer School Itinerary"
BUDDIES = REFERENCES / "Summer School Buddies Allocation.csv"
SUMMER_SCHOOL_CODE = "IGP-2026-CEN-001"


def reset_all_data() -> dict[str, int]:
    """Delete every application row, leaving schema and migration state alone.

    Ordered by SQLAlchemy's own topological sort, reversed, so a child table is
    always emptied before its parent and no foreign key is ever violated. The
    Alembic version table is not part of ``db.metadata``, so it is untouched --
    the database stays at head and must not be re-migrated afterwards.
    """
    # Only tables the database actually has: `db.metadata` also carries models
    # with no corresponding migration (legacy_migration_reconciliation), and
    # deleting from one of those aborts the whole reset.
    present = set(sa_inspect(db.engine).get_table_names())
    deleted: dict[str, int] = {}
    for table in reversed(db.metadata.sorted_tables):
        if table.name not in present:
            continue
        result = db.session.execute(table.delete())
        if result.rowcount:
            deleted[table.name] = result.rowcount
    db.session.commit()
    return deleted


# --------------------------------------------------------------------------
# Accounts
# --------------------------------------------------------------------------

# username -> (display name, role label, role code, scope, person type)
# Named by role only: the beta has no invented people. Testers can put their
# own name on their account under Account -> Your details.
#   "platform"  -> no scope fields at all (sees every project)
#   "icc"       -> ICC operating unit (sees every ICC project)
#   "igp"       -> IGP operating unit
USER_ROSTER: list[tuple[str, str, str, str, str, str, str]] = [
    ("faculty1", "Faculty", "1", "OIA Faculty Administrator", "OIA_FACULTY_ADMINISTRATOR", "platform", "Faculty / Staff"),
    ("faculty2", "Faculty", "2", "OIA Faculty Administrator", "OIA_FACULTY_ADMINISTRATOR", "platform", "Faculty / Staff"),
    ("faculty3", "Faculty", "3", "OIA Faculty Administrator", "OIA_FACULTY_ADMINISTRATOR", "platform", "Faculty / Staff"),
    ("faculty4", "Faculty", "4", "OIA Faculty Administrator", "OIA_FACULTY_ADMINISTRATOR", "platform", "Faculty / Staff"),
    ("usc", "USC", "", "ICC Secretary / USC", "ICC_SECRETARY_USC", "icc", "Student"),
    ("secretary", "ICC Secretary", "", "ICC Secretary / USC", "ICC_SECRETARY_USC", "icc", "Student"),
    ("events1", "Events Head", "1", "ICC Events Head", "ICC_EVENTS_HEAD", "icc", "Student"),
    ("events2", "Events Head", "2", "ICC Events Head", "ICC_EVENTS_HEAD", "icc", "Student"),
    ("media1", "Media Head", "1", "ICC Media Head", "ICC_MEDIA_HEAD", "icc", "Student"),
    ("media2", "Media Head", "2", "ICC Media Head", "ICC_MEDIA_HEAD", "icc", "Student"),
    ("cultural1", "Culturals Head", "1", "ICC Culturals Head", "ICC_CULTURALS_HEAD", "icc", "Student"),
    ("cultural2", "Culturals Head", "2", "ICC Culturals Head", "ICC_CULTURALS_HEAD", "icc", "Student"),
    ("igp1", "IGP Head", "1", "IGP Head", "IGP_HEAD", "igp", "Student"),
    ("igp2", "IGP Head", "2", "IGP Head", "IGP_HEAD", "igp", "Student"),
]

# Roles allowed to hold restricted-reference access (mirrors roles.py).
SENSITIVE_ROLES = {"OIA_FACULTY_ADMINISTRATOR", "IGP_HEAD"}


def _person(first, last, person_type, campus_id, *, email, **extra) -> Person:
    person = Person(
        first_name=first,
        last_name=last or None,
        primary_email=email,
        campus_id=campus_id,
        person_type=person_type,
        consent_status="Recorded",
        consent_recorded_at=datetime.now(timezone.utc),
        **extra,
    )
    db.session.add(person)
    return person


def _create_accounts(year, campus, icc, igp, wings) -> tuple[dict[str, User], list[tuple[str, str]]]:
    """Create the fourteen beta accounts, each with a linked Person, one
    active, correctly scoped RoleAssignment and its own one-time password.

    Returns the accounts and the (username, password) pairs; the passwords are
    not stored anywhere else."""
    users: dict[str, User] = {}
    credentials: list[tuple[str, str]] = []
    for username, first, last, label, code, scope, person_type in USER_ROSTER:
        person = _person(first, last, person_type, campus.id,
                         email=f"{username}@christuniversity.in")
        db.session.flush()
        user = User(
            username=username,
            email=person.primary_email,
            role=label,
            preferred_role=label,
            status="Approved",
            campus_id=campus.id,
            person_id=person.id,
            needs_password_reset=True,
            password_changed_at=datetime.now(timezone.utc),
        )
        password = secrets.token_urlsafe(18)
        user.set_password(password)
        credentials.append((username, password))
        db.session.add(user)
        db.session.flush()

        unit = wing = None
        campus_scope = campus.id
        academic_year_scope = year.id
        if scope == "platform":
            # OIA faculty administrators are deliberately unscoped: an
            # assignment with no scope fields is the only thing that satisfies
            # a project-less permission check for non-global permissions.
            campus_scope = academic_year_scope = None
        elif scope == "icc":
            unit = icc
        elif scope.startswith("icc:"):
            unit, wing = icc, wings[scope.split(":", 1)[1]]
        elif scope == "igp":
            unit = igp

        position = Position.query.filter_by(code=code).first()
        db.session.add(RoleAssignment(
            user_id=user.id,
            role_code=code,
            campus_id=campus_scope,
            operating_unit_id=getattr(unit, "id", None),
            wing_id=getattr(wing, "id", None),
            academic_year_id=academic_year_scope,
            position_id=getattr(position, "id", None),
            is_active=True,
            starts_on=year.start_date,
            ends_on=year.end_date,
            assignment_reason="Beta testing roster",
            can_view_sensitive_links=code in SENSITIVE_ROLES,
        ))
        db.session.add(NotificationPreference(
            user_id=user.id, event_type="approval_pending",
            email_enabled=False, in_app_enabled=True,
        ))
        users[username] = user
    db.session.flush()
    return users, credentials



# --------------------------------------------------------------------------
# Real records from references/
# --------------------------------------------------------------------------

def _import_supplied_sources(actor) -> dict[str, int]:
    """Events summary, then Coffee Meet & Greet (which hangs off the first
    summary event), then the Summer School checklist."""
    committed = {}
    for import_type in ("events_summary", "coffee_meet", "summer_school"):
        if not SOURCE_PATHS[import_type].exists():
            raise FileNotFoundError(f"references/ is missing the {import_type} source")
        batch = commit_batch(stage_supplied_source(import_type), actor)
        committed[import_type] = batch.committed_count
    return committed


def _import_itinerary(summer: Project, actor) -> int:
    from app.services.itinerary import commit_itinerary_batch, parse_itinerary, stage_itinerary_import

    content = ITINERARY.read_bytes()
    parsed = parse_itinerary(ITINERARY.name, content)
    # The itinerary is the authority on when the programme ran.
    summer.start_date = parsed["start_date"] or summer.start_date
    summer.end_date = parsed["end_date"] or summer.end_date
    db.session.flush()
    batch = stage_itinerary_import(summer, FileStorage(stream=io.BytesIO(content), filename=ITINERARY.name), actor.public_id)
    commit_itinerary_batch(batch, actor)
    return ProjectSession.query.filter_by(project_id=summer.id).count()


def _import_buddies(summer: Project, actor) -> int:
    from app.services.buddy_import import _split_name, commit_buddy_batch, stage_buddy_import

    with BUDDIES.open(newline="", encoding="utf-8-sig") as handle:
        rows = [row for row in csv.DictReader(handle) if (row.get("International Student") or "").strip()]
    # Put every buddy on the team first, with no account and no phone number,
    # so the importer pairs them instead of provisioning student logins.
    for name in sorted({row["Christ Buddy"].strip() for row in rows if row.get("Christ Buddy")}):
        first, last = _split_name(name)
        person = Person(first_name=first, last_name=last, person_type="Student")
        db.session.add(person)
        db.session.flush()
        db.session.add(TeamAssignment(person_id=person.id, project_id=summer.id,
                                      assignment_type="Buddy", role_label="Buddy"))
    db.session.flush()
    stripped = io.StringIO()
    writer = csv.writer(stripped)
    writer.writerow(["SNo", "International Student", "Christ Buddy"])
    for row in rows:
        writer.writerow([row.get("SNo", ""), row["International Student"].strip(), (row.get("Christ Buddy") or "").strip()])
    upload = FileStorage(stream=io.BytesIO(stripped.getvalue().encode()), filename=BUDDIES.name)
    commit_buddy_batch(stage_buddy_import(summer, upload, actor.public_id), actor)
    return BuddyAssignment.query.filter_by(project_id=summer.id).count()


def _match_the_simplified_workflow():
    """The importers write the old workflow's statuses; map them the way
    migration e5b8d2f40a63 maps a real database."""
    status_map = {"Draft": "Active", "Pending Approval": "Active", "Planned": "Active", "Closing": "Active"}
    for project in Project.query.all():
        project.status = status_map.get(project.status, project.status)


def seed_beta(*, reset: bool = True) -> dict[str, object]:
    """Reset the database and build the beta dataset from real records only."""
    summary: dict[str, object] = {}
    if reset:
        summary["deleted"] = sum(reset_all_data().values())

    # Drive links in the events summary are recorded as given; checking each
    # against the Drive API is the site's job, not the seed's.
    previous_mode = current_app.config.get("DRIVE_VALIDATION_MODE")
    current_app.config["DRIVE_VALIDATION_MODE"] = "mock"
    try:
        year, campus, _icc_type, _igp_type, icc, igp, _events_wing = _reference_data()
        wings = {wing.code: wing for wing in Wing.query.filter_by(operating_unit_id=icc.id).all()}
        users, credentials = _create_accounts(year, campus, icc, igp, wings)
        db.session.commit()
        seed_icc_checklist_template()

        actor = users["faculty1"]
        imported = _import_supplied_sources(actor)
        summer = Project.query.filter_by(code=SUMMER_SCHOOL_CODE).one()
        summer_sessions = _import_itinerary(summer, actor)
        buddy_pairs = _import_buddies(summer, actor)
        _match_the_simplified_workflow()
        db.session.commit()
    finally:
        current_app.config["DRIVE_VALIDATION_MODE"] = previous_mode

    summary.update({
        "users": len(users),
        "credentials": credentials,
        "projects": Project.query.count(),
        "icc_events": imported["events_summary"],
        "summer_school_sessions": summer_sessions,
        "buddy_pairs": buddy_pairs,
        "people": Person.query.count(),
    })
    return summary
