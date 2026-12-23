"""
Account linking by email: an existing account may only be re-linked to a new
Firebase UID when the token proves the email address was verified.
"""

import uuid
from unittest.mock import patch

import pytest
from fastapi import HTTPException

import app.core.auth as auth_module
from app.core.auth import get_or_create_user_from_claims, verify_firebase_token
from app.models import User

pytestmark = pytest.mark.asyncio


async def _existing_user(db_session) -> User:
    tag = uuid.uuid4().hex[:10]
    user = User(firebase_uid=f"old-{tag}", email=f"{tag}@spec10xtest.com", name="Owner")
    db_session.add(user)
    await db_session.commit()
    return user


@pytest.mark.parametrize("claim", [{"email_verified": False}, {}])
async def test_unverified_email_cannot_reach_an_existing_account(db_session, claim):
    owner = await _existing_user(db_session)
    owner_id, old_uid, email = owner.id, owner.firebase_uid, owner.email

    with pytest.raises(HTTPException) as exc:
        await get_or_create_user_from_claims(
            db_session, {"uid": f"new-{uuid.uuid4().hex}", "email": email, **claim}
        )

    assert exc.value.status_code == 403
    await db_session.rollback()
    unchanged = await db_session.get(User, owner_id, populate_existing=True)
    assert unchanged.firebase_uid == old_uid


async def test_verified_email_relinks_a_reregistered_account(db_session):
    owner = await _existing_user(db_session)
    owner_id, email = owner.id, owner.email
    new_uid = f"new-{uuid.uuid4().hex}"

    user = await get_or_create_user_from_claims(
        db_session, {"uid": new_uid, "email": email, "email_verified": True}
    )

    assert user.id == owner_id
    assert user.firebase_uid == new_uid


@pytest.mark.parametrize("project_id", ["", "your-firebase-project-id"])
async def test_dev_login_works_without_a_real_firebase_project(project_id):
    with (
        patch.object(auth_module, "_firebase_app", None),
        patch.object(auth_module.settings, "firebase_project_id", project_id),
        patch.object(auth_module.settings, "app_env", "development"),
    ):
        assert verify_firebase_token("local-dev-token")["uid"] == "dev-user-001"


@pytest.mark.parametrize("project_id", ["", "your-firebase-project-id"])
async def test_production_never_falls_back_to_the_dev_user(project_id):
    with (
        patch.object(auth_module, "_firebase_app", None),
        patch.object(auth_module.settings, "firebase_project_id", project_id),
        patch.object(auth_module.settings, "app_env", "production"),
    ):
        assert verify_firebase_token("local-dev-token") is None
