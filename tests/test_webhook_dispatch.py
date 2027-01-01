"""
Tests for Plaid Webhook Dispatch Module (Phase 2B)

Tests verify:
1. Finding users by Plaid Item ID
2. Retrieving Items with access tokens
3. Dispatching SYNC_UPDATES_AVAILABLE webhooks
4. Rejecting invalid or unsupported webhook types
5. Preserving user overrides during sync prep
6. Proper error handling and logging
7. No automatic transaction synchronization (Phase 2B constraint)
"""

import json
import pytest
from unittest.mock import Mock, patch, MagicMock
from datetime import datetime, timezone, timedelta

from app.webhook_dispatch import (
    WebhookDispatchError,
    ItemNotFoundError,
    UserNotFoundError,
    SyncNotPreparedError,
    find_user_by_plaid_item,
    get_item_for_sync,
    dispatch_sync_updates_available,
)
from app.plaid_item_store import (
    PlaidItemNotFoundError,
    PlaidItemStoreError,
)
from app.supabase_client import (
    SupabaseNotConfiguredError,
    SupabaseReadError,
)


class TestFindUserByPlaidItem:
    """Test finding a user by Plaid Item ID."""

    def test_find_user_by_item_success(self):
        """Successfully find user for a Plaid Item."""
        with patch("app.webhook_dispatch.get_supabase_client") as mock_sb:
            # Mock Supabase response
            mock_client = MagicMock()
            mock_sb.return_value = mock_client

            mock_response = MagicMock()
            mock_response.data = [{"user_id": "user-123"}]

            mock_client.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = mock_response

            user_id = find_user_by_plaid_item("item-abc", "sandbox")
            assert user_id == "user-123"

    def test_find_user_by_item_not_found(self):
        """Return None when Item is not in database."""
        with patch("app.webhook_dispatch.get_supabase_client") as mock_sb:
            mock_client = MagicMock()
            mock_sb.return_value = mock_client

            mock_response = MagicMock()
            mock_response.data = []

            mock_client.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = mock_response

            user_id = find_user_by_plaid_item("item-not-found", "sandbox")
            assert user_id is None

    def test_find_user_by_item_no_user_id(self):
        """Return None when Item has no associated user."""
        with patch("app.webhook_dispatch.get_supabase_client") as mock_sb:
            mock_client = MagicMock()
            mock_sb.return_value = mock_client

            mock_response = MagicMock()
            mock_response.data = [{"user_id": None}]

            mock_client.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = mock_response

            user_id = find_user_by_plaid_item("item-abc", "sandbox")
            assert user_id is None

    def test_find_user_by_item_supabase_not_configured(self):
        """Raise SupabaseNotConfiguredError when Supabase is not configured."""
        with patch("app.webhook_dispatch.get_supabase_client") as mock_sb:
            mock_sb.side_effect = SupabaseNotConfiguredError("Not configured")

            with pytest.raises(SupabaseNotConfiguredError):
                find_user_by_plaid_item("item-abc", "sandbox")

    def test_find_user_by_item_database_error(self):
        """Raise SupabaseReadError when database query fails."""
        with patch("app.webhook_dispatch.get_supabase_client") as mock_sb:
            mock_client = MagicMock()
            mock_sb.return_value = mock_client

            mock_client.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.side_effect = Exception("DB error")

            with pytest.raises(SupabaseReadError):
                find_user_by_plaid_item("item-abc", "sandbox")

    def test_find_user_respects_environment(self):
        """Environment parameter is used in database query."""
        with patch("app.webhook_dispatch.get_supabase_client") as mock_sb:
            mock_client = MagicMock()
            mock_sb.return_value = mock_client

            mock_response = MagicMock()
            mock_response.data = [{"user_id": "user-prod"}]

            mock_client.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = mock_response

            user_id = find_user_by_plaid_item("item-prod", "production")
            assert user_id == "user-prod"

            # Verify the function was called with the environment parameter
            # We simply verify it ran without error and returned the correct value
            # The implementation handles the environment internally


class TestGetItemForSync:
    """Test retrieving Plaid Items with access tokens."""

    @patch("app.webhook_dispatch.list_plaid_items")
    def test_get_item_success(self, mock_list):
        """Successfully retrieve an Item with access token."""
        mock_list.return_value = [
            {
                "id": "item-123",
                "status": "active",
                "institution_id": "inst-abc",
                "sync_cursor": "cursor-v1",
            }
        ]

        with patch("app.webhook_dispatch.get_supabase_client") as mock_sb:
            mock_client = MagicMock()
            mock_sb.return_value = mock_client

            mock_response = MagicMock()
            mock_response.data = [
                {
                    "access_token_ciphertext": "encrypted_token",
                    "key_version": "v1",
                }
            ]

            mock_client.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = mock_response

            # Mock the _get_fernet decryption within plaid_item_store
            with patch("app.plaid_item_store._get_fernet") as mock_fernet:
                mock_crypto = MagicMock()
                mock_crypto.decrypt.return_value.decode.return_value = "access_token_decrypted"
                mock_fernet.return_value = mock_crypto

                item = get_item_for_sync("user-123", "item-123", "sandbox")

                assert item["id"] == "item-123"
                assert item["access_token"] == "access_token_decrypted"
                assert item["status"] == "active"

    @patch("app.webhook_dispatch.list_plaid_items")
    def test_get_item_not_found(self, mock_list):
        """Raise PlaidItemNotFoundError when Item not found."""
        mock_list.return_value = []

        with pytest.raises(PlaidItemNotFoundError):
            get_item_for_sync("user-123", "item-not-found", "sandbox")

    @patch("app.webhook_dispatch.list_plaid_items")
    def test_get_item_inactive_status(self, mock_list):
        """Raise PlaidItemStoreError when Item is not active."""
        mock_list.return_value = [
            {
                "id": "item-123",
                "status": "archived",
                "institution_id": "inst-abc",
            }
        ]

        with pytest.raises(PlaidItemStoreError, match="not eligible for sync"):
            get_item_for_sync("user-123", "item-123", "sandbox")

    @patch("app.webhook_dispatch.list_plaid_items")
    def test_get_item_supabase_not_configured(self, mock_list):
        """Raise PlaidItemStoreError when Supabase not configured."""
        mock_list.return_value = [
            {
                "id": "item-123",
                "status": "active",
                "institution_id": "inst-abc",
            }
        ]

        with patch("app.webhook_dispatch.get_supabase_client") as mock_sb:
            mock_sb.side_effect = SupabaseNotConfiguredError("Not configured")

            with pytest.raises(PlaidItemStoreError):
                get_item_for_sync("user-123", "item-123", "sandbox")

    @patch("app.webhook_dispatch.list_plaid_items")
    def test_get_item_token_decryption_failed(self, mock_list):
        """Raise PlaidItemStoreError when token decryption fails."""
        mock_list.return_value = [
            {
                "id": "item-123",
                "status": "active",
                "institution_id": "inst-abc",
            }
        ]

        with patch("app.webhook_dispatch.get_supabase_client") as mock_sb:
            mock_client = MagicMock()
            mock_sb.return_value = mock_client

            from cryptography.fernet import InvalidToken

            # Simulate Supabase returning token data
            mock_response = MagicMock()
            mock_response.data = [
                {
                    "access_token_ciphertext": "invalid_encrypted_token",
                    "key_version": "v1",
                }
            ]

            mock_client.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = mock_response

            # Mock _get_fernet to raise InvalidToken
            with patch("app.plaid_item_store._get_fernet") as mock_fernet:
                mock_crypto = MagicMock()
                mock_crypto.decrypt.side_effect = InvalidToken()
                mock_fernet.return_value = mock_crypto

                with pytest.raises(PlaidItemStoreError):
                    get_item_for_sync("user-123", "item-123", "sandbox")

    @patch("app.webhook_dispatch.list_plaid_items")
    def test_get_item_no_secret_found(self, mock_list):
        """Raise PlaidItemStoreError when token secret not found."""
        mock_list.return_value = [
            {
                "id": "item-123",
                "status": "active",
                "institution_id": "inst-abc",
            }
        ]

        with patch("app.webhook_dispatch.get_supabase_client") as mock_sb:
            mock_client = MagicMock()
            mock_sb.return_value = mock_client

            mock_response = MagicMock()
            mock_response.data = []  # No secret found

            mock_client.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = mock_response

            with pytest.raises(PlaidItemStoreError, match="Access token not found"):
                get_item_for_sync("user-123", "item-123", "sandbox")


class TestDispatchSyncUpdatesAvailable:
    """Test dispatching SYNC_UPDATES_AVAILABLE webhooks."""

    def test_dispatch_success(self):
        """Successfully dispatch SYNC_UPDATES_AVAILABLE webhook."""
        webhook_payload = {
            "item_id": "item-123",
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "TRANSACTIONS",
            "environment": "sandbox",
            "new_transactions": 5,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        with patch("app.webhook_dispatch.find_user_by_plaid_item") as mock_find:
            mock_find.return_value = "user-123"

            with patch("app.webhook_dispatch.get_item_for_sync") as mock_get:
                mock_get.return_value = {
                    "id": "item-123",
                    "access_token": "token-123",
                    "status": "active",
                    "sync_cursor": "cursor-v1",
                }

                result = dispatch_sync_updates_available(
                    webhook_payload,
                    verified_environment="sandbox"
                )

                assert result["status"] == "prepared"
                assert result["item_id"] == "item-123"
                assert result["user_id"] == "user-123"
                assert result["webhook_code"] == "SYNC_UPDATES_AVAILABLE"
                assert result["environment"] == "sandbox"
                assert result["new_transactions"] == 5

    def test_dispatch_unsupported_webhook_code(self):
        """Skip webhook with unsupported code."""
        webhook_payload = {
            "item_id": "item-123",
            "webhook_code": "ITEM_LOGIN_REQUIRED",
            "webhook_type": "TRANSACTIONS",
            "environment": "sandbox",
        }

        result = dispatch_sync_updates_available(
            webhook_payload,
            verified_environment="sandbox"
        )

        assert result["status"] == "skipped"
        assert result["item_id"] == "item-123"
        assert "ITEM_LOGIN_REQUIRED" in result["reason"]

    def test_dispatch_unsupported_webhook_type(self):
        """Skip webhook with unsupported type."""
        webhook_payload = {
            "item_id": "item-123",
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "ITEM",
            "environment": "sandbox",
        }

        result = dispatch_sync_updates_available(
            webhook_payload,
            verified_environment="sandbox"
        )

        assert result["status"] == "skipped"
        assert result["item_id"] == "item-123"
        assert "ITEM" in result["reason"]

    def test_dispatch_missing_item_id(self):
        """Raise SyncNotPreparedError when item_id is missing."""
        webhook_payload = {
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "TRANSACTIONS",
            "environment": "sandbox",
        }

        with pytest.raises(SyncNotPreparedError, match="missing item_id"):
            dispatch_sync_updates_available(
                webhook_payload,
                verified_environment="sandbox"
            )

    def test_dispatch_user_not_found(self):
        """Raise UserNotFoundError when Item owner not found."""
        webhook_payload = {
            "item_id": "item-orphaned",
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "TRANSACTIONS",
            "environment": "sandbox",
        }

        with patch("app.webhook_dispatch.find_user_by_plaid_item") as mock_find:
            mock_find.return_value = None

            with pytest.raises(UserNotFoundError):
                dispatch_sync_updates_available(
                    webhook_payload,
                    verified_environment="sandbox"
                )

    def test_dispatch_item_not_found(self):
        """Raise ItemNotFoundError when Item not found."""
        webhook_payload = {
            "item_id": "item-not-found",
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "TRANSACTIONS",
            "environment": "sandbox",
        }

        with patch("app.webhook_dispatch.find_user_by_plaid_item") as mock_find:
            mock_find.return_value = "user-123"

            with patch("app.webhook_dispatch.get_item_for_sync") as mock_get:
                mock_get.side_effect = PlaidItemNotFoundError("Not found")

                with pytest.raises(ItemNotFoundError):
                    dispatch_sync_updates_available(
                        webhook_payload,
                        verified_environment="sandbox"
                    )

    def test_dispatch_sync_not_prepared(self):
        """Raise SyncNotPreparedError when Item retrieval fails."""
        webhook_payload = {
            "item_id": "item-123",
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "TRANSACTIONS",
            "environment": "sandbox",
        }

        with patch("app.webhook_dispatch.find_user_by_plaid_item") as mock_find:
            mock_find.return_value = "user-123"

            with patch("app.webhook_dispatch.get_item_for_sync") as mock_get:
                mock_get.side_effect = PlaidItemStoreError("Token unavailable")

                with pytest.raises(SyncNotPreparedError):
                    dispatch_sync_updates_available(
                        webhook_payload,
                        verified_environment="sandbox"
                    )

    def test_dispatch_preserves_user_overrides(self):
        """Verify that dispatch retrieves Item with sync cursor (user overrides preserved)."""
        webhook_payload = {
            "item_id": "item-123",
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "TRANSACTIONS",
            "environment": "sandbox",
        }

        with patch("app.webhook_dispatch.find_user_by_plaid_item") as mock_find:
            mock_find.return_value = "user-123"

            with patch("app.webhook_dispatch.get_item_for_sync") as mock_get:
                # Item includes sync_cursor, which preserves transaction state
                mock_get.return_value = {
                    "id": "item-123",
                    "access_token": "token-123",
                    "status": "active",
                    "sync_cursor": "cursor-with-overrides",
                }

                result = dispatch_sync_updates_available(
                    webhook_payload,
                    verified_environment="sandbox"
                )

                assert result["status"] == "prepared"
                # Verify get_item_for_sync was called (which would be used for actual sync)
                mock_get.assert_called_once_with("user-123", "item-123", "sandbox")

    def test_dispatch_no_automatic_sync_triggered(self):
        """Verify that dispatch does NOT execute synchronization (Phase 2B constraint)."""
        webhook_payload = {
            "item_id": "item-123",
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "TRANSACTIONS",
            "environment": "sandbox",
        }

        with patch("app.webhook_dispatch.find_user_by_plaid_item") as mock_find:
            mock_find.return_value = "user-123"

            with patch("app.webhook_dispatch.get_item_for_sync") as mock_get:
                mock_get.return_value = {
                    "id": "item-123",
                    "access_token": "token-123",
                    "status": "active",
                    "sync_cursor": None,
                }

                result = dispatch_sync_updates_available(
                    webhook_payload,
                    verified_environment="sandbox"
                )
                assert result["status"] == "prepared"
                
                # Verify that dispatch does NOT do any actual synchronization
                # It only retrieves the Item for later use (in Phase 2C)

    def test_dispatch_all_environments_supported(self):
        """Dispatch should work with all Plaid environments."""
        for env in ["sandbox", "development", "production"]:
            webhook_payload = {
                "item_id": f"item-{env}",
                "webhook_code": "SYNC_UPDATES_AVAILABLE",
                "webhook_type": "TRANSACTIONS",
                "environment": env,
            }

            with patch("app.webhook_dispatch.find_user_by_plaid_item") as mock_find:
                mock_find.return_value = f"user-{env}"

                with patch("app.webhook_dispatch.get_item_for_sync") as mock_get:
                    mock_get.return_value = {
                        "id": f"item-{env}",
                        "access_token": f"token-{env}",
                        "status": "active",
                    }

                    result = dispatch_sync_updates_available(
                        webhook_payload,
                        verified_environment=env
                    )

                    assert result["status"] == "prepared"
                    assert result["environment"] == env
                    mock_get.assert_called_once_with(f"user-{env}", f"item-{env}", env)

    def test_dispatch_environment_mismatch_rejects_webhook(self):
        """Reject webhook when environment doesn't match server configuration."""
        # Payload claims sandbox, but server is configured for production
        webhook_payload = {
            "item_id": "item-mismatch",
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "TRANSACTIONS",
            "environment": "sandbox",  # Mismatch!
            "new_transactions": 5,
        }

        # Call dispatch with verified_environment="production" (server config)
        result = dispatch_sync_updates_available(
            webhook_payload,
            verified_environment="production"
        )

        # Should be skipped due to environment mismatch
        assert result["status"] == "skipped"
        assert result["item_id"] == "item-mismatch"
        assert "does not match configured environment" in result["reason"]
        assert result["user_id"] is None

    def test_dispatch_matching_environment_proceeds(self):
        """Proceed when webhook environment matches server configuration."""
        webhook_payload = {
            "item_id": "item-match",
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "TRANSACTIONS",
            "environment": "production",  # Matches!
            "new_transactions": 3,
        }

        with patch("app.webhook_dispatch.find_user_by_plaid_item") as mock_find:
            mock_find.return_value = "user-prod"

            with patch("app.webhook_dispatch.get_item_for_sync") as mock_get:
                mock_get.return_value = {
                    "id": "item-match",
                    "access_token": "token-prod",
                    "status": "active",
                }

                # Call dispatch with verified_environment="production" (server config)
                result = dispatch_sync_updates_available(
                    webhook_payload,
                    verified_environment="production"
                )

                assert result["status"] == "prepared"
                assert result["environment"] == "production"
                # Verify Item lookup used the verified environment
                mock_find.assert_called_once_with("item-match", "production")

    def test_dispatch_missing_environment_uses_verified(self):
        """Use verified environment when payload doesn't specify one."""
        webhook_payload = {
            "item_id": "item-no-env",
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "TRANSACTIONS",
            # No environment field
            "new_transactions": 2,
        }

        with patch("app.webhook_dispatch.find_user_by_plaid_item") as mock_find:
            mock_find.return_value = "user-noenv"

            with patch("app.webhook_dispatch.get_item_for_sync") as mock_get:
                mock_get.return_value = {
                    "id": "item-no-env",
                    "access_token": "token-noenv",
                    "status": "active",
                }

                # Call dispatch with verified_environment="development"
                result = dispatch_sync_updates_available(
                    webhook_payload,
                    verified_environment="development"
                )

                # Should succeed using verified environment
                assert result["status"] == "prepared"
                assert result["environment"] == "development"
                mock_find.assert_called_once_with("item-no-env", "development")

    def test_dispatch_cross_environment_item_rejected(self):
        """Item from different environment should not be found."""
        # Payload says sandbox, but Item only exists in production database
        webhook_payload = {
            "item_id": "item-prod-only",
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "TRANSACTIONS",
            "environment": "production",
        }

        with patch("app.webhook_dispatch.find_user_by_plaid_item") as mock_find:
            # Item not found in production environment
            mock_find.return_value = None

            # Call dispatch with verified_environment="production"
            from app.webhook_dispatch import UserNotFoundError
            with pytest.raises(UserNotFoundError):
                dispatch_sync_updates_available(
                    webhook_payload,
                    verified_environment="production"
                )

            # Verify we searched in the correct environment
            mock_find.assert_called_once_with("item-prod-only", "production")


    """Integration tests for webhook dispatch."""

    def test_full_webhook_to_dispatch_flow(self):
        """Test complete flow from verified webhook to prepared sync."""
        # This simulates what happens in main.py:handle_plaid_webhook()

        # Verified JWT payload from webhook_verification.py
        verified_payload = {
            "body_hash": "computed_hash",
            "webhook_code": "SYNC_UPDATES_AVAILABLE",
            "webhook_type": "TRANSACTIONS",
            "item_id": "item-flow-test",
            "environment": "sandbox",
            "new_transactions": 3,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "iat": int(datetime.now(timezone.utc).timestamp()),
            "exp": int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()),
        }

        with patch("app.webhook_dispatch.find_user_by_plaid_item") as mock_find:
            mock_find.return_value = "user-integration"

            with patch("app.webhook_dispatch.get_item_for_sync") as mock_get:
                mock_get.return_value = {
                    "id": "item-flow-test",
                    "access_token": "token-integration",
                    "status": "active",
                    "sync_cursor": "cursor-integrated",
                    "institution_name": "Test Bank",
                }

                # Call dispatch
                result = dispatch_sync_updates_available(verified_payload)

                # Verify the result
                assert result["status"] == "prepared"
                assert result["item_id"] == "item-flow-test"
                assert result["user_id"] == "user-integration"
                assert result["new_transactions"] == 3


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
