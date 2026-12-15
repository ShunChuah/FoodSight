"""Admin accounts (/api/v1/admin/users): every account, and making one an admin or a normal user
again (auth.users.is_superuser). Only admins. The page is /admin/admins (Accounts -> Admins).

Rules:
  - only an account with a verified email can be made an admin (any other cannot log in)
  - an admin cannot remove their own admin rights, so there is always at least one admin
An admin sees only /admin and a normal user only /chat (the pages are guarded, see "Auth" in
CLAUDE.md), so a user made admin loses the chat; their chats stay in the database. No email is
sent (the user's choice). Changes use PUT and DELETE, never GET (the SameSite cookie rule)."""

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app import config
from app.auth.backend import current_admin
from app.auth.models import User
from app.database import get_async_session

logger = logging.getLogger("foodsight.admin")

router = APIRouter(prefix="/admin/users", tags=["admin"])

USER_COLUMNS = """
    u.user_id, u.username, u.email, u.created_at, u.is_verified, u.is_superuser,
    u.profile_picture_url,
    EXISTS (SELECT 1 FROM auth.oauth_account o WHERE o.user_id = u.user_id) AS google_linked
"""


def _user_json(row, me: int) -> dict:
    picture = row["profile_picture_url"]
    # An uploaded picture is a path on this backend, sent as a full link (as UserRead does)
    if picture and picture.startswith("/"):
        picture = f"{config.BACKEND_URL}{picture}"
    return {
        "id": row["user_id"],
        "username": row["username"],
        "email": row["email"],
        "joined_at": row["created_at"].isoformat() if row["created_at"] else None,
        "is_verified": row["is_verified"],
        "is_superuser": row["is_superuser"],
        "google_linked": row["google_linked"],
        "profile_picture_url": picture,
        "is_you": row["user_id"] == me,
    }


async def _load(session: AsyncSession, user_id: int):
    return (await session.execute(
        text(f"SELECT {USER_COLUMNS} FROM auth.users u WHERE u.user_id = :id"), {"id": user_id}
    )).mappings().first()


@router.get("")
async def list_users(admin: User = Depends(current_admin), session: AsyncSession = Depends(get_async_session)):
    # Admins first, then the oldest account first
    rows = (await session.execute(
        text(f"SELECT {USER_COLUMNS} FROM auth.users u ORDER BY u.is_superuser DESC, u.created_at, u.user_id")
    )).mappings().all()
    return {"users": [_user_json(row, admin.id) for row in rows]}


async def _set_admin(session: AsyncSession, admin: User, user_id: int, value: bool) -> dict:
    # Lock the admins' rows first, so two admins removing each other at the same moment cannot
    # leave none: the second one waits, then finds it is no longer an admin itself.
    admins = set((await session.execute(
        text("SELECT user_id FROM auth.users WHERE is_superuser FOR UPDATE")
    )).scalars())
    if admin.id not in admins:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "FORBIDDEN")
    row = await _load(session, user_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "USER_NOT_FOUND")
    if value and not row["is_verified"]:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "USER_NOT_VERIFIED")
    if row["is_superuser"] != value:
        await session.execute(
            text("UPDATE auth.users SET is_superuser = :value WHERE user_id = :id"),
            {"value": value, "id": user_id},
        )
        await session.commit()
        logger.info("Admin %s %s user %s", admin.id, "made an admin:" if value else "removed admin rights from", user_id)
        row = await _load(session, user_id)
    return _user_json(row, admin.id)


@router.put("/{user_id}/admin")
async def make_admin(user_id: int, admin: User = Depends(current_admin),
                     session: AsyncSession = Depends(get_async_session)):
    return await _set_admin(session, admin, user_id, True)


@router.delete("/{user_id}/admin")
async def remove_admin(user_id: int, admin: User = Depends(current_admin),
                       session: AsyncSession = Depends(get_async_session)):
    if user_id == admin.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "CANNOT_REMOVE_YOURSELF")
    return await _set_admin(session, admin, user_id, False)
