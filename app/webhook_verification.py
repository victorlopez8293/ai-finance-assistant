"""
Plaid webhook signature verification using JWT-based authentication.

Implements Plaid's official webhook verification process:
https://plaid.com/docs/api/webhooks/webhook-verification/

The verification process:
1. Extract the JWT from the Plaid-Verification header
2. Retrieve Plaid's public verification key as a JWK (cached or fetched)
3. Convert the JWK to a cryptographic key object
4. Validate the JWT signature using the public key
5. Verify the JWT's body hash matches the raw webhook body
6. Confirm the JWT hasn't expired

This module retrieves and caches Plaid verification keys using the
webhook_verification_key/get API endpoint. Keys are returned as JWK
objects and converted to ES256-compatible keys using PyJWT.
"""

import hashlib
import base64
import json
import logging
from typing import Dict, Any, Optional
from datetime import datetime, timedelta, timezone
from threading import RLock

import jwt
from jwt import PyJWK
from jwt.exceptions import InvalidSignatureError, DecodeError, ExpiredSignatureError, InvalidKeyError

logger = logging.getLogger(__name__)


class WebhookVerificationError(Exception):
    """Raised when webhook verification fails."""
    pass


class WebhookSignatureInvalidError(WebhookVerificationError):
    """Raised when the webhook signature is invalid or cannot be verified."""
    pass


class WebhookBodyHashMismatchError(WebhookVerificationError):
    """Raised when the body hash in the JWT doesn't match the actual body."""
    pass


class WebhookExpiredError(WebhookVerificationError):
    """Raised when the webhook JWT has expired."""
    pass


class VerificationKeyCache:
    """
    Thread-safe cache for Plaid webhook verification keys as JWK data.

    Caches JWK dictionaries by environment and key ID with a TTL.
    Entries expire after 24 hours or when a 401 error is received.
    """

    def __init__(self, ttl_hours: int = 24):
        """
        Initialize the cache.

        Args:
            ttl_hours: Time-to-live for cached keys in hours (default: 24)
        """
        self.ttl_hours = ttl_hours
        self._cache: Dict[str, tuple[Dict[str, Any], datetime]] = {}
        self._lock = RLock()

    def get(self, cache_key: str) -> Optional[Dict[str, Any]]:
        """
        Retrieve a cached JWK.

        Args:
            cache_key: Unique key for the cached entry (e.g., "sandbox:kid-123")

        Returns:
            The cached JWK dict if it exists and hasn't expired, None otherwise
        """
        with self._lock:
            if cache_key not in self._cache:
                return None

            jwk_dict, expires_at = self._cache[cache_key]
            if datetime.now(timezone.utc) >= expires_at:
                # Entry expired, remove it
                del self._cache[cache_key]
                return None

            return jwk_dict

    def set(self, cache_key: str, jwk_dict: Dict[str, Any]) -> None:
        """
        Cache a JWK with TTL.

        Args:
            cache_key: Unique key for the cached entry
            jwk_dict: The JWK as a dictionary
        """
        with self._lock:
            expires_at = datetime.now(timezone.utc) + timedelta(hours=self.ttl_hours)
            self._cache[cache_key] = (jwk_dict, expires_at)

    def invalidate(self, cache_key: str) -> None:
        """
        Invalidate a cached key (e.g., after a 401 error).

        Args:
            cache_key: The key to invalidate
        """
        with self._lock:
            self._cache.pop(cache_key, None)

    def clear(self) -> None:
        """Clear all cached keys (useful for testing)."""
        with self._lock:
            self._cache.clear()


# Global cache instance
_verification_key_cache = VerificationKeyCache()


def _compute_body_hash(raw_body: bytes) -> str:
    """
    Compute SHA256 hash of the raw webhook body and encode as base64.

    Args:
        raw_body: Raw bytes of the webhook request body

    Returns:
        Base64-encoded SHA256 hash
    """
    sha256_hash = hashlib.sha256(raw_body).digest()
    return base64.b64encode(sha256_hash).decode("utf-8")


def jwk_dict_to_key(jwk_dict: Dict[str, Any]) -> Any:
    """
    Convert a JWK dictionary from Plaid to a cryptographic key.

    Plaid returns verification keys as JWK (JSON Web Key) objects with:
    - kty: "EC" (Elliptic Curve)
    - crv: "P-256" (curve)
    - alg: "ES256" (algorithm)
    - x, y: base64url-encoded coordinates
    - kid: key ID
    - use: "sig" (signature use)
    - created_at, expired_at: timestamps

    This function:
    1. Validates the JWK has required fields
    2. Validates it's an ES256 EC key
    3. Converts to PyJWT-compatible key object
    4. Rejects unsupported key types

    Args:
        jwk_dict: The JWK as a dictionary (typically from Plaid SDK response)

    Returns:
        A cryptographic key object suitable for jwt.decode()

    Raises:
        ValueError: If JWK is malformed or unsupported
    """
    if not jwk_dict:
        raise ValueError("JWK dictionary is empty")

    # Validate required fields
    required_fields = ["kty", "crv", "alg", "x", "y", "kid"]
    missing = [f for f in required_fields if f not in jwk_dict]
    if missing:
        raise ValueError(f"JWK missing required fields: {missing}")

    # Validate key type and algorithm
    if jwk_dict.get("kty") != "EC":
        raise ValueError(f"Unsupported key type: {jwk_dict.get('kty')}. Only EC keys supported.")

    if jwk_dict.get("crv") != "P-256":
        raise ValueError(f"Unsupported curve: {jwk_dict.get('crv')}. Only P-256 supported.")

    if jwk_dict.get("alg") != "ES256":
        raise ValueError(f"Unsupported algorithm: {jwk_dict.get('alg')}. Only ES256 supported.")

    # Use PyJWT to convert JWK to key
    try:
        pyjwk = PyJWK.from_json(json.dumps(jwk_dict))
        return pyjwk.key
    except InvalidKeyError as e:
        raise ValueError(f"Invalid JWK format: {e}")
    except Exception as e:
        raise ValueError(f"Failed to convert JWK to key: {e}")


def retrieve_verification_key_from_plaid(
    key_id: str,
    environment: str,
) -> Optional[Dict[str, Any]]:
    """
    Retrieve a Plaid webhook verification public key as a JWK.

    This function retrieves keys using Plaid's webhook_verification_key/get API.
    Plaid returns keys as JWK (JSON Web Key) objects.

    In production, this should be called only when:
    1. The key is not in the cache
    2. A cached key verification fails (401)

    Args:
        key_id: The kid (key ID) from the JWT header
        environment: Plaid environment (sandbox, development, production)

    Returns:
        JWK dictionary with key data, or None if retrieval fails

    Note:
        In Phase 2A, this function is designed to be mocked in tests.
        In Phase 2B, this will call the actual Plaid API.
    """
    try:
        from app.plaid_client import get_plaid_client

        client = get_plaid_client(environment)

        # Call Plaid's webhook_verification_key/get endpoint
        response = client.webhook_verification_key_get(
            {"key_id": key_id}
        )

        # Extract the JWK from response
        if hasattr(response, "key") and response.key:
            jwk_obj = response.key

            # Convert Plaid's JWKPublicKey object to dictionary
            if hasattr(jwk_obj, "to_dict"):
                jwk_dict = jwk_obj.to_dict()
            elif isinstance(jwk_obj, dict):
                jwk_dict = jwk_obj
            else:
                logger.error(
                    "Unexpected JWK object type from Plaid",
                    extra={
                        "key_id": key_id,
                        "environment": environment,
                        "type": type(jwk_obj).__name__,
                    }
                )
                return None

            # Validate JWK before caching
            try:
                # This validates the JWK structure and algorithm
                _ = jwk_dict_to_key(jwk_dict)
            except ValueError as e:
                logger.error(
                    f"Invalid JWK from Plaid: {e}",
                    extra={"key_id": key_id, "environment": environment}
                )
                return None

            return jwk_dict

        logger.error(
            "No public key in Plaid response",
            extra={"key_id": key_id, "environment": environment}
        )
        return None

    except Exception as e:
        logger.error(
            "Failed to retrieve webhook verification key from Plaid",
            extra={
                "key_id": key_id,
                "environment": environment,
                "error": str(e),
                "error_type": type(e).__name__,
            }
        )
        return None


def get_cached_or_fetch_verification_key(
    key_id: str,
    environment: str,
) -> Optional[Dict[str, Any]]:
    """
    Get a JWK from cache or fetch from Plaid.

    Args:
        key_id: The kid (key ID) from the JWT header
        environment: Plaid environment (sandbox, development, production)

    Returns:
        JWK dictionary with key data, or None if unavailable

    Strategy:
    1. Check cache first
    2. If not cached, fetch from Plaid
    3. Cache the result if successful
    4. Return None if all attempts fail
    """
    cache_key = f"{environment}:{key_id}"

    # Try cache first
    cached_jwk = _verification_key_cache.get(cache_key)
    if cached_jwk:
        logger.debug(
            "Using cached verification key",
            extra={"key_id": key_id, "environment": environment}
        )
        return cached_jwk

    # Not cached, fetch from Plaid
    logger.debug(
        "Fetching verification key from Plaid",
        extra={"key_id": key_id, "environment": environment}
    )
    jwk_dict = retrieve_verification_key_from_plaid(key_id, environment)

    if jwk_dict:
        # Cache the JWK
        _verification_key_cache.set(cache_key, jwk_dict)
        logger.info(
            "Verification key cached",
            extra={"key_id": key_id, "environment": environment}
        )

    return jwk_dict


def verify_webhook_signature(
    raw_body: bytes,
    verification_header: str,
    verification_keys: Dict[str, Any] = None,
    environment: str = "sandbox",
    auto_fetch_keys: bool = False,
) -> Dict[str, Any]:
    """
    Verify Plaid webhook signature using JWT-based authentication.

    This implements Plaid's official webhook verification:
    1. Extract and validate the JWT signature
    2. Verify the body hash matches the raw webhook body
    3. Confirm the JWT hasn't expired

    Args:
        raw_body: Raw bytes of the webhook request body
        verification_header: Value from Plaid-Verification header (the JWT)
        verification_keys: Dict mapping key IDs to JWK dicts for verification
                          Example: {"key_id": {"kty": "EC", "crv": "P-256", ...}}
                          Can be None or empty if auto_fetch_keys is True
        environment: Plaid environment for key retrieval (sandbox, development, production)
        auto_fetch_keys: If True and a key is not in verification_keys,
                        attempt to fetch it from Plaid. Useful for dynamic key loading.

    Returns:
        Decoded JWT payload (dict) containing webhook_code, webhook_type, etc.

    Raises:
        WebhookSignatureInvalidError: If JWT signature is invalid or key not found
        WebhookBodyHashMismatchError: If body hash doesn't match the raw body
        WebhookExpiredError: If JWT has expired
        WebhookVerificationError: For other verification failures
    """
    if verification_keys is None:
        verification_keys = {}

    if not verification_header:
        raise WebhookSignatureInvalidError("Missing Plaid-Verification header")

    # Compute expected body hash
    expected_body_hash = _compute_body_hash(raw_body)

    # Decode JWT header to get key ID (without validating signature yet)
    try:
        unverified_header = jwt.get_unverified_header(verification_header)
    except DecodeError as e:
        raise WebhookSignatureInvalidError(
            f"Invalid JWT format in Plaid-Verification header: {e}"
        )

    key_id = unverified_header.get("kid")
    if not key_id:
        raise WebhookSignatureInvalidError(
            "Missing 'kid' (key ID) in JWT header"
        )

    # Validate JWT algorithm (must be ES256)
    jwt_algorithm = unverified_header.get("alg")
    if jwt_algorithm != "ES256":
        raise WebhookSignatureInvalidError(
            f"Unsupported JWT algorithm: {jwt_algorithm}. Only ES256 supported."
        )

    # Get the JWK for this key
    jwk_dict = None
    if key_id in verification_keys:
        jwk_dict = verification_keys[key_id]
    elif auto_fetch_keys:
        # Try to fetch the key from Plaid
        logger.info(
            "Key not in cache, fetching from Plaid",
            extra={"key_id": key_id, "environment": environment}
        )
        jwk_dict = get_cached_or_fetch_verification_key(key_id, environment)

    if not jwk_dict:
        if auto_fetch_keys:
            raise WebhookSignatureInvalidError(
                f"Could not retrieve verification key {key_id} from Plaid"
            )
        else:
            raise WebhookSignatureInvalidError(
                f"Unknown key ID in webhook: {key_id}. "
                f"Available keys: {list(verification_keys.keys())}"
            )

    # Convert JWK to cryptographic key
    try:
        public_key = jwk_dict_to_key(jwk_dict)
    except ValueError as e:
        raise WebhookSignatureInvalidError(f"Invalid verification key: {e}")

    # Validate JWT signature using the public key
    try:
        payload = jwt.decode(
            verification_header,
            public_key,
            algorithms=["ES256"],
            options={"verify_signature": True},
        )
    except InvalidSignatureError as e:
        raise WebhookSignatureInvalidError(
            f"Invalid JWT signature: {e}"
        )
    except ExpiredSignatureError as e:
        raise WebhookExpiredError(
            f"Webhook JWT has expired: {e}"
        )
    except DecodeError as e:
        raise WebhookSignatureInvalidError(
            f"Failed to decode JWT payload: {e}"
        )

    # Verify body hash
    payload_body_hash = payload.get("body_hash")
    if not payload_body_hash:
        raise WebhookBodyHashMismatchError(
            "Missing 'body_hash' in JWT payload"
        )

    if payload_body_hash != expected_body_hash:
        raise WebhookBodyHashMismatchError(
            f"Body hash mismatch. Expected: {expected_body_hash}, "
            f"Got: {payload_body_hash}"
        )

    logger.info(
        "Webhook signature verified successfully",
        extra={
            "key_id": key_id,
            "webhook_code": payload.get("webhook_code"),
        }
    )

    return payload
