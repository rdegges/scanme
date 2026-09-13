"""The specification's People-and-permissions table (section 3) as an executable table.

Every cell of "create accounts / edit other non-owner accounts / deactivate-reactivate /
transfer ownership / change your own account" is asserted for each actor role against each
kind of target. `/v1/users` and the portal Team page share `app.core.users`, so proving the
matrix on the API proves the rules the page enforces too (its own transport checks live in
tests/test_web_team*.py).

Accounts are seeded and tokens minted directly: the matrix is about authorization, and the
sign-in flows that normally mint these tokens are covered by tests/test_auth*.py.
"""

import uuid

import pytest
from sqlalchemy import select

from app.core import security
from app.database import SessionLocal
from app.models import User
from tests.helpers import auth

CAST = (
    # email, role — the actor for "owner"/"admin"/"member" and the *other* admin/member used
    # as a target, so no target cell is accidentally the actor except the explicit "self" one.
    ("owner@example.com", "owner"),
    ("admin@example.com", "admin"),
    ("admin2@example.com", "admin"),
    ("member@example.com", "member"),
    ("member2@example.com", "member"),
)

ACTOR_EMAIL = {
    "owner": "owner@example.com",
    "admin": "admin@example.com",
    "member": "member@example.com",
}
TARGET_EMAIL = {
    "owner": "owner@example.com",
    "admin": "admin2@example.com",
    "member": "member2@example.com",
}

BODIES = {
    "rename": {"full_name": "Renamed Person"},
    "promote": {"role": "admin"},
    "demote": {"role": "member"},
    "deactivate": {"disabled": True},
    "reactivate": {"disabled": False},
    "transfer": {"role": "owner"},
}

# Spec section 3. Each value is (owner-actor, admin-actor, member-actor) for that
# (action, target-kind) pair. 403 = the actor's role forbids it, 400 = the request is
# refused for who the target is (yourself), 200 = permitted.
#
# "owner" as a target and "self" as a target coincide for the owner actor: with exactly one
# owner there is never a second owner to act on, so both cells are the self-edit refusal.
MATRIX = {
    #                        owner  admin  member
    ("rename", "owner"): (400, 403, 403),
    ("rename", "admin"): (200, 200, 403),
    ("rename", "member"): (200, 200, 403),
    ("rename", "self"): (400, 400, 403),
    ("promote", "owner"): (400, 403, 403),
    ("promote", "admin"): (200, 200, 403),
    ("promote", "member"): (200, 200, 403),
    ("promote", "self"): (400, 400, 403),
    ("demote", "owner"): (400, 403, 403),
    ("demote", "admin"): (200, 200, 403),
    ("demote", "member"): (200, 200, 403),
    ("demote", "self"): (400, 400, 403),
    ("deactivate", "owner"): (400, 403, 403),
    ("deactivate", "admin"): (200, 200, 403),
    ("deactivate", "member"): (200, 200, 403),
    ("deactivate", "self"): (400, 400, 403),
    ("reactivate", "owner"): (400, 403, 403),
    ("reactivate", "admin"): (200, 200, 403),
    ("reactivate", "member"): (200, 200, 403),
    ("reactivate", "self"): (400, 400, 403),
    ("transfer", "owner"): (400, 403, 403),
    ("transfer", "admin"): (200, 403, 403),
    ("transfer", "member"): (200, 403, 403),
    ("transfer", "self"): (400, 400, 403),
}

CELLS = [
    (actor, action, target, statuses[index])
    for (action, target), statuses in MATRIX.items()
    for index, actor in enumerate(("owner", "admin", "member"))
]


async def _seed() -> dict[str, uuid.UUID]:
    async with SessionLocal() as db:
        db.add_all([User(email=email, role=role) for email, role in CAST])
        await db.commit()
        rows = (await db.execute(select(User.email, User.id))).all()
    return dict(rows)


def _token(user_id: uuid.UUID) -> dict:
    return auth(security.mint_access_token(user_id)[0])


@pytest.mark.parametrize(
    "actor,action,target,expected",
    CELLS,
    ids=[f"{a}-{act}-{t}" for a, act, t, _ in CELLS],
)
async def test_permission_matrix(client, actor, action, target, expected):
    ids = await _seed()
    actor_id = ids[ACTOR_EMAIL[actor]]
    target_id = actor_id if target == "self" else ids[TARGET_EMAIL[target]]
    r = await client.patch(
        f"/v1/users/{target_id}", json=BODIES[action], headers=_token(actor_id)
    )
    assert r.status_code == expected, r.text

    # A refused request changes nothing at all, including the owner count.
    async with SessionLocal() as db:
        rows = (await db.execute(select(User.email, User.role, User.disabled_at))).all()
    roles = {email: role for email, role, _ in rows}
    assert list(roles.values()).count("owner") == 1
    if expected != 200:
        assert roles == {email: role for email, role in CAST}
        assert all(disabled is None for _, _, disabled in rows)


@pytest.mark.parametrize(
    "actor,expected", [("owner", 201), ("admin", 201), ("member", 403)]
)
async def test_only_owners_and_admins_create_accounts(client, actor, expected):
    """Spec section 3: "Create member/admin accounts" is owner/admin only."""
    ids = await _seed()
    r = await client.post(
        "/v1/users",
        json={"email": "new.hire@example.com", "full_name": "New Hire", "role": "member"},
        headers=_token(ids[ACTOR_EMAIL[actor]]),
    )
    assert r.status_code == expected, r.text
    async with SessionLocal() as db:
        count = len((await db.execute(select(User.id))).all())
    assert count == len(CAST) + (1 if expected == 201 else 0)


@pytest.mark.parametrize("actor", ["owner", "admin", "member"])
async def test_creation_can_never_assign_owner(client, actor):
    """Spec USER-1: "Creation cannot assign owner". Rejected before any row is written."""
    ids = await _seed()
    r = await client.post(
        "/v1/users",
        json={"email": "usurper@example.com", "role": "owner"},
        headers=_token(ids[ACTOR_EMAIL[actor]]),
    )
    assert r.status_code in (403, 422), r.text
    async with SessionLocal() as db:
        emails = [e for (e,) in (await db.execute(select(User.email))).all()]
    assert "usurper@example.com" not in emails
    assert len(emails) == len(CAST)


async def test_a_deactivated_admin_keeps_no_management_authority(client):
    """Removing access outranks the role: the row is still `admin`, the requests are not."""
    ids = await _seed()
    owner = _token(ids["owner@example.com"])
    assert (
        await client.patch(
            f"/v1/users/{ids['admin@example.com']}", json={"disabled": True}, headers=owner
        )
    ).status_code == 200
    # The generation bumped with the deactivation, so a token minted at 0 is stale as well;
    # either way management is refused, and with the removal contract, not a role error.
    for path in ("/v1/users", "/v1/me"):
        r = await client.get(path, headers=_token(ids["admin@example.com"]))
        assert r.status_code == 401, (path, r.text)


async def test_the_self_edit_ban_is_what_refuses_an_owner_acting_on_the_owner(client):
    """Pins which guard actually answers, not merely that something answered 400.

    With one owner, `target.role == "owner"` for a *different* user is unreachable, so the
    "owner cannot be demoted/deactivated/renamed" messages are defence in depth only.
    """
    ids = await _seed()
    owner = _token(ids["owner@example.com"])
    owner_id = ids["owner@example.com"]
    for body, detail in (
        ({"role": "member"}, "you cannot change your own role or deactivate yourself"),
        ({"disabled": True}, "you cannot change your own role or deactivate yourself"),
        ({"full_name": "Boss"}, "you cannot rename yourself here"),
    ):
        r = await client.patch(f"/v1/users/{owner_id}", json=body, headers=owner)
        assert r.status_code == 400, r.text
        assert r.json()["detail"] == detail, (body, r.text)
