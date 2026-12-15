from plaid.api import plaid_api
from plaid.configuration import Configuration
from plaid.api_client import ApiClient
from plaid.model.link_token_create_request import LinkTokenCreateRequest
from plaid.model.products import Products
from plaid.model.country_code import CountryCode
from plaid.model.item_public_token_exchange_request import ItemPublicTokenExchangeRequest
from plaid.model.accounts_get_request import AccountsGetRequest
from plaid.model.transactions_sync_request import TransactionsSyncRequest

from app.settings import PLAID_CLIENT_ID, PLAID_SECRET

configuration = Configuration(
    host="https://sandbox.plaid.com",
    api_key={
        "clientId": PLAID_CLIENT_ID,
        "secret": PLAID_SECRET,
    }
)

api_client = ApiClient(configuration)
client = plaid_api.PlaidApi(api_client)


def create_link_token(client_user_id):

    request = LinkTokenCreateRequest(
        user={"client_user_id": client_user_id},
        client_name="AI Finance Assistant",
        products=[Products("transactions")],
        country_codes=[CountryCode("US")],
        language="en"
    )

    response = client.link_token_create(request)

    return response.to_dict()


def exchange_public_token(public_token):

    request = ItemPublicTokenExchangeRequest(
        public_token=public_token
    )

    response = client.item_public_token_exchange(request)

    return response.to_dict()

def get_accounts(access_token):

    request = AccountsGetRequest(
        access_token=access_token
    )

    response = client.accounts_get(request)

    return response.to_dict()

def get_transactions(access_token):

    request = TransactionsSyncRequest(
        access_token=access_token
    )

    response = client.transactions_sync(request)

    return response.to_dict()