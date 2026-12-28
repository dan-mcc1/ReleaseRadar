# app/routers/user.py
import random
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from app.config.legal import TERMS_VERSION
from app.core.limiter import limiter
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.orm import Session
from sqlalchemy import or_, and_
from app.db.session import get_db
from app.schemas.common import (
    APPEAL_MAX_LEN,
    AvatarKey,
    BIO_MAX_LEN,
    DISPLAY_NAME_MAX_LEN,
    USERNAME_MAX_LEN,
    USERNAME_MIN_LEN,
    USERNAME_PATTERN,
)
from app.services.user_service import (
    create_user,
    get_user,
    update_user_email,
    update_username,
    update_display_name,
    update_avatar_key,
    is_username_available,
    username_from_email,
    get_profile_watchlist,
    get_profile_watched,
    get_profile_preview_data,
)
from app.services.friends_service import get_friends, get_social_preview
from app.services.account_service import delete_user_data
from app.models.friendship import Friendship
from app.services.favorite_service import get_favorites
from app.services.stats_service import get_user_stats
from app.services.watch_time_service import get_watch_time_stats
from datetime import datetime, timezone
from app.dependencies.auth import get_current_user, get_current_user_strict, get_token_claims, get_token_claims_strict, get_uid_only
from app.models.appeal import Appeal
from app.dependencies.subscription import feature_gate
from app.models.user import User
from app.models.block import Block
from firebase_admin import auth as firebase_auth

router = APIRouter()


_USERNAME_FIELD = Field(
    ..., min_length=USERNAME_MIN_LEN, max_length=USERNAME_MAX_LEN, pattern=USERNAME_PATTERN
)


class UpdateEmailBody(BaseModel):
    new_email: EmailStr


class CreateUserBody(BaseModel):
    username: str | None = Field(
        None, min_length=USERNAME_MIN_LEN, max_length=USERNAME_MAX_LEN, pattern=USERNAME_PATTERN
    )
    # Sent by the sign-up buttons, which sit under the Terms/Privacy notice.
    # Recorded only when this call creates the account.
    accepted_terms: bool = False


class UpdateUsernameBody(BaseModel):
    new_username: str = _USERNAME_FIELD


class UpdateAvatarBody(BaseModel):
    avatar_key: AvatarKey | None = None


class UpdateDisplayNameBody(BaseModel):
    display_name: str | None = Field(None, max_length=DISPLAY_NAME_MAX_LEN)


class UpdateBioBody(BaseModel):
    bio: str | None = Field(None, max_length=BIO_MAX_LEN)


class AppealBody(BaseModel):
    message: str = Field(..., min_length=1, max_length=APPEAL_MAX_LEN)
    request_unsilence: bool = False


@router.post("/create")
@limiter.limit("60/minute")
def create_user_route(
    request: Request,
    body: CreateUserBody,
    db: Session = Depends(get_db),
    claims: dict = Depends(get_token_claims),
):
    uid = claims["uid"]
    # Only a Firebase-verified address is stored (and so emailed); an
    # unverified one could be someone else's. Google/Apple arrive verified;
    # password sign-ups get it once they click the link and call this again.
    email = claims.get("email") if claims.get("email_verified") else None
    # Apple only returns the display name on the very first sign-in; Firebase
    # surfaces it via the `name` claim. Capture it here so accounts created
    # via Apple aren't stuck with a blank display name.
    display_name = claims.get("name")
    username = body.username
    if username is not None:
        # A repeat of a call whose response was lost: the name is the caller's
        # own, so it isn't "taken" and the client can safely retry.
        own = get_user(db, uid)
        already_theirs = own is not None and own.username == username
        if not already_theirs and not is_username_available(db, username):
            raise HTTPException(status_code=409, detail="Username already taken.")
    avatar = random.choice(VALID_AVATAR_KEYS) if username is not None else None
    user = create_user(
        db, uid, email, username, avatar,
        display_name=display_name,
        terms_version=TERMS_VERSION if body.accepted_terms else None,
    )
    if email and not user.email:
        # Row made before the address was verified: fill it in now. A stored
        # email is never overwritten or cleared here.
        user.email = email
        db.commit()
        db.refresh(user)
    if not user.username and claims.get("email"):
        # SSO sign-ups send no username: name them after their address, which
        # they can change in Settings. Without an address the client asks.
        user.username = username_from_email(db, claims["email"])
        user.avatar_key = user.avatar_key or random.choice(VALID_AVATAR_KEYS)
        db.commit()
        db.refresh(user)
    return user


@router.get("/me")
def get_current_user_route(
    db: Session = Depends(get_db), uid: str = Depends(get_current_user)
):
    user = get_user(db, uid)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user


@router.get("/linked-providers")
def get_linked_providers(uid: str = Depends(get_current_user)):
    """
    Return the auth providers currently linked to the Firebase account.

    Used by the settings UI to show e.g. "Apple — linked / not linked" and to
    decide whether to offer linkWithCredential(apple.com) or unlink. The actual
    link/unlink flow happens on the client via the Firebase SDK; this endpoint
    is read-only.
    """
    try:
        record = firebase_auth.get_user(uid)
    except firebase_auth.UserNotFoundError:
        raise HTTPException(status_code=404, detail="Firebase user not found.")

    providers = [
        {
            "provider_id": p.provider_id,  # e.g. "apple.com", "google.com", "password"
            "email": p.email,
            "display_name": p.display_name,
            "uid": p.uid,
        }
        for p in (record.provider_data or [])
    ]
    return {
        "email": record.email,
        "email_verified": record.email_verified,
        "providers": providers,
        "provider_ids": [p["provider_id"] for p in providers],
    }


@router.post("/sync-from-firebase")
def sync_from_firebase(
    db: Session = Depends(get_db),
    uid: str = Depends(get_current_user),
):
    """
    Re-read the Firebase user record and copy email / display_name into our
    local user row. Call after a successful linkWithCredential on the client
    (e.g. linking Apple to an existing account) — Apple may surface a fresh
    primary email or the name on the very first link, and we want the local
    DB to match.

    Display name is only filled if the local row doesn't already have one, so
    we don't clobber a name the user picked manually.
    """
    try:
        record = firebase_auth.get_user(uid)
    except firebase_auth.UserNotFoundError:
        raise HTTPException(status_code=404, detail="Firebase user not found.")

    user = db.query(User).filter_by(id=uid).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")

    changed = False
    # Only a verified address is copied; an existing email is never cleared.
    if record.email and record.email_verified and record.email != user.email:
        user.email = record.email
        changed = True
    if record.display_name and not user.display_name:
        user.display_name = record.display_name
        changed = True

    if changed:
        db.commit()
        db.refresh(user)
    return user


@router.post("/acknowledge-warning")
def acknowledge_warning(
    db: Session = Depends(get_db),
    uid: str = Depends(get_current_user),
):
    user = db.query(User).filter(User.id == uid).first()
    if user:
        user.has_unread_warning = False
        db.commit()
    return {"detail": "Warning acknowledged."}


@router.get("/account-status")
def get_account_status(
    uid: str = Depends(get_uid_only),
    db: Session = Depends(get_db),
):
    """Returns suspension/ban state. Uses token-only auth so suspended/banned users can reach it."""
    user = db.query(User).filter(User.id == uid).first()
    if not user:
        return {"is_banned": False, "is_suspended": False, "has_pending_appeal": False}

    now = datetime.now(timezone.utc)
    active_suspension = user.is_suspended and (
        user.suspended_until is None or now < user.suspended_until
    )
    pending_appeal = db.query(Appeal).filter_by(user_id=uid, status="pending").first()
    return {
        "is_banned": user.is_banned,
        "ban_reason": user.ban_reason,
        "is_suspended": active_suspension,
        "suspended_until": user.suspended_until,
        "suspension_reason": user.suspension_reason,
        "is_silenced": user.is_silenced,
        "silenced_until": user.silenced_until,
        "has_pending_appeal": pending_appeal is not None,
        "pending_appeal_requests_unsilence": (
            pending_appeal.request_unsilence if pending_appeal else False
        ),
    }


@router.post("/appeal")
def submit_appeal(
    body: AppealBody,
    uid: str = Depends(get_uid_only),
    db: Session = Depends(get_db),
):
    """Submit an appeal for a suspension or ban. Accessible without suspension/ban checks."""
    message = body.message.strip()
    if not message:
        raise HTTPException(status_code=422, detail="Appeal message cannot be empty.")

    user = db.query(User).filter(User.id == uid).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")

    now = datetime.now(timezone.utc)
    active_suspension = user.is_suspended and (
        user.suspended_until is None or now < user.suspended_until
    )
    if not user.is_banned and not active_suspension:
        raise HTTPException(
            status_code=400, detail="No active suspension or ban to appeal."
        )

    existing = db.query(Appeal).filter_by(user_id=uid, status="pending").first()
    if existing:
        raise HTTPException(
            status_code=409, detail="You already have a pending appeal."
        )

    is_silenced = user.is_silenced or (
        user.silenced_until is not None
        and datetime.now(timezone.utc) < user.silenced_until
    )
    appeal_type = "ban" if user.is_banned else "suspension"
    appeal = Appeal(
        user_id=uid,
        appeal_type=appeal_type,
        message=message,
        request_unsilence=body.request_unsilence and is_silenced,
    )
    db.add(appeal)
    db.commit()
    return {"detail": "Appeal submitted."}


@router.put("/update-email")
def update_email_route(
    body: UpdateEmailBody,
    db: Session = Depends(get_db),
    claims: dict = Depends(get_token_claims_strict),
):
    uid = claims["uid"]
    new_email = body.new_email
    token_email = claims.get("email", "")
    if not claims.get("email_verified"):
        raise HTTPException(
            status_code=403, detail="Email address is not verified in Firebase."
        )
    if token_email.lower() != str(new_email).lower():
        raise HTTPException(
            status_code=403, detail="Email does not match the verified Firebase email."
        )
    user = update_user_email(db, uid, new_email)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user


@router.put("/update-username")
def update_username_route(
    body: UpdateUsernameBody,
    db: Session = Depends(get_db),
    uid: str = Depends(get_current_user),
):
    user = update_username(db, uid, body.new_username)
    if user is None:
        raise HTTPException(status_code=409, detail="Username already taken.")
    return user


VALID_AVATAR_KEYS = [
    "blue",
    "purple",
    "green",
    "red",
    "orange",
    "teal",
    "pink",
    "yellow",
]


@router.put("/update-avatar")
def update_avatar_route(
    body: UpdateAvatarBody,
    db: Session = Depends(get_db),
    uid: str = Depends(get_current_user),
):
    user = update_avatar_key(db, uid, body.avatar_key)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found.")
    return user


@router.put("/update-display-name")
def update_display_name_route(
    body: UpdateDisplayNameBody,
    db: Session = Depends(get_db),
    uid: str = Depends(get_current_user),
):
    user = update_display_name(db, uid, body.display_name)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found.")
    return user


@router.put("/update-bio")
def update_bio_route(
    body: UpdateBioBody,
    db: Session = Depends(get_db),
    uid: str = Depends(get_current_user),
):
    user = db.query(User).filter_by(id=uid).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    user.bio = body.bio.strip() if body.bio else None
    db.commit()
    db.refresh(user)
    return user


@router.get("/check-username")
@limiter.limit("30/minute")
def check_username_route(
    request: Request,
    username: str = Query(
        ..., min_length=USERNAME_MIN_LEN, max_length=USERNAME_MAX_LEN, pattern=USERNAME_PATTERN
    ),
    db: Session = Depends(get_db),
):
    """Public endpoint — returns whether a username is available."""
    return {"available": is_username_available(db, username)}


@router.get("/check-email-banned")
@limiter.limit("10/minute")
def check_email_banned(
    request: Request,
    email: str = Query(...),
    db: Session = Depends(get_db),
):
    """Public endpoint — returns whether an email is on the ban list."""
    from app.models.banned_email import BannedEmail

    banned = (
        db.query(BannedEmail).filter(BannedEmail.email == email.lower().strip()).first()
        is not None
    )
    return {"banned": banned}


@router.get("/stats")
def get_stats_route(
    db: Session = Depends(get_db),
    uid: str = Depends(get_current_user),
):
    """Return aggregated stats for the current user."""
    return get_user_stats(db, uid)


@router.get("/watch-time-stats")
def get_watch_time_stats_route(
    year: int | None = Query(None),
    db: Session = Depends(get_db),
    uid: str = Depends(feature_gate("watch_time_stats")),
):
    """Return watch-time breakdown for Annual Wrapped / stats page."""
    return get_watch_time_stats(db, uid, year=year)


@router.get("/profile-summary")
def get_profile_summary(
    db: Session = Depends(get_db),
    uid: str = Depends(get_current_user),
):
    """Return all data needed for the own-profile page in a single request."""
    user = get_user(db, uid)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    user_data = {
        "id": user.id,
        "email": user.email,
        "username": user.username,
        "display_name": user.display_name,
        "avatar_key": user.avatar_key,
        "bio": user.bio,
        "profile_visibility": user.profile_visibility,
        "created_at": user.created_at,
        "subscription_tier": user.subscription_tier,
    }

    preview = get_profile_preview_data(db, uid)
    social = get_social_preview(db, uid)

    return {
        "user": user_data,
        "favorites": preview["favorites"],
        "watchlist": preview["watchlist"],
        "watched": preview["watched"],
        "friends": preview["friends"],
        "incoming_requests": social["incoming_requests"],
        "outgoing_requests": social["outgoing_requests"],
        "followers": social["followers"],
    }


@router.get("/profile/{username}")
def get_public_profile(
    username: str,
    db: Session = Depends(get_db),
    uid: str = Depends(get_current_user),
):
    """
    Return a user's public profile. Watchlist and watched lists are only
    included when the requesting user is an accepted friend.
    """
    target = db.query(User).filter(User.username == username).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")

    if target.id == uid:
        raise HTTPException(
            status_code=400, detail="Use /user/me for your own profile."
        )

    i_blocked = (
        db.query(Block)
        .filter(Block.blocker_id == uid, Block.blocked_id == target.id)
        .first()
    )
    they_blocked = (
        db.query(Block)
        .filter(Block.blocker_id == target.id, Block.blocked_id == uid)
        .first()
    )

    if they_blocked:
        raise HTTPException(status_code=404, detail="User not found.")
    if i_blocked:
        return {
            "id": target.id,
            "username": target.username,
            "display_name": target.display_name,
            "blocked_by_viewer": True,
        }

    visibility = target.profile_visibility or "friends_only"

    # Single query for all relationship rows between viewer and target
    friendship_rows = (
        db.query(Friendship)
        .filter(
            or_(
                and_(
                    Friendship.requester_id == uid, Friendship.addressee_id == target.id
                ),
                and_(
                    Friendship.requester_id == target.id, Friendship.addressee_id == uid
                ),
            )
        )
        .all()
    )

    is_friend = any(r.status == "accepted" for r in friendship_rows)
    pending = next(
        (
            r
            for r in friendship_rows
            if r.requester_id == uid
            and r.addressee_id == target.id
            and r.status == "pending"
        ),
        None,
    )
    following_row = next(
        (
            r
            for r in friendship_rows
            if r.requester_id == uid
            and r.addressee_id == target.id
            and r.status == "following"
        ),
        None,
    )
    followed_by_target = next(
        (
            r
            for r in friendship_rows
            if r.requester_id == target.id
            and r.addressee_id == uid
            and r.status == "following"
        ),
        None,
    )
    incoming_request = next(
        (
            r
            for r in friendship_rows
            if r.requester_id == target.id
            and r.addressee_id == uid
            and r.status == "pending"
        ),
        None,
    )

    profile = {
        "id": target.id,
        "username": target.username,
        "display_name": target.display_name,
        "bio": target.bio,
        "is_friend": is_friend,
        "profile_visibility": visibility,
        "pending_request_id": pending.id if pending else None,
        "incoming_request_id": incoming_request.id if incoming_request else None,
        "is_following": following_row is not None,
        "following_id": following_row.id if following_row else None,
        "is_followed_by_them": followed_by_target is not None,
    }

    # All profile content respects visibility setting
    can_see_details = visibility == "public" or (
        visibility == "friends_only" and is_friend
    )
    if can_see_details:
        profile["favorites"] = get_favorites(db, target.id)

        profile["watchlist"] = get_profile_watchlist(db, target.id)
        profile["watched"] = get_profile_watched(db, target.id)
        profile["friends"] = get_friends(db, target.id)

    return profile


@router.post("/complete-onboarding")
def complete_onboarding_route(
    db: Session = Depends(get_db),
    uid: str = Depends(get_current_user),
):
    user = db.query(User).filter_by(id=uid).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user.onboarding_completed = True
    db.commit()
    return {"onboarding_completed": True}


@router.post("/dismiss-letterboxd-prompt")
def dismiss_letterboxd_prompt(
    db: Session = Depends(get_db),
    uid: str = Depends(get_current_user),
):
    user = db.query(User).filter_by(id=uid).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user.letterboxd_prompted = True
    db.commit()
    return {"letterboxd_prompted": True}


@router.delete("/account")
def delete_account(
    db: Session = Depends(get_db),
    uid: str = Depends(get_current_user_strict),
):
    """
    Delete the current user's account and all associated data.
    Call this before deleting the Firebase auth account on the client.
    """
    delete_user_data(db, uid)

    try:
        firebase_auth.delete_user(uid)
    except firebase_auth.UserNotFoundError:
        pass

    return {"message": "Account deleted"}
