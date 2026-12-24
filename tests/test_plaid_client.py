import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import plaid_client
from app.plaid_client import (
    PlaidEnvironmentNotConfiguredError,
    get_plaid_client,
)


class PlaidClientEnvironmentTests(unittest.TestCase):
    def tearDown(self):
        get_plaid_client.cache_clear()
        plaid_client.get_institution_logo.cache_clear()

    def test_institution_logo_requests_optional_metadata_and_is_cached(self):
        client = Mock()
        client.institutions_get_by_id.return_value = SimpleNamespace(
            to_dict=lambda: {"institution": {"logo": "encoded-logo"}}
        )
        with patch.object(plaid_client, "get_plaid_client", return_value=client):
            self.assertEqual(
                plaid_client.get_institution_logo("ins_test", "sandbox"),
                "encoded-logo",
            )
            plaid_client.get_institution_logo("ins_test", "sandbox")
        client.institutions_get_by_id.assert_called_once()
        request = client.institutions_get_by_id.call_args.args[0]
        self.assertTrue(request.options.include_optional_metadata)
        self.assertEqual(client.institutions_get_by_id.call_args.kwargs["_request_timeout"], 3)

    def test_plaid_client_selects_host_and_credentials_by_environment(self):
        configuration = {
            "sandbox": (
                "https://sandbox.plaid.com",
                "sandbox-client",
                "sandbox-secret",
            ),
            "production": (
                "https://production.plaid.com",
                "production-client",
                "production-secret",
            ),
        }

        with patch.object(plaid_client, "_ENVIRONMENT_CONFIG", configuration), patch.object(
            plaid_client,
            "ApiClient",
            side_effect=lambda value: value,
        ), patch.object(
            plaid_client.plaid_api,
            "PlaidApi",
            side_effect=lambda value: value,
        ):
            sandbox = get_plaid_client("sandbox")
            production = get_plaid_client("production")

        self.assertEqual(sandbox.host, "https://sandbox.plaid.com")
        self.assertEqual(sandbox.api_key["secret"], "sandbox-secret")
        self.assertEqual(production.host, "https://production.plaid.com")
        self.assertEqual(production.api_key["secret"], "production-secret")

    def test_transaction_sync_requests_original_and_counterparty_metadata(self):
        client = Mock()
        client.transactions_sync.return_value = SimpleNamespace(
            to_dict=lambda: {"added": []}
        )

        with patch.object(plaid_client, "get_plaid_client", return_value=client):
            plaid_client.get_transactions("access-token", "production")

        request = client.transactions_sync.call_args.args[0]
        self.assertTrue(request.options.include_original_description)
        self.assertTrue(request.options.include_personal_finance_category)
        self.assertTrue(request.options.include_logo_and_counterparty_beta)
        self.assertNotIn("cursor", request.to_dict())

    def test_missing_environment_credentials_fail_closed(self):
        configuration = {
            "production": (
                "https://production.plaid.com",
                "production-client",
                "",
            ),
        }

        with patch.object(plaid_client, "_ENVIRONMENT_CONFIG", configuration):
            with self.assertRaises(PlaidEnvironmentNotConfiguredError):
                get_plaid_client("production")


if __name__ == "__main__":
    unittest.main()
