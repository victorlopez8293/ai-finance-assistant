from functools import lru_cache

from plaid.api import plaid_api
from plaid.configuration import Configuration
from plaid.api_client import ApiClient
from plaid.model.link_token_create_request import LinkTokenCreateRequest
from plaid.model.products import Products
from plaid.model.country_code import CountryCode
from plaid.model.item_public_token_exchange_request import ItemPublicTokenExchangeRequest
from plaid.model.accounts_get_request import AccountsGetRequest
from plaid.model.transactions_sync_request import TransactionsSyncRequest
from plaid.model.item_get_request import ItemGetRequest
from plaid.model.item_remove_request import ItemRemoveRequest
from plaid.model.item_webhook_update_request import ItemWebhookUpdateRequest
from plaid.model.institutions_get_by_id_request import InstitutionsGetByIdRequest
from plaid.model.institutions_get_by_id_request_options import InstitutionsGetByIdRequestOptions

from app.settings import (
    PLAID_DEVELOPMENT_CLIENT_ID,
    PLAID_DEVELOPMENT_SECRET,
    PLAID_PRODUCTION_CLIENT_ID,
    PLAID_PRODUCTION_SECRET,
    PLAID_SANDBOX_CLIENT_ID,
    PLAID_SANDBOX_SECRET,
)


class PlaidEnvironmentNotConfiguredError(Exception):
    pass


_ENVIRONMENT_CONFIG = {
    "sandbox": (
        "https://sandbox.plaid.com",
        PLAID_SANDBOX_CLIENT_ID,
        PLAID_SANDBOX_SECRET,
    ),
    "development": (
        "https://development.plaid.com",
        PLAID_DEVELOPMENT_CLIENT_ID,
        PLAID_DEVELOPMENT_SECRET,
    ),
    "production": (
        "https://production.plaid.com",
        PLAID_PRODUCTION_CLIENT_ID,
        PLAID_PRODUCTION_SECRET,
    ),
}


@lru_cache(maxsize=3)
def get_plaid_client(environment):
    configuration_values = _ENVIRONMENT_CONFIG.get(environment)
    if configuration_values is None:
        raise PlaidEnvironmentNotConfiguredError(
            "The requested Plaid environment is not supported."
        )

    host, client_id, secret = configuration_values
    if not client_id or not secret:
        raise PlaidEnvironmentNotConfiguredError(
            f"Plaid credentials are not configured for {environment}."
        )

    configuration = Configuration(
        host=host,
        api_key={
            "clientId": client_id,
            "secret": secret,
        },
    )
    return plaid_api.PlaidApi(ApiClient(configuration))


def create_link_token(client_user_id, environment="sandbox", webhook_url=None):

    request = LinkTokenCreateRequest(
        user={"client_user_id": client_user_id},
        client_name="AI Finance Assistant",
        products=[Products("transactions")],
        country_codes=[CountryCode("US")],
        language="en"
    )
    
    if webhook_url:
        request.webhook = webhook_url

    response = get_plaid_client(environment).link_token_create(request)

    return response.to_dict()


def create_update_link_token(client_user_id, access_token, environment="sandbox", webhook_url=None):
    request = LinkTokenCreateRequest(
        user={"client_user_id": client_user_id},
        client_name="AI Finance Assistant",
        access_token=access_token,
        country_codes=[CountryCode("US")],
        language="en",
    )
    
    if webhook_url:
        request.webhook = webhook_url
    
    response = get_plaid_client(environment).link_token_create(request)
    return response.to_dict()


def exchange_public_token(public_token, environment="sandbox"):

    request = ItemPublicTokenExchangeRequest(
        public_token=public_token
    )

    response = get_plaid_client(environment).item_public_token_exchange(request)

    return response.to_dict()

def get_accounts(access_token, environment="sandbox"):

    request = AccountsGetRequest(
        access_token=access_token
    )

    response = get_plaid_client(environment).accounts_get(request)

    return response.to_dict()


def get_item_metadata(access_token, environment="sandbox"):
    client = get_plaid_client(environment)
    item_response = client.item_get(
        ItemGetRequest(access_token=access_token)
    ).to_dict()
    institution_id = (item_response.get("item") or {}).get("institution_id")
    if not institution_id:
        return {"institution_id": None, "institution_name": None}

    institution_response = client.institutions_get_by_id(
        InstitutionsGetByIdRequest(
            institution_id=institution_id,
            country_codes=[CountryCode("US")],
        )
    ).to_dict()
    institution = institution_response.get("institution") or {}
    return {
        "institution_id": institution_id,
        "institution_name": institution.get("name"),
    }


@lru_cache(maxsize=256)
def get_institution_logo(institution_id, environment="sandbox"):
    response = get_plaid_client(environment).institutions_get_by_id(
        InstitutionsGetByIdRequest(
            institution_id=institution_id,
            country_codes=[CountryCode("US")],
            options=InstitutionsGetByIdRequestOptions(
                include_optional_metadata=True,
            ),
        ),
        _request_timeout=3,
    ).to_dict()
    return (response.get("institution") or {}).get("logo")


def remove_item(access_token, environment="sandbox"):
    request = ItemRemoveRequest(access_token=access_token)
    response = get_plaid_client(environment).item_remove(request)
    return response.to_dict()


def get_transactions(access_token, environment="sandbox", cursor=None):

    request_fields = {"access_token": access_token}
    if cursor is not None:
        request_fields["cursor"] = cursor
    request = TransactionsSyncRequest(**request_fields)

    response = get_plaid_client(environment).transactions_sync(request)

    return response.to_dict()


def item_webhook_update(access_token, webhook_url, environment="sandbox"):
    """Register or update webhook URL for a Plaid Item."""
    request = ItemWebhookUpdateRequest(
        access_token=access_token,
        webhook=webhook_url
    )
    
    response = get_plaid_client(environment).item_webhook_update(request)
    return response.to_dict()