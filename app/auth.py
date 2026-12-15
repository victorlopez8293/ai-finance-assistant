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

from app.supabase_client import (
    SupabaseNotConfiguredError,
    get_supabase_auth_client,
    get_supabase_user_id,
)


bearer_scheme = HTTPBearer(auto_error=False)


class InvalidAccessToken(Exception):
    pass


class SupabaseAuthUnavailableError(Exception):
    pass


@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: str
    access_token: str


def verify_access_token(access_token):
    try:
        response = get_supabase_auth_client().auth.get_user(access_token)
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
        raise InvalidAccessToken

    try:
        user_id = str(UUID(user.id))
    except ValueError as error:
        raise InvalidAccessToken from error

    return AuthenticatedUser(
        user_id=user_id,
        access_token=access_token,
    )


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    if credentials is None or credentials.scheme.lower() != "bearer":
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
    try:
        current_owner_id = get_supabase_user_id()
    except SupabaseNotConfiguredError as error:
        raise HTTPException(
            status_code=503,
            detail="The existing dashboard owner is not configured.",
        ) from error

    if user.user_id != current_owner_id:
        raise HTTPException(
            status_code=403,
            detail="This account does not own the existing dashboard data.",
        )

    return user
