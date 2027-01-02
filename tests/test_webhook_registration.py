"""
Tests for Plaid webhook registration (Phase 2D-1 and Phase 2D-2).

Phase 2D-1: Link token webhook parameter
Phase 2D-2: Item webhook update endpoint
"""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import plaid_client
from app.plaid_client import (
    create_link_token,
    create_update_link_token,
    item_webhook_update,
)


class LinkTokenWebhookRegistrationTests(unittest.TestCase):
    """Test webhook registration in link token creation (Phase 2D-1)."""
    
    def tearDown(self):
        plaid_client.get_plaid_client.cache_clear()

    def test_create_link_token_includes_webhook_url_when_provided(self):
        """Webhook URL should be passed to Plaid when provided."""
        client = Mock()
        client.link_token_create.return_value = SimpleNamespace(
            to_dict=lambda: {
                "link_token": "test-link-token",
                "expiration": "2025-01-01T00:00:00Z",
            }
        )
        
        webhook_url = "https://ollidash.onrender.com/webhook/plaid"
        
        with patch.object(plaid_client, "get_plaid_client", return_value=client):
            result = create_link_token("user-123", "sandbox", webhook_url=webhook_url)
        
        self.assertIsNotNone(result)
        self.assertEqual(result["link_token"], "test-link-token")
        
        # Verify webhook was included in the request
        call_args = client.link_token_create.call_args
        self.assertIsNotNone(call_args)
        request = call_args.args[0]
        self.assertEqual(request.webhook, webhook_url)

    def test_create_link_token_works_without_webhook_url(self):
        """Link token should work when webhook_url is None."""
        client = Mock()
        client.link_token_create.return_value = SimpleNamespace(
            to_dict=lambda: {
                "link_token": "test-link-token",
                "expiration": "2025-01-01T00:00:00Z",
            }
        )
        
        with patch.object(plaid_client, "get_plaid_client", return_value=client):
            result = create_link_token("user-123", "sandbox", webhook_url=None)
        
        self.assertIsNotNone(result)
        self.assertEqual(result["link_token"], "test-link-token")
        
        # Verify webhook was not set
        call_args = client.link_token_create.call_args
        request = call_args.args[0]
        self.assertFalse(hasattr(request, 'webhook') and request.webhook)

    def test_create_update_link_token_includes_webhook_url_when_provided(self):
        """Update link token should include webhook URL when provided."""
        client = Mock()
        client.link_token_create.return_value = SimpleNamespace(
            to_dict=lambda: {
                "link_token": "test-update-link-token",
                "expiration": "2025-01-01T00:00:00Z",
            }
        )
        
        webhook_url = "https://ollidash.onrender.com/webhook/plaid"
        
        with patch.object(plaid_client, "get_plaid_client", return_value=client):
            result = create_update_link_token(
                "user-123",
                "test-access-token",
                "sandbox",
                webhook_url=webhook_url
            )
        
        self.assertIsNotNone(result)
        self.assertEqual(result["link_token"], "test-update-link-token")
        
        # Verify webhook was included in the request
        call_args = client.link_token_create.call_args
        request = call_args.args[0]
        self.assertEqual(request.webhook, webhook_url)

    def test_create_update_link_token_works_without_webhook_url(self):
        """Update link token should work when webhook_url is None."""
        client = Mock()
        client.link_token_create.return_value = SimpleNamespace(
            to_dict=lambda: {
                "link_token": "test-update-link-token",
                "expiration": "2025-01-01T00:00:00Z",
            }
        )
        
        with patch.object(plaid_client, "get_plaid_client", return_value=client):
            result = create_update_link_token(
                "user-123",
                "test-access-token",
                "sandbox",
                webhook_url=None
            )
        
        self.assertIsNotNone(result)
        self.assertEqual(result["link_token"], "test-update-link-token")
        
        # Verify webhook was not set
        call_args = client.link_token_create.call_args
        request = call_args.args[0]
        self.assertFalse(hasattr(request, 'webhook') and request.webhook)


class ItemWebhookUpdateTests(unittest.TestCase):
    """Test webhook registration for existing Items (Phase 2D-2)."""
    
    def tearDown(self):
        plaid_client.get_plaid_client.cache_clear()

    def test_item_webhook_update_registers_webhook_url(self):
        """Item webhook update should register webhook URL."""
        client = Mock()
        client.item_webhook_update.return_value = SimpleNamespace(
            to_dict=lambda: {
                "item": {
                    "item_id": "test-item-id",
                    "webhook": "https://ollidash.onrender.com/webhook/plaid",
                },
                "request_id": "test-request-id",
            }
        )
        
        webhook_url = "https://ollidash.onrender.com/webhook/plaid"
        
        with patch.object(plaid_client, "get_plaid_client", return_value=client):
            result = item_webhook_update(
                "test-access-token",
                webhook_url,
                "sandbox"
            )
        
        self.assertIsNotNone(result)
        self.assertEqual(result["item"]["webhook"], webhook_url)
        
        # Verify the request was made correctly
        call_args = client.item_webhook_update.call_args
        request = call_args.args[0]
        self.assertEqual(request.access_token, "test-access-token")
        self.assertEqual(request.webhook, webhook_url)

    def test_item_webhook_update_supports_multiple_environments(self):
        """Item webhook update should work in different environments."""
        client = Mock()
        client.item_webhook_update.return_value = SimpleNamespace(
            to_dict=lambda: {
                "item": {"webhook": "https://ollidash.onrender.com/webhook/plaid"},
                "request_id": "test-request-id",
            }
        )
        
        webhook_url = "https://ollidash.onrender.com/webhook/plaid"
        
        for environment in ["sandbox", "development", "production"]:
            with patch.object(plaid_client, "get_plaid_client", return_value=client):
                result = item_webhook_update(
                    "test-access-token",
                    webhook_url,
                    environment
                )
            
            self.assertIsNotNone(result)
            self.assertEqual(result["item"]["webhook"], webhook_url)


class WebhookEndpointTests(unittest.TestCase):
    """Test webhook registration endpoints in main.py."""
    
    def tearDown(self):
        plaid_client.get_plaid_client.cache_clear()
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main._call_plaid")
    @patch("app.main.get_current_user")
    def test_register_webhook_endpoint_returns_success_response(
        self,
        mock_get_user,
        mock_call_plaid,
        mock_get_item,
    ):
        """Endpoint should return success response when webhook is registered."""
        from app.main import register_item_webhook
        
        # Setup mocks
        mock_user = SimpleNamespace(user_id="test-user-id")
        mock_get_user.return_value = mock_user
        
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "sandbox",
        }
        
        mock_call_plaid.return_value = {
            "item": {
                "webhook": "https://ollidash.onrender.com/webhook/plaid",
            },
        }
        
        # Call the endpoint function directly
        result = register_item_webhook("test-item-id", mock_user)
        
        # Should return success response
        self.assertIn("status", result)
        self.assertEqual(result["status"], "webhook_registered")
        self.assertEqual(result["webhook"], "https://ollidash.onrender.com/webhook/plaid")
    
    @patch("app.main.PLAID_WEBHOOK_URL", "")
    @patch("app.main.get_current_user")
    def test_register_webhook_endpoint_fails_when_webhook_url_not_configured(
        self,
        mock_get_user,
    ):
        """Endpoint should return 503 when webhook URL is not configured."""
        from app.main import register_item_webhook
        from fastapi import HTTPException
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        mock_get_user.return_value = mock_user
        
        # Should raise HTTPException with 503 status
        with self.assertRaises(HTTPException) as context:
            register_item_webhook("test-item-id", mock_user)
        
        self.assertEqual(context.exception.status_code, 503)
        self.assertIn("not configured", context.exception.detail.lower())
    
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main.get_current_user")
    def test_register_webhook_validates_item_exists_and_is_active(
        self,
        mock_get_user,
        mock_get_item,
    ):
        """Endpoint should only allow registration for active Items."""
        from app.main import register_item_webhook, ItemNotFoundError
        from fastapi import HTTPException
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        mock_get_user.return_value = mock_user
        
        # Simulate item not found
        mock_get_item.side_effect = ItemNotFoundError("Item not found")
        
        # Should raise HTTPException with 404 status
        with self.assertRaises(ItemNotFoundError):
            register_item_webhook("nonexistent-item-id", mock_user)
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main.get_current_user")
    def test_register_webhook_validates_item_environment(
        self,
        mock_get_user,
        mock_get_item,
    ):
        """Endpoint should validate Item environment matches server."""
        from app.main import register_item_webhook
        from fastapi import HTTPException
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        mock_get_user.return_value = mock_user
        
        # Item with environment that doesn't match server's PLAID_ENV
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "development",  # Server is sandbox
        }
        
        # Should raise HTTPException with 400 status for environment mismatch
        with self.assertRaises(HTTPException) as context:
            register_item_webhook("test-item-id", mock_user)
        
        self.assertEqual(context.exception.status_code, 400)
        self.assertIn("environment", context.exception.detail.lower())
        self.assertIn("does not match", context.exception.detail.lower())
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main._call_plaid")
    @patch("app.main.get_current_user")
    def test_register_webhook_handles_plaid_api_failures(
        self,
        mock_get_user,
        mock_call_plaid,
        mock_get_item,
    ):
        """Endpoint should return 502 when Plaid API fails."""
        from app.main import register_item_webhook
        from plaid.exceptions import ApiException
        from fastapi import HTTPException
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        mock_get_user.return_value = mock_user
        
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "sandbox",
        }
        
        # Simulate Plaid API error
        mock_call_plaid.side_effect = ApiException(status=500, reason="Plaid API Error")
        
        # Should raise HTTPException with 502 status
        with self.assertRaises(HTTPException) as context:
            register_item_webhook("test-item-id", mock_user)
        
        self.assertEqual(context.exception.status_code, 502)
        self.assertIn("plaid", context.exception.detail.lower())
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main._call_plaid")
    @patch("app.main.get_current_user")
    def test_register_webhook_enforces_user_isolation(
        self,
        mock_get_user,
        mock_call_plaid,
        mock_get_item,
    ):
        """Endpoint should only allow registration for user's own Items."""
        from app.main import register_item_webhook
        
        mock_user = SimpleNamespace(user_id="user-123")
        mock_get_user.return_value = mock_user
        
        # _get_user_plaid_item will be called with the authenticated user_id
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "sandbox",
        }
        
        mock_call_plaid.return_value = {
            "item": {
                "webhook": "https://ollidash.onrender.com/webhook/plaid",
            },
        }
        
        # Call the endpoint
        result = register_item_webhook("test-item-id", mock_user)
        
        # Verify _get_user_plaid_item was called with the authenticated user's ID
        mock_get_item.assert_called_once()
        call_args = mock_get_item.call_args
        # First argument should be the authenticated user_id
        self.assertEqual(call_args[0][0], "user-123")
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main._call_plaid")
    @patch("app.main.get_current_user")
    def test_register_webhook_succeeds_with_matching_environment(
        self,
        mock_get_user,
        mock_call_plaid,
        mock_get_item,
    ):
        """Webhook registration should succeed when Item environment matches server."""
        from app.main import register_item_webhook
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        mock_get_user.return_value = mock_user
        
        # Item in sandbox environment matching server's PLAID_ENV=sandbox
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "sandbox",  # Matches server's PLAID_ENV
        }
        
        mock_call_plaid.return_value = {
            "item": {
                "webhook": "https://ollidash.onrender.com/webhook/plaid",
            },
        }
        
        # Should succeed
        result = register_item_webhook("test-item-id", mock_user)
        
        # Verify successful registration
        self.assertEqual(result["status"], "webhook_registered")
        self.assertEqual(result["webhook"], "https://ollidash.onrender.com/webhook/plaid")
        
        # Verify Plaid was actually called
        mock_call_plaid.assert_called_once()
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main._call_plaid")
    @patch("app.main.get_current_user")
    def test_register_webhook_rejects_mismatched_environment(
        self,
        mock_get_user,
        mock_call_plaid,
        mock_get_item,
    ):
        """Webhook registration should fail when Item environment doesn't match server."""
        from app.main import register_item_webhook
        from fastapi import HTTPException
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        mock_get_user.return_value = mock_user
        
        # Item in production environment but server configured for sandbox
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "production",  # Does NOT match server's PLAID_ENV=sandbox
        }
        
        # Should raise HTTPException with 400 status BEFORE calling Plaid
        with self.assertRaises(HTTPException) as context:
            register_item_webhook("test-item-id", mock_user)
        
        self.assertEqual(context.exception.status_code, 400)
        self.assertIn("does not match", context.exception.detail)
        self.assertIn("sandbox", context.exception.detail)
        self.assertIn("production", context.exception.detail)
        
        # Verify Plaid was NOT called (environment check happened first)
        mock_call_plaid.assert_not_called()
    
    @patch("app.main.PLAID_ENV", "production")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main._call_plaid")
    @patch("app.main.get_current_user")
    def test_register_webhook_prevents_sandbox_items_on_production_server(
        self,
        mock_get_user,
        mock_call_plaid,
        mock_get_item,
    ):
        """Webhook registration should prevent sandbox Items on production server."""
        from app.main import register_item_webhook
        from fastapi import HTTPException
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        mock_get_user.return_value = mock_user
        
        # Item in sandbox but server is production
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "sandbox",  # Does NOT match production
        }
        
        # Should reject immediately with 400
        with self.assertRaises(HTTPException) as context:
            register_item_webhook("test-item-id", mock_user)
        
        self.assertEqual(context.exception.status_code, 400)
        self.assertIn("sandbox", context.exception.detail.lower())
        self.assertIn("production", context.exception.detail.lower())
        
        # Verify Plaid was never called
        mock_call_plaid.assert_not_called()


class LinkTokenIntegrationTests(unittest.TestCase):
    """Integration tests for link token endpoints with webhook parameter."""
    
    def tearDown(self):
        plaid_client.get_plaid_client.cache_clear()

    def test_link_token_accepts_empty_webhook_url(self):
        """Link token should accept empty/None webhook URL."""
        client = Mock()
        client.link_token_create.return_value = SimpleNamespace(
            to_dict=lambda: {"link_token": "test-token"}
        )
        
        with patch.object(plaid_client, "get_plaid_client", return_value=client):
            # Should not raise even with empty string
            result = create_link_token("user-123", "sandbox", webhook_url="")
        
        self.assertIsNotNone(result)
        self.assertEqual(result["link_token"], "test-token")

    def test_link_token_preserves_backward_compatibility(self):
        """Link token should work with existing code that doesn't pass webhook_url."""
        client = Mock()
        client.link_token_create.return_value = SimpleNamespace(
            to_dict=lambda: {"link_token": "test-token"}
        )
        
        with patch.object(plaid_client, "get_plaid_client", return_value=client):
            # Call without webhook_url parameter (backward compatibility)
            result = create_link_token("user-123", "sandbox")
        
        self.assertIsNotNone(result)
        self.assertEqual(result["link_token"], "test-token")


class WebhookRegistrationErrorHandlingTests(unittest.TestCase):
    """Test error handling in webhook registration."""
    
    def tearDown(self):
        plaid_client.get_plaid_client.cache_clear()

    def test_item_webhook_update_handles_plaid_api_errors(self):
        """Item webhook update should propagate Plaid API errors."""
        from plaid.exceptions import ApiException
        
        client = Mock()
        client.item_webhook_update.side_effect = ApiException(
            status=400,
            reason="INVALID_ACCESS_TOKEN"
        )
        
        with patch.object(plaid_client, "get_plaid_client", return_value=client):
            with self.assertRaises(ApiException):
                item_webhook_update(
                    "invalid-token",
                    "https://ollidash.onrender.com/webhook/plaid",
                    "sandbox"
                )

    def test_link_token_handles_webhook_url_correctly(self):
        """Link token should handle webhook URL in request."""
        client = Mock()
        client.link_token_create.return_value = SimpleNamespace(
            to_dict=lambda: {"link_token": "test-token"}
        )
        
        webhook_url = "https://example.com/webhook"
        
        with patch.object(plaid_client, "get_plaid_client", return_value=client):
            create_link_token("user-123", "sandbox", webhook_url=webhook_url)
        
        # Verify the request was constructed with the webhook
        request = client.link_token_create.call_args.args[0]
        self.assertTrue(hasattr(request, 'webhook'))
        self.assertEqual(request.webhook, webhook_url)


class WebhookPersistenceTests(unittest.TestCase):
    """Test that webhook registration persists correctly."""
    
    def tearDown(self):
        plaid_client.get_plaid_client.cache_clear()

    def test_webhook_url_passed_to_all_link_token_flows(self):
        """Webhook URL should be passed in all link token creation flows."""
        client = Mock()
        client.link_token_create.return_value = SimpleNamespace(
            to_dict=lambda: {"link_token": "test-token"}
        )
        
        webhook_url = "https://ollidash.onrender.com/webhook/plaid"
        
        # Test initial connection
        with patch.object(plaid_client, "get_plaid_client", return_value=client):
            create_link_token("user-123", "sandbox", webhook_url=webhook_url)
        
        request1 = client.link_token_create.call_args.args[0]
        self.assertEqual(request1.webhook, webhook_url)
        
        # Test reconnection flow
        client.reset_mock()
        with patch.object(plaid_client, "get_plaid_client", return_value=client):
            create_update_link_token(
                "user-123",
                "test-access-token",
                "sandbox",
                webhook_url=webhook_url
            )
        
        request2 = client.link_token_create.call_args.args[0]
        self.assertEqual(request2.webhook, webhook_url)

    def test_webhook_registration_does_not_affect_existing_sync(self):
        """Webhook registration should not impact existing sync functionality."""
        # This is a structural test - ensure item_webhook_update
        # is separate from existing sync operations
        client = Mock()
        client.item_webhook_update.return_value = SimpleNamespace(
            to_dict=lambda: {"item": {"webhook": "https://test.com"}}
        )
        
        with patch.object(plaid_client, "get_plaid_client", return_value=client):
            result = item_webhook_update(
                "test-access-token",
                "https://test.com",
                "sandbox"
            )
        
        # Verify it's a separate API call (not merged with sync)
        self.assertTrue(client.item_webhook_update.called)
        self.assertFalse(client.transactions_sync.called)


class WebhookEndpointHTTPTests(unittest.TestCase):
    """Test webhook registration endpoint via HTTP (TestClient)."""
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main._call_plaid")
    def test_register_webhook_returns_http_200_on_success(
        self,
        mock_call_plaid,
        mock_get_item,
    ):
        """Successful webhook registration should return HTTP 200."""
        from fastapi.testclient import TestClient
        from app import main
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "sandbox",
        }
        
        mock_call_plaid.return_value = {"item": {"webhook": "https://ollidash.onrender.com/webhook/plaid"}}
        
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: mock_user
        try:
            response = client.post("/plaid-items/test-item-id/register-webhook")
        
            # Should return 200 with success response
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data["status"], "webhook_registered")
            self.assertEqual(data["item_id"], "test-item-id")
            self.assertEqual(data["webhook"], "https://ollidash.onrender.com/webhook/plaid")
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main._call_plaid")
    def test_register_webhook_passes_correct_arguments_to_plaid(
        self,
        mock_call_plaid,
        mock_get_item,
    ):
        """Webhook registration should pass correct arguments to Plaid."""
        from fastapi.testclient import TestClient
        from app import main
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "correct-access-token",
            "environment": "sandbox",
        }
        
        mock_call_plaid.return_value = {"item": {"webhook": "https://ollidash.onrender.com/webhook/plaid"}}
        
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: mock_user
        try:
            response = client.post("/plaid-items/test-item-id/register-webhook")
        
            # Verify correct arguments were passed to _call_plaid
            self.assertTrue(mock_call_plaid.called)
            call_args = mock_call_plaid.call_args
            # First arg should be item_webhook_update function
            self.assertEqual(call_args[0][0].__name__, "item_webhook_update")
            # Second arg should be access token
            self.assertEqual(call_args[0][1], "correct-access-token")
            # Third arg should be webhook URL
            self.assertEqual(call_args[0][2], "https://ollidash.onrender.com/webhook/plaid")
            # Fourth arg should be environment
            self.assertEqual(call_args[0][3], "sandbox")
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)
    
    @patch("app.main.PLAID_WEBHOOK_URL", "")
    def test_register_webhook_returns_http_503_when_url_not_configured(
        self,
    ):
        """Missing PLAID_WEBHOOK_URL should return HTTP 503."""
        from fastapi.testclient import TestClient
        from app import main
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: mock_user
        try:
            response = client.post("/plaid-items/test-item-id/register-webhook")
        
            # Should return 503 Service Unavailable
            self.assertEqual(response.status_code, 503)
            data = response.json()
            self.assertIn("not configured", data["detail"].lower())
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main.get_plaid_item")
    def test_register_webhook_returns_http_404_for_wrong_item_ownership(
        self,
        mock_get_plaid_item,
    ):
        """Wrong Item ownership should return HTTP 404."""
        from fastapi.testclient import TestClient
        from app import main
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        
        # Simulate item not found for this user
        from app.plaid_item_store import PlaidItemNotFoundError
        mock_get_plaid_item.side_effect = PlaidItemNotFoundError("Item not found for this user")
        
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: mock_user
        try:
            response = client.post("/plaid-items/wrong-item-id/register-webhook")
        
            # Should return 404 Not Found
            self.assertEqual(response.status_code, 404)
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main.get_plaid_item")
    def test_register_webhook_returns_http_409_for_inactive_items(
        self,
        mock_get_plaid_item,
    ):
        """Inactive Items should return HTTP 409 (Conflict - token unavailable)."""
        from fastapi.testclient import TestClient
        from app import main
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        
        # Simulate inactive item (token unavailable)
        from app.plaid_item_store import PlaidItemTokenUnavailableError
        mock_get_plaid_item.side_effect = PlaidItemTokenUnavailableError("The linked Plaid Item must be reconnected.")
        
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: mock_user
        try:
            response = client.post("/plaid-items/inactive-item-id/register-webhook")
        
            # Should return 409 Conflict - token unavailable
            self.assertEqual(response.status_code, 409)
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    def test_register_webhook_returns_http_400_for_environment_mismatch(
        self,
        mock_get_item,
    ):
        """Environment mismatch should return HTTP 400."""
        from fastapi.testclient import TestClient
        from app import main
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        
        # Item in production but server is sandbox
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "production",
        }
        
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: mock_user
        try:
            response = client.post("/plaid-items/test-item-id/register-webhook")
        
            # Should return 400 Bad Request
            self.assertEqual(response.status_code, 400)
            data = response.json()
            self.assertIn("does not match", data["detail"].lower())
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main._call_plaid")
    def test_register_webhook_returns_http_502_on_plaid_api_failure(
        self,
        mock_call_plaid,
        mock_get_item,
    ):
        """Plaid API failure should return HTTP 502."""
        from fastapi.testclient import TestClient
        from app import main
        from plaid.exceptions import ApiException
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "sandbox",
        }
        
        # Simulate Plaid API failure
        mock_call_plaid.side_effect = ApiException(status=500, reason="Plaid API Error")
        
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: mock_user
        try:
            response = client.post("/plaid-items/test-item-id/register-webhook")
        
            # Should return 502 Bad Gateway
            self.assertEqual(response.status_code, 502)
            data = response.json()
            self.assertIn("plaid", data["detail"].lower())
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main._call_plaid")
    def test_register_webhook_returns_http_502_on_connection_failure(
        self,
        mock_call_plaid,
        mock_get_item,
    ):
        """Connection failure should return HTTP 502."""
        from fastapi.testclient import TestClient
        from app import main
        from urllib3.exceptions import ConnectionError as Urllib3ConnectionError
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "sandbox",
        }
        
        # Simulate urllib3 connection failure
        mock_call_plaid.side_effect = Urllib3ConnectionError("Failed to resolve host")
        
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: mock_user
        try:
            response = client.post("/plaid-items/test-item-id/register-webhook")
        
            # Should return 502 Bad Gateway
            self.assertEqual(response.status_code, 502)
            data = response.json()
            self.assertIn("could not register", data["detail"].lower())
            # Verify no access_token in response
            self.assertNotIn("access_token", str(response.content))
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main._call_plaid")
    def test_register_webhook_returns_http_502_on_timeout(
        self,
        mock_call_plaid,
        mock_get_item,
    ):
        """Network timeout should return HTTP 502."""
        from fastapi.testclient import TestClient
        from app import main
        from urllib3.exceptions import TimeoutError as Urllib3TimeoutError
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "sandbox",
        }
        
        # Simulate urllib3 timeout failure
        mock_call_plaid.side_effect = Urllib3TimeoutError("Connection timed out")
        
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: mock_user
        try:
            response = client.post("/plaid-items/test-item-id/register-webhook")
        
            # Should return 502 Bad Gateway
            self.assertEqual(response.status_code, 502)
            data = response.json()
            self.assertIn("could not register", data["detail"].lower())
            # Verify no access_token in response
            self.assertNotIn("access_token", str(response.content))
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main._call_plaid")
    def test_register_webhook_returns_http_502_on_max_retry_error(
        self,
        mock_call_plaid,
        mock_get_item,
    ):
        """Max retry error should return HTTP 502."""
        from fastapi.testclient import TestClient
        from app import main
        from urllib3.exceptions import MaxRetryError as Urllib3MaxRetryError
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "sandbox",
        }
        
        # Simulate urllib3 max retry error
        mock_call_plaid.side_effect = Urllib3MaxRetryError(
            pool=None,
            url="https://api.plaid.com/...",
            reason=Exception("Max retries exceeded")
        )
        
        client = TestClient(main.app)
        main.app.dependency_overrides[main.get_current_user] = lambda: mock_user
        try:
            response = client.post("/plaid-items/test-item-id/register-webhook")
        
            # Should return 502 Bad Gateway
            self.assertEqual(response.status_code, 502)
            data = response.json()
            self.assertIn("could not register", data["detail"].lower())
            # Verify no access_token in response
            self.assertNotIn("access_token", str(response.content))
        finally:
            main.app.dependency_overrides.pop(main.get_current_user, None)
    
    def test_register_webhook_requires_authentication(self):
        """Missing authentication should return HTTP 401."""
        from fastapi.testclient import TestClient
        from app import main
        
        client = TestClient(main.app)
        response = client.post("/plaid-items/test-item-id/register-webhook")
        
        # Should return 401 Unauthorized
        self.assertEqual(response.status_code, 401)


class ReconnectionWebhookRegistrationTests(unittest.TestCase):
    """Test webhook registration during Item reconnection."""
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main.mark_plaid_item_reconnected")
    @patch("app.main._call_plaid")
    @patch("app.main.simple_transactions")
    @patch("app.main.get_current_user")
    def test_reconnect_complete_registers_webhook_when_configured(
        self,
        mock_get_user,
        mock_simple_tx,
        mock_call_plaid,
        mock_mark_reconnected,
        mock_get_item,
    ):
        """Webhook should be registered when reconnection completes."""
        from app.main import reconnect_complete
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        mock_get_user.return_value = mock_user
        
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "sandbox",
        }
        
        mock_call_plaid.return_value = {"item": {"webhook": "https://ollidash.onrender.com/webhook/plaid"}}
        mock_simple_tx.return_value = []
        
        # Call reconnect_complete
        result = reconnect_complete("test-item-id", mock_user)
        
        # Verify status was updated
        mock_mark_reconnected.assert_called_once_with("test-user-id", "test-item-id")
        
        # Verify webhook was registered (item_webhook_update is called via _call_plaid)
        self.assertTrue(mock_call_plaid.called)
        # Check that it was called with item_webhook_update
        call_args = mock_call_plaid.call_args
        self.assertEqual(call_args[0][0].__name__, "item_webhook_update")
        
        # Verify transactions were imported
        self.assertEqual(result["imported_count"], 0)
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main.mark_plaid_item_reconnected")
    @patch("app.main._call_plaid")
    @patch("app.main.simple_transactions")
    @patch("app.main.get_current_user")
    def test_reconnect_complete_skips_webhook_on_environment_mismatch(
        self,
        mock_get_user,
        mock_simple_tx,
        mock_call_plaid,
        mock_mark_reconnected,
        mock_get_item,
    ):
        """Webhook registration should be skipped when environments don't match."""
        from app.main import reconnect_complete
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        mock_get_user.return_value = mock_user
        
        # Item in production but server is sandbox
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "production",
        }
        
        mock_simple_tx.return_value = []
        
        # Call reconnect_complete
        result = reconnect_complete("test-item-id", mock_user)
        
        # Verify status was updated
        mock_mark_reconnected.assert_called_once()
        
        # Verify webhook was NOT registered (environment mismatch)
        mock_call_plaid.assert_not_called()
        
        # Verify transactions were still imported
        self.assertEqual(result["imported_count"], 0)
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main.mark_plaid_item_reconnected")
    @patch("app.main._call_plaid")
    @patch("app.main.simple_transactions")
    @patch("app.main.get_current_user")
    def test_reconnect_complete_continues_on_webhook_registration_failure(
        self,
        mock_get_user,
        mock_simple_tx,
        mock_call_plaid,
        mock_mark_reconnected,
        mock_get_item,
    ):
        """Reconnection should succeed even if webhook registration fails."""
        from app.main import reconnect_complete
        from plaid.exceptions import ApiException
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        mock_get_user.return_value = mock_user
        
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "sandbox",
        }
        
        # Simulate webhook registration failure
        mock_call_plaid.side_effect = ApiException(status=500, reason="Webhook registration failed")
        mock_simple_tx.return_value = [{"transaction_id": "tx-1"}]
        
        # Call reconnect_complete - should NOT raise
        result = reconnect_complete("test-item-id", mock_user)
        
        # Verify status was updated
        mock_mark_reconnected.assert_called_once()
        
        # Verify webhook update was attempted
        mock_call_plaid.assert_called_once()
        
        # Verify transactions were still imported
        self.assertEqual(result["imported_count"], 1)
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main.mark_plaid_item_reconnected")
    @patch("app.main._call_plaid")
    @patch("app.main.simple_transactions")
    @patch("app.main.get_current_user")
    def test_reconnect_continues_on_connection_failure(
        self,
        mock_get_user,
        mock_simple_tx,
        mock_call_plaid,
        mock_mark_reconnected,
        mock_get_item,
    ):
        """Reconnection should succeed even if webhook registration fails with connection error."""
        from app.main import reconnect_complete
        from urllib3.exceptions import ConnectionError as Urllib3ConnectionError
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        mock_get_user.return_value = mock_user
        
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "sandbox",
        }
        
        # Simulate connection failure
        mock_call_plaid.side_effect = Urllib3ConnectionError("Failed to resolve host")
        mock_simple_tx.return_value = [{"transaction_id": "tx-1"}]
        
        # Call reconnect_complete - should NOT raise
        result = reconnect_complete("test-item-id", mock_user)
        
        # Verify status was updated
        mock_mark_reconnected.assert_called_once()
        
        # Verify webhook update was attempted
        mock_call_plaid.assert_called_once()
        
        # Verify transactions were still imported despite webhook failure
        self.assertEqual(result["imported_count"], 1)
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main.mark_plaid_item_reconnected")
    @patch("app.main._call_plaid")
    @patch("app.main.simple_transactions")
    @patch("app.main.get_current_user")
    def test_reconnect_continues_on_timeout_error(
        self,
        mock_get_user,
        mock_simple_tx,
        mock_call_plaid,
        mock_mark_reconnected,
        mock_get_item,
    ):
        """Reconnection should succeed even if webhook registration times out."""
        from app.main import reconnect_complete
        from urllib3.exceptions import TimeoutError as Urllib3TimeoutError
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        mock_get_user.return_value = mock_user
        
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "sandbox",
        }
        
        # Simulate timeout failure
        mock_call_plaid.side_effect = Urllib3TimeoutError("Connection timed out")
        mock_simple_tx.return_value = [{"transaction_id": "tx-1"}]
        
        # Call reconnect_complete - should NOT raise
        result = reconnect_complete("test-item-id", mock_user)
        
        # Verify status was updated
        mock_mark_reconnected.assert_called_once()
        
        # Verify webhook update was attempted
        mock_call_plaid.assert_called_once()
        
        # Verify transactions were still imported despite webhook failure
        self.assertEqual(result["imported_count"], 1)
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "https://ollidash.onrender.com/webhook/plaid")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main.mark_plaid_item_reconnected")
    @patch("app.main._call_plaid")
    @patch("app.main.simple_transactions")
    @patch("app.main.logger")
    @patch("app.main.get_current_user")
    def test_reconnect_logs_generic_warning_on_transport_failure(
        self,
        mock_get_user,
        mock_logger,
        mock_simple_tx,
        mock_call_plaid,
        mock_mark_reconnected,
        mock_get_item,
    ):
        """Reconnection should log generic warning without exposing credentials."""
        from app.main import reconnect_complete
        from urllib3.exceptions import ConnectionError as Urllib3ConnectionError
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        mock_get_user.return_value = mock_user
        
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "sandbox",
        }
        
        # Simulate connection failure
        mock_call_plaid.side_effect = Urllib3ConnectionError("Failed to resolve host")
        mock_simple_tx.return_value = []
        
        # Call reconnect_complete
        result = reconnect_complete("test-item-id", mock_user)
        
        # Verify warning was logged
        mock_logger.warning.assert_called_once()
        log_msg = mock_logger.warning.call_args[0][0]
        
        # Verify log message contains item_id but not access_token
        self.assertIn("test-item-id", log_msg)
        self.assertNotIn("access_token", log_msg)
        self.assertNotIn("test-access-token", log_msg)
        
        # Verify exception type is logged generically
        # Note: urllib3.exceptions.ConnectionError is actually ProtocolError
        self.assertIn("ProtocolError", log_msg)
        
        # Verify transactions were still imported
        self.assertEqual(result["imported_count"], 0)
    
    @patch("app.main.PLAID_ENV", "sandbox")
    @patch("app.main.PLAID_WEBHOOK_URL", "")
    @patch("app.main._get_user_plaid_item")
    @patch("app.main.mark_plaid_item_reconnected")
    @patch("app.main._call_plaid")
    @patch("app.main.simple_transactions")
    @patch("app.main.get_current_user")
    def test_reconnect_complete_skips_webhook_when_url_not_configured(
        self,
        mock_get_user,
        mock_simple_tx,
        mock_call_plaid,
        mock_mark_reconnected,
        mock_get_item,
    ):
        """Webhook registration should be skipped when URL is not configured."""
        from app.main import reconnect_complete
        
        mock_user = SimpleNamespace(user_id="test-user-id")
        mock_get_user.return_value = mock_user
        
        mock_get_item.return_value = {
            "id": "test-item-id",
            "access_token": "test-access-token",
            "environment": "sandbox",
        }
        
        mock_simple_tx.return_value = []
        
        # Call reconnect_complete
        result = reconnect_complete("test-item-id", mock_user)
        
        # Verify status was updated
        mock_mark_reconnected.assert_called_once()
        
        # Verify webhook was NOT registered (URL not configured)
        mock_call_plaid.assert_not_called()
        
        # Verify transactions were still imported
        self.assertEqual(result["imported_count"], 0)


if __name__ == "__main__":
    unittest.main()
