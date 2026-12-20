import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from supabase_auth.errors import AuthApiError

import app.main as main
from app.auth import (
    AuthenticatedUser,
    InvalidAccessToken,
    SupabaseAuthUnavailableError,
    get_current_user,
    get_dashboard_user,
    verify_access_token,
)
from app.supabase_client import get_supabase_user_client


USER_ID = "00000000-0000-0000-0000-000000000001"
OTHER_USER_ID = "00000000-0000-0000-0000-000000000002"
ACCESS_TOKEN = "verified-access-token"
USER = AuthenticatedUser(USER_ID, ACCESS_TOKEN)


class AuthTests(unittest.TestCase):
    def test_verify_access_token_returns_verified_user_identity(self):
        auth_client = SimpleNamespace(
            auth=SimpleNamespace(
                get_user=lambda token: SimpleNamespace(
                    user=SimpleNamespace(id=USER_ID),
                )
            )
        )

        with patch(
            "app.auth.get_supabase_auth_client",
            return_value=auth_client,
        ):
            result = verify_access_token(ACCESS_TOKEN)

        self.assertEqual(result, USER)

    def test_verify_access_token_rejects_invalid_auth_token(self):
        auth_client = SimpleNamespace(
            auth=SimpleNamespace(
                get_user=lambda token: (_ for _ in ()).throw(
                    AuthApiError("Invalid token.", 401, None)
                )
            )
        )

        with patch(
            "app.auth.get_supabase_auth_client",
            return_value=auth_client,
        ):
            with self.assertRaises(InvalidAccessToken):
                verify_access_token(ACCESS_TOKEN)

    def test_invalid_token_diagnostics_log_shape_and_api_error_without_token(self):
        auth_client = SimpleNamespace(
            auth=SimpleNamespace(
                get_user=lambda token: (_ for _ in ()).throw(
                    AuthApiError("Invalid token.", 401, None)
                )
            )
        )

        for token, expected_state in (
            ("", "empty"),
            ("not-a-jwt", "malformed"),
            ("header.payload.signature", "present"),
        ):
            with self.subTest(token_state=expected_state):
                with patch(
                    "app.auth.get_supabase_auth_client",
                    return_value=auth_client,
                ), self.assertLogs("app.auth", level="WARNING") as captured:
                    with self.assertRaises(InvalidAccessToken):
                        verify_access_token(token)

                diagnostic = "\n".join(captured.output)
                self.assertIn(f"token_state={expected_state}", diagnostic)
                self.assertIn("exception_type=AuthApiError", diagnostic)
                self.assertIn("status=401", diagnostic)
                self.assertIn("api_message=Invalid token.", diagnostic)
                if token:
                    self.assertNotIn(token, diagnostic)

    def test_auth_error_diagnostics_redact_access_token_from_api_message(self):
        token = "header.payload.signature"
        auth_client = SimpleNamespace(
            auth=SimpleNamespace(
                get_user=lambda access_token: (_ for _ in ()).throw(
                    AuthApiError(f"Invalid token: {access_token}", 401, None)
                )
            )
        )

        with patch(
            "app.auth.get_supabase_auth_client",
            return_value=auth_client,
        ), self.assertLogs("app.auth", level="WARNING") as captured:
            with self.assertRaises(InvalidAccessToken):
                verify_access_token(token)

        diagnostic = "\n".join(captured.output)
        self.assertIn(
            "api_message=Invalid token: [REDACTED_ACCESS_TOKEN]",
            diagnostic,
        )
        self.assertNotIn(token, diagnostic)

    def test_verify_access_token_surfaces_auth_service_failures(self):
        auth_client = SimpleNamespace(
            auth=SimpleNamespace(
                get_user=lambda token: (_ for _ in ()).throw(
                    AuthApiError("Auth unavailable.", 503, None)
                )
            )
        )

        with patch(
            "app.auth.get_supabase_auth_client",
            return_value=auth_client,
        ):
            with self.assertRaises(SupabaseAuthUnavailableError):
                verify_access_token(ACCESS_TOKEN)

    def test_missing_bearer_credentials_are_rejected(self):
        with self.assertRaises(HTTPException) as raised:
            get_current_user(None)

        self.assertEqual(raised.exception.status_code, 401)
        self.assertEqual(
            raised.exception.headers["WWW-Authenticate"],
            "Bearer",
        )

    def test_current_user_uses_verified_bearer_token(self):
        credentials = HTTPAuthorizationCredentials(
            scheme="Bearer",
            credentials=ACCESS_TOKEN,
        )

        with patch(
            "app.auth.verify_access_token",
            return_value=USER,
        ) as verify:
            result = get_current_user(credentials)

        self.assertEqual(result, USER)
        verify.assert_called_once_with(ACCESS_TOKEN)

    def test_dashboard_user_uses_authenticated_identity_only(self):
        with patch(
            "app.auth.DASHBOARD_DATA_SOURCE",
            "supabase",
        ), patch(
            "app.auth.get_supabase_user_id",
            side_effect=AssertionError("Static owner must not be used."),
        ) as static_owner:
            self.assertEqual(get_dashboard_user(USER), USER)
            other_user = AuthenticatedUser(OTHER_USER_ID, ACCESS_TOKEN)
            self.assertEqual(get_dashboard_user(other_user), other_user)
            static_owner.assert_not_called()

    def test_sqlite_rollback_remains_restricted_to_existing_owner(self):
        with patch("app.auth.DASHBOARD_DATA_SOURCE", "sqlite"), patch(
            "app.auth.get_supabase_user_id",
            return_value=USER_ID,
        ):
            self.assertEqual(get_dashboard_user(USER), USER)

        other_user = AuthenticatedUser(OTHER_USER_ID, ACCESS_TOKEN)
        with patch("app.auth.DASHBOARD_DATA_SOURCE", "sqlite"), patch(
            "app.auth.get_supabase_user_id",
            return_value=USER_ID,
        ):
            with self.assertRaises(HTTPException) as raised:
                get_dashboard_user(other_user)

        self.assertEqual(raised.exception.status_code, 403)

    def test_auth_status_reports_session_without_static_owner_lookup(self):
        result = main.auth_status(USER)

        self.assertEqual(result, {"authenticated": True})

    def test_auth_config_returns_only_public_configuration(self):
        with patch.object(main, "SUPABASE_URL", "https://example.supabase.co"), patch.object(
            main,
            "SUPABASE_ANON_KEY",
            "public-anon-key",
        ):
            result = main.auth_config()

        self.assertEqual(
            result,
            {
                "supabase_url": "https://example.supabase.co",
                "anon_key": "public-anon-key",
            },
        )
        self.assertNotIn("service_role_key", result)

    def test_auth_config_fails_when_public_key_is_missing(self):
        with patch.object(main, "SUPABASE_URL", "https://example.supabase.co"), patch.object(
            main,
            "SUPABASE_ANON_KEY",
            "",
        ):
            with self.assertRaises(HTTPException) as raised:
                main.auth_config()

        self.assertEqual(raised.exception.status_code, 503)

    def test_user_database_client_uses_the_bearer_token(self):
        postgrest = SimpleNamespace(auth=Mock())
        client = SimpleNamespace(postgrest=postgrest)

        with patch("supabase.create_client", return_value=client) as create_client:
            with patch("app.supabase_client.SUPABASE_URL", "https://example.supabase.co"), patch(
                "app.supabase_client.SUPABASE_ANON_KEY",
                "public-anon-key",
            ):
                result = get_supabase_user_client(ACCESS_TOKEN)

        self.assertIs(result, client)
        create_client.assert_called_once_with(
            "https://example.supabase.co",
            "public-anon-key",
        )
        postgrest.auth.assert_called_once_with(ACCESS_TOKEN)

    def test_dashboard_data_route_rejects_unauthenticated_requests(self):
        client = TestClient(main.app)
        with patch.object(main, "get_available_months") as dashboard_read:
            response = client.get("/months")

        self.assertEqual(response.status_code, 401)
        dashboard_read.assert_not_called()

    def test_monthly_transactions_route_rejects_unauthenticated_requests(self):
        client = TestClient(main.app)
        with patch.object(main, "get_monthly_transactions") as transaction_read:
            response = client.get("/monthly-transactions?month=2026-12")

        self.assertEqual(response.status_code, 401)
        transaction_read.assert_not_called()

    def test_authenticated_dashboard_request_preserves_route_response(self):
        client = TestClient(main.app)
        main.app.dependency_overrides[get_dashboard_user] = lambda: USER
        try:
            with patch.object(
                main,
                "get_available_months",
                return_value=["2026-12"],
            ):
                response = client.get("/months")
        finally:
            main.app.dependency_overrides.pop(get_dashboard_user, None)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), ["2026-12"])


if __name__ == "__main__":
    unittest.main()
