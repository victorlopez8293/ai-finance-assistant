import logging
import re
from dataclasses import dataclass
from uuid import UUID

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from httpx import HTTPError as HttpxError
from supabase_auth.errors import (
    AuthApiError,
    AuthInvalidJwtError,
    AuthRetryableError,
)

from app.settings import DASHBOARD_DATA_SOURCE
from app.supabase_client import (
    SupabaseNotConfiguredError,
    get_supabase_auth_client,
    get_supabase_user_id,
)


bearer_scheme = HTTPBearer(auto_error=False)
logger = logging.getLogger(__name__)
_JWT_SHAPE = re.compile(
    r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?![A-Za-z0-9_-])"
)


def _access_token_state(token):
    if not token:
        return "empty"

    parts = token.split(".") if isinstance(token, str) else ()
    if len(parts) != 3 or any(
        re.fullmatch(r"[A-Za-z0-9_-]+", part) is None for part in parts
    ):
        return "malformed"

    return "present"


def _safe_auth_error_message(error, token):
    message = getattr(error, "message", None)
    if not isinstance(message, str):
        message = str(error)
    if token:
        message = message.replace(token, "[REDACTED_ACCESS_TOKEN]")
    return _JWT_SHAPE.sub("[REDACTED_JWT]", message)


class InvalidAccessToken(Exception):
    pass


class SupabaseAuthUnavailableError(Exception):
    pass


@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: str
    access_token: str


def verify_access_token(access_token):
    token_state = _access_token_state(access_token)
    logger.info("Supabase auth token diagnostic: token_state=%s", token_state)

    try:
        auth_client = get_supabase_auth_client()
        try:
            response = auth_client.auth.get_user(access_token)
        except Exception as error:
            logger.warning(
                "Supabase auth.get_user failed: token_state=%s "
                "exception_type=%s status=%s api_message=%s",
                token_state,
                type(error).__name__,
                getattr(error, "status", None),
                _safe_auth_error_message(error, access_token),
            )
            raise
    except AuthInvalidJwtError as error:
        raise InvalidAccessToken from error
    except AuthApiError as error:
        if 400 <= error.status < 500 and error.status != 429:
            raise InvalidAccessToken from error
        raise SupabaseAuthUnavailableError from error
    except (AuthRetryableError, HttpxError, TimeoutError) as error:
        raise SupabaseAuthUnavailableError from error

    user = response.user if response else None
    if user is None or not user.id:
        logger.warning(
            "Supabase auth.get_user returned no user: token_state=%s",
            token_state,
        )
        raise InvalidAccessToken

    try:
        user_id = str(UUID(user.id))
    except ValueError as error:
        logger.warning(
            "Supabase auth.get_user returned a non-UUID user ID: "
            "token_state=%s exception_type=%s",
            token_state,
            type(error).__name__,
        )
        raise InvalidAccessToken from error

    return AuthenticatedUser(
        user_id=user_id,
        access_token=access_token,
    )


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    if credentials is None:
        logger.warning(
            "Supabase auth request has no bearer credentials: token_state=empty"
        )
        raise HTTPException(
            status_code=401,
            detail="Authentication is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if credentials.scheme.lower() != "bearer":
        logger.warning(
            "Supabase auth request has a non-bearer scheme: token_state=unavailable"
        )
        raise HTTPException(
            status_code=401,
            detail="Authentication is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        return verify_access_token(credentials.credentials)
    except InvalidAccessToken as error:
        raise HTTPException(
            status_code=401,
            detail="The access token is invalid or expired.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from error
    except (SupabaseNotConfiguredError, SupabaseAuthUnavailableError) as error:
        raise HTTPException(
            status_code=503,
            detail="Supabase authentication is currently unavailable.",
        ) from error


def get_dashboard_user(
    user: AuthenticatedUser = Depends(get_current_user),
):
    if DASHBOARD_DATA_SOURCE == "sqlite":
        # SQLite has no user_id column, so rollback must remain single-owner.
        try:
            current_owner_id = get_supabase_user_id()
        except SupabaseNotConfiguredError as error:
            raise HTTPException(
                status_code=503,
                detail="The SQLite rollback owner is not configured.",
            ) from error

        if user.user_id != current_owner_id:
            raise HTTPException(
                status_code=403,
                detail="SQLite rollback is restricted to the existing owner.",
            )

    return user
