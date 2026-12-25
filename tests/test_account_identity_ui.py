"""Install Playwright and Chromium (or use Edge on Windows) to run these tests."""

import json
import os
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

try:
    from playwright.sync_api import sync_playwright
except ModuleNotFoundError as error:
    if error.name != "playwright":
        raise
    sync_playwright = None


ITEM_IDS = (
    "00000000-0000-0000-0000-111111111111",
    "00000000-0000-0000-0000-222222222222",
)
PRODUCTION_ITEM_ID = "00000000-0000-0000-0000-333333333333"
HTML_PATH = Path(__file__).resolve().parents[1] / "app" / "templates" / "index.html"


class FinancialFlowUiContractTests(unittest.TestCase):
    def test_transaction_page_wires_flow_controls_and_reset_api(self):
        html = HTML_PATH.read_text(encoding="utf-8")

        self.assertIn("Automatic:", html)
        self.assertIn("Effective:", html)
        self.assertIn("Correction:", html)
        self.assertIn("Save correction", html)
        self.assertIn("Reset to automatic", html)
        self.assertIn("/flow?${query}", html)
        self.assertIn("{ method: 'DELETE' }", html)
        self.assertIn("body: JSON.stringify({ flow_type: flowType })", html)
        self.assertIn("category_revision", html)
        self.assertIn("operation_id", html)
        self.assertIn("Pending transactions are excluded from posted totals.", html)
        self.assertIn("Protected matched transaction", html)

    def test_flow_choices_follow_account_direction_safeguards(self):
        html = HTML_PATH.read_text(encoding="utf-8")

        self.assertIn("if (amount < 0)", html)
        self.assertIn("options.unshift('income')", html)
        self.assertIn("options.push('payment')", html)
        self.assertIn("const options = ['expense', 'transfer']", html)
        self.assertIn("preview.automatic_flow_type === 'payment'", html)
        self.assertIn("preview.automatic_flow_type === 'transfer'", html)


@unittest.skipUnless(sync_playwright, "Playwright is required for browser tests")
class AccountIdentityBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        edge = (
            Path(os.environ.get("PROGRAMFILES(X86)", ""))
            / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        )
        options = {"headless": True, "args": ["--disable-background-networking"]}
        if os.name == "nt" and edge.is_file():
            options["executable_path"] = str(edge)
        cls.browser = cls.playwright.chromium.launch(**options)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.items = [
            {
                "item_id": item_id,
                "institution_name": "Institution",
                "environment": "sandbox",
                "status": "reauth_required",
                "account_count": 1,
                "last_successful_sync_at": None,
                "can_archive_locally": True,
                "accounts": [
                    {"id": item_id, "mask": "0000", "subtype": "checking"}
                ],
            }
            for item_id in ITEM_IDS
        ]
        self.items.append({
            "item_id": PRODUCTION_ITEM_ID,
            "institution_name": "Test Bank",
            "environment": "production",
            "status": "active",
            "account_count": 1,
            "last_successful_sync_at": "2026-12-21T18:30:00+00:00",
            "accounts": [{"id": "production-account", "mask": "1234", "subtype": "checking"}],
        })
        self.mutations = []
        self.unexpected_requests = []
        self.months = []
        self.monthly_transactions = {}
        self.monthly_requests = []
        self.transaction_categories = []
        self.transaction_edits = []
        self.flow_edits = []
        self.transaction_edit_error = None
        self.flow_edit_error = None
        self.dashboard_requests = []
        self.context = self.browser.new_context(service_workers="block")
        self.page = self.context.new_page()
        self.page.route("**/*", self._route)

    def tearDown(self):
        self.context.close()
        self.assertEqual(self.unexpected_requests, [])

    def _route(self, route):
        request = route.request
        url = urlsplit(request.url)
        if url.hostname == "ollidash.test" and url.path == "/":
            route.fulfill(content_type="text/html", body=HTML_PATH.read_text(encoding="utf-8"))
            return
        if url.hostname == "esm.sh":
            route.fulfill(
                content_type="application/javascript",
                headers={"access-control-allow-origin": "*"},
                body=(
                    "export function createClient() { return { auth: { "
                    "onAuthStateChange() {}, async getSession() { return { data: "
                    "{ session: { access_token: 'fixture', user: { id: 'fixture-user' } } } }; } "
                    "} }; }"
                ),
            )
            return
        if url.hostname != "ollidash.test":
            route.fulfill(content_type="application/javascript", body="")
            return

        if url.path == "/auth-config":
            data = {"supabase_url": "http://fixture.invalid", "anon_key": "fixture"}
        elif url.path == "/auth/status":
            data = {"authenticated": True}
        elif url.path == "/plaid-items":
            data = self.items
        elif url.path == "/months":
            data = self.months
        elif url.path == "/recent-transactions":
            data = []
        elif url.path == "/transaction-categories":
            data = self.transaction_categories
        elif url.path == "/monthly-transactions":
            month = parse_qs(url.query).get("month", [""])[0]
            self.monthly_requests.append(month)
            data = self.monthly_transactions.get(month, [])
        elif url.path == "/dashboard-data":
            self.dashboard_requests.append(
                parse_qs(url.query).get("month", [""])[0]
            )
            data = {
                "income": 0, "expenses": 0, "refunds": 0, "net_cash_flow": 0,
                "categories": [],
            }
        elif request.method in {"PATCH", "DELETE"} and "/category" in url.path:
            transaction_id = url.path.split("/")[2]
            selected = (
                request.post_data_json.get("category")
                if request.method == "PATCH"
                else None
            )
            self.transaction_edits.append(
                (request.method, transaction_id, selected)
            )
            if self.transaction_edit_error:
                route.fulfill(
                    status=503,
                    content_type="application/json",
                    body=json.dumps({"detail": self.transaction_edit_error}),
                )
                return
            for transactions in self.monthly_transactions.values():
                for transaction in transactions:
                    if transaction["id"] == transaction_id:
                        transaction["custom_category"] = selected
                        transaction["category"] = (
                            selected or transaction["plaid_category"]
                        )
            data = {
                "transaction_id": transaction_id,
                "category": selected,
                "custom_category": selected,
            }
        elif request.method in {"PATCH", "DELETE"} and "/flow" in url.path:
            transaction_id = url.path.split("/")[2]
            selected = (
                request.post_data_json.get("flow_type")
                if request.method == "PATCH"
                else None
            )
            self.flow_edits.append((request.method, transaction_id, selected))
            if self.flow_edit_error:
                route.fulfill(
                    status=409 if "changed" in self.flow_edit_error.lower() else 503,
                    content_type="application/json",
                    body=json.dumps({"detail": self.flow_edit_error}),
                )
                return
            for transactions in self.monthly_transactions.values():
                for transaction in transactions:
                    if transaction["id"] == transaction_id:
                        transaction["custom_flow_type"] = selected
                        preview = transaction["classification_preview"]
                        preview["custom_flow_type"] = selected
                        preview["flow_type"] = (
                            selected or preview["automatic_flow_type"]
                        )
                        preview["needs_review"] = False if selected else True
                        transaction["category_revision"] += 1
            data = {
                "transaction_id": transaction_id,
                "custom_flow_type": selected,
                "automatic_flow_type": "transfer",
                "flow_type": selected or "transfer",
                "effective_flow_type": selected or "transfer",
                "is_flow_override": selected is not None,
                "category_revision": 2,
            }
        elif request.method in {"POST", "DELETE"} and url.path.startswith("/plaid-items/"):
            self.mutations.append((request.method, url.path, request.post_data_json))
            item_id = url.path.split("/")[2]
            item = next(item for item in self.items if item["item_id"] == item_id)
            item["status"] = (
                "archived_local_only" if url.path.endswith("/archive-local") else "disconnected"
            )
            item["account_count"] = 0
            data = {"status": item["status"], "plaid_revocation_verified": False}
        else:
            self.unexpected_requests.append((request.method, url.path))
            route.fulfill(status=404, content_type="application/json", body="{}")
            return
        route.fulfill(content_type="application/json", body=json.dumps(data))

    def _open_dashboard(self):
        self.page.goto("http://ollidash.test/", wait_until="domcontentloaded")
        self.page.locator(f'[data-item-id="{ITEM_IDS[0]}"]').wait_for()

    def _open_item(self, item_id):
        self.page.locator(f'[data-item-id="{item_id}"]').click()
        return self.page.locator("#account-dialog")

    def _respond_to_confirmation(self, action, accept):
        messages = []

        def respond(dialog):
            messages.append(dialog.message)
            if accept:
                dialog.accept()
            else:
                dialog.dismiss()

        self.page.once("dialog", respond)
        self.page.get_by_role("button", name=f"{action} for Institution").click()
        self.assertEqual(len(messages), 1)
        return messages[0]

    def test_archive_identifies_and_targets_each_duplicate_looking_item(self):
        self._open_dashboard()
        for item_id in ITEM_IDS:
            with self.subTest(item_id=item_id):
                tile = self.page.locator(f'[data-item-id="{item_id}"]')
                self.assertIn(item_id[-8:], tile.get_attribute("aria-label"))
                dialog = self._open_item(item_id)
                self.assertEqual(dialog.locator("#account-dialog-title").inner_text(), "Institution")
                self.assertIn("0000", dialog.locator("#account-dialog-detail").inner_text())
                self.assertEqual(
                    dialog.locator("#account-dialog-status").inner_text(),
                    "Reconnect needed · Sandbox",
                )
                self.assertEqual(
                    dialog.locator("#account-dialog-last-sync").inner_text(),
                    "Last successful sync: Never",
                )
                self.assertIn(item_id[-8:], dialog.locator("#account-dialog-item-id").inner_text())
                before = len(self.mutations)
                message = self._respond_to_confirmation("Archive locally", False)
                self.assertIn(item_id, message)
                self.assertIn("Sandbox", message)
                self.assertIn("does not revoke or verify Plaid access", message)
                self.assertEqual(len(self.mutations), before)
                self._respond_to_confirmation("Archive locally", True)
                dialog.wait_for(state="hidden")
                self.assertEqual(len(self.mutations), before + 1)
                self.assertEqual(
                    self.mutations[-1],
                    ("POST", f"/plaid-items/{item_id}/archive-local", {"confirm_local_only": True}),
                )

        dialog = self._open_item(PRODUCTION_ITEM_ID)
        self.assertEqual(dialog.locator("#account-dialog-title").inner_text(), "Test Bank")
        self.assertIn("1234", dialog.locator("#account-dialog-detail").inner_text())
        self.assertEqual(dialog.locator("#account-dialog-status").inner_text(), "Connected · Production")
        last_sync = dialog.locator("#account-dialog-last-sync").inner_text()
        self.assertTrue(last_sync.startswith("Last successful sync: "))
        self.assertNotIn("Never", last_sync)
        self.assertTrue(
            dialog.get_by_role(
                "button", name="Sync Transactions for Test Bank"
            ).is_visible()
        )
        self.assertIn(PRODUCTION_ITEM_ID[-8:], dialog.locator("#account-dialog-item-id").inner_text())

    def test_disconnect_identifies_and_targets_each_duplicate_looking_item(self):
        for item in self.items[:2]:
            item["status"] = "active"
            item["can_archive_locally"] = False
        self._open_dashboard()
        for item_id in ITEM_IDS:
            with self.subTest(item_id=item_id):
                dialog = self._open_item(item_id)
                before = len(self.mutations)
                message = self._respond_to_confirmation("Disconnect", False)
                self.assertEqual(len(self.mutations), before)
                self.assertIn(item_id, message)
                message = self._respond_to_confirmation("Disconnect", True)
                self.assertIn(item_id, message)
                self.assertIn("Sandbox", message)
                self.assertIn("Plaid access will be revoked", message)
                dialog.wait_for(state="hidden")
                self.assertEqual(len(self.mutations), before + 1)
                self.assertEqual(
                    self.mutations[-1], ("DELETE", f"/plaid-items/{item_id}", None)
                )

    def test_account_details_fit_small_mobile_viewport(self):
        self.page.set_viewport_size({"width": 320, "height": 700})
        self._open_dashboard()
        dialog = self._open_item(ITEM_IDS[0])
        self.assertIn(ITEM_IDS[0][-8:], dialog.locator("#account-dialog-item-id").inner_text())
        self.assertTrue(dialog.evaluate("(element) => element.scrollWidth <= element.clientWidth"))
        self.assertTrue(self.page.evaluate(
            "() => document.documentElement.scrollWidth <= document.documentElement.clientWidth"
        ))

    def test_monthly_navigation_and_bottom_nav_preserve_selected_month(self):
        self.months = ["2026-12", "2026-10"]
        self.transaction_categories = [
            "FOOD_AND_DRINK",
            "GENERAL_MERCHANDISE",
            "INCOME",
            "TRAVEL",
        ]
        self.monthly_transactions = {
            "2026-12": [
                {
                    "id": "newer",
                    "item_id": PRODUCTION_ITEM_ID,
                    "merchant": "Salary",
                    "amount": -1200,
                    "date": "2026-12-20",
                    "plaid_category": "INCOME",
                    "custom_category": None,
                    "custom_flow_type": None,
                    "category": "INCOME",
                    "account_name": "Everyday Checking",
                    "account_mask": "1234",
                    "pending": False,
                    "account_type": "depository",
                    "category_revision": 0,
                    "classification_preview": {
                        "flow_type": "ambiguous",
                        "automatic_flow_type": "ambiguous",
                        "custom_flow_type": None,
                        "candidate_flow_type": "income",
                        "needs_review": True,
                    },
                },
                {
                    "id": "older",
                    "item_id": PRODUCTION_ITEM_ID,
                    "merchant": "Market",
                    "amount": 42.5,
                    "date": "2026-12-02",
                    "plaid_category": "FOOD_AND_DRINK",
                    "custom_category": "GENERAL_MERCHANDISE",
                    "custom_flow_type": None,
                    "category": "GENERAL_MERCHANDISE",
                    "account_name": "Everyday Checking",
                    "account_mask": "1234",
                    "pending": True,
                    "account_type": "depository",
                    "category_revision": 0,
                    "classification_preview": {
                        "flow_type": "ambiguous",
                        "automatic_flow_type": "ambiguous",
                        "custom_flow_type": None,
                        "candidate_flow_type": "expense",
                        "needs_review": True,
                    },
                },
            ]
        }
        self.page.set_viewport_size({"width": 375, "height": 812})
        self._open_dashboard()

        select = self.page.locator("#month-select")
        select.fill("2026-11")
        select.press("Tab")
        self.page.locator("#view-all-transactions").click()
        self.page.locator("#transactions-view").wait_for(state="visible")
        self.page.get_by_text("No transactions found for November 2026.").wait_for()
        self.assertEqual(select.input_value(), "2026-11")
        self.assertTrue(
            self.page.locator('[data-page="transactions"].active').is_visible()
        )

        select.fill("2026-12")
        select.press("Tab")
        self.page.locator("#monthly-transactions").get_by_text("Salary").wait_for()
        self.assertEqual(
            self.page.locator("#monthly-transactions .transaction-row").count(),
            2,
        )
        transaction_text = self.page.locator("#monthly-transactions").inner_text()
        self.assertIn("Everyday Checking", transaction_text)
        self.assertIn("GENERAL MERCHANDISE", transaction_text)
        self.assertIn("Pending", transaction_text)
        self.assertIn("Income candidate", transaction_text)
        self.assertIn("Expense candidate", transaction_text)
        self.assertIn("Needs review", transaction_text)
        self.assertEqual(
            self.page.locator(
                "#monthly-transactions .transaction-category-select"
            ).count(),
            2,
        )
        self.assertTrue(
            self.page.locator(
                "#monthly-transactions .transaction-category-select"
            ).first.is_enabled()
        )
        self.assertEqual(
            self.page.locator(
                "#monthly-transactions .transaction-flow-control"
            ).count(),
            2,
        )

        salary_row = self.page.locator(
            "#monthly-transactions .transaction-row"
        ).filter(has_text="Salary")
        salary_row.locator(".transaction-category-select").select_option("TRAVEL")
        self.page.get_by_text("Transaction category updated.").wait_for()
        self.assertEqual(
            self.transaction_edits[-1],
            ("PATCH", "newer", "TRAVEL"),
        )
        self.assertIn("TRAVEL", salary_row.inner_text())
        self.assertIn("Income candidate", salary_row.inner_text())

        salary_row.locator(".transaction-flow-select").select_option("income")
        salary_row.get_by_role("button", name="Save correction").click()
        self.page.get_by_text("Financial classification updated.").wait_for()
        self.assertEqual(
            self.flow_edits[-1],
            ("PATCH", "newer", "income"),
        )
        self.assertIn("Correction: Active", salary_row.inner_text())
        self.assertIn("Effective: Income", salary_row.inner_text())
        self.assertIn("TRAVEL", salary_row.inner_text())

        salary_row.get_by_role(
            "button", name="Reset to automatic"
        ).click()
        self.page.get_by_text(
            "Transaction classification reset to automatic."
        ).wait_for()
        self.assertEqual(
            self.flow_edits[-1],
            ("DELETE", "newer", None),
        )
        self.assertIn("Correction: Automatic", salary_row.inner_text())

        self.flow_edit_error = (
            "The transaction classification changed; refresh and retry."
        )
        salary_row.locator(".transaction-flow-select").select_option("expense")
        salary_row.get_by_role("button", name="Save correction").click()
        self.page.get_by_text(
            "The transaction classification changed; refresh and retry."
        ).wait_for()
        self.assertIn("Correction: Automatic", salary_row.inner_text())
        self.assertIn("TRAVEL", salary_row.inner_text())
        self.flow_edit_error = None

        salary_row.locator(".transaction-category-select").select_option(
            "__reset_to_plaid__"
        )
        self.page.get_by_text("Transaction category reset to Plaid.").wait_for()
        self.assertEqual(
            self.transaction_edits[-1],
            ("DELETE", "newer", None),
        )
        self.assertIn("INCOME", salary_row.inner_text())

        self.transaction_edit_error = "Category editing requires recovery."
        salary_row.locator(".transaction-category-select").select_option("TRAVEL")
        self.page.get_by_text("Category editing requires recovery.").wait_for()
        self.assertIn("INCOME", salary_row.inner_text())
        self.assertTrue(
            salary_row.locator(".transaction-category-select").is_enabled()
        )
        market_row = self.page.locator(
            "#monthly-transactions .transaction-row"
        ).filter(has_text="Market")
        self.assertTrue(market_row.locator(".transaction-flow-select").is_disabled())
        self.assertIn(
            "Pending transactions are excluded from posted totals.",
            market_row.inner_text(),
        )

        self.page.locator('[data-page="dashboard"]').click()
        self.assertTrue(self.page.locator("#dashboard-view").is_visible())
        self.assertEqual(select.input_value(), "2026-12")
        self.page.locator('[data-page="transactions"]').click()
        self.assertEqual(select.input_value(), "2026-12")
        self.assertTrue(
            self.page.locator("#bottom-nav").evaluate(
                "(element) => getComputedStyle(element).position === 'fixed'"
            )
        )
        self.assertTrue(self.page.evaluate(
            "() => document.documentElement.scrollWidth <= document.documentElement.clientWidth"
        ))
        self.assertEqual(self.monthly_requests[-1], "2026-12")

        self.page.set_viewport_size({"width": 1280, "height": 900})
        self.assertTrue(self.page.locator("#bottom-nav").is_visible())
        self.assertTrue(self.page.evaluate(
            "() => document.documentElement.scrollWidth <= document.documentElement.clientWidth"
        ))

    def test_matched_payment_and_transfer_controls_are_protected(self):
        self.months = ["2026-12"]
        self.transaction_categories = ["LOAN_PAYMENTS", "TRANSFER_OUT"]
        self.monthly_transactions = {
            "2026-12": [
                {
                    "id": "card-payment",
                    "item_id": PRODUCTION_ITEM_ID,
                    "merchant": "Card payment",
                    "amount": -300,
                    "date": "2026-12-12",
                    "plaid_category": "LOAN_PAYMENTS",
                    "custom_category": None,
                    "custom_flow_type": None,
                    "category": "LOAN_PAYMENTS",
                    "account_name": "Card",
                    "account_type": "credit",
                    "category_revision": 0,
                    "pending": False,
                    "classification_preview": {
                        "flow_type": "payment",
                        "automatic_flow_type": "payment",
                        "custom_flow_type": None,
                        "candidate_flow_type": None,
                        "needs_review": False,
                    },
                },
                {
                    "id": "internal-transfer",
                    "item_id": PRODUCTION_ITEM_ID,
                    "merchant": "Internal transfer",
                    "amount": 500,
                    "date": "2026-12-11",
                    "plaid_category": "TRANSFER_OUT",
                    "custom_category": None,
                    "custom_flow_type": None,
                    "category": "TRANSFER_OUT",
                    "account_name": "Checking",
                    "account_type": "depository",
                    "category_revision": 0,
                    "pending": False,
                    "classification_preview": {
                        "flow_type": "transfer",
                        "automatic_flow_type": "transfer",
                        "custom_flow_type": None,
                        "candidate_flow_type": None,
                        "needs_review": False,
                    },
                },
            ]
        }
        self.page.set_viewport_size({"width": 375, "height": 812})
        self._open_dashboard()
        self.page.locator("#view-all-transactions").click()
        self.page.locator("#monthly-transactions").get_by_text(
            "Card payment"
        ).wait_for()

        controls = self.page.locator(
            "#monthly-transactions .transaction-flow-control"
        )
        self.assertEqual(controls.count(), 2)
        for index in range(2):
            control = controls.nth(index)
            self.assertTrue(control.locator("select").is_disabled())
            self.assertIn(
                "Protected matched transaction",
                control.inner_text(),
            )
            self.assertEqual(control.locator("option").count(), 1)
        self.assertTrue(self.page.evaluate(
            "() => document.documentElement.scrollWidth <= document.documentElement.clientWidth"
        ))


if __name__ == "__main__":
    unittest.main()
