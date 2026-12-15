import unittest
from unittest.mock import patch

from app import plaid_client
from app.plaid_client import (
    PlaidEnvironmentNotConfiguredError,
    get_plaid_client,
)


class PlaidClientEnvironmentTests(unittest.TestCase):
    def tearDown(self):
        get_plaid_client.cache_clear()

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
