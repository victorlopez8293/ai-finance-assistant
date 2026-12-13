from functools import lru_cache
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from app.settings import SUPABASE_KEY, SUPABASE_URL


class SupabaseNotConfiguredError(Exception):
    pass


class SupabaseConnectionError(Exception):
    pass


@lru_cache(maxsize=1)
def get_supabase_client():
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise SupabaseNotConfiguredError(
            "Set SUPABASE_URL and SUPABASE_PUBLISHABLE_KEY or SUPABASE_ANON_KEY."
        )

    from supabase import create_client

    return create_client(SUPABASE_URL, SUPABASE_KEY)


def check_supabase_connection():
    get_supabase_client()

    request = Request(
        f"{SUPABASE_URL.rstrip('/')}/rest/v1/",
        headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
        },
    )

    try:
        with urlopen(request, timeout=5) as response:
            if response.status != 200:
                raise SupabaseConnectionError(
                    "Supabase REST API returned an unsuccessful response."
                )
    except (HTTPError, URLError, TimeoutError) as error:
        raise SupabaseConnectionError(
            "Could not reach the Supabase REST API with the configured project key."
        ) from error
