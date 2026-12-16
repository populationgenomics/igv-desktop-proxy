import hashlib
import logging
import uuid
from collections.abc import Collection
from http import HTTPStatus

import httpx
import tenacity
from fastapi import HTTPException
from tenacity import retry, retry_if_result, stop_after_attempt, wait_exponential_jitter

from server.services.rate_limit_store import RateLimitRedisClient
from server.utils.constants import (
    LOCK_PREFIX,
    TOKEN_CACHE_TTL_SECS,
    TOKEN_HASH_PREFIX,
    TOKENINFO_URL,
)
from server.utils.helpers import is_none, mask_email


def verify_token_info(token_info: dict, allowed_client_ids: Collection[str]) -> tuple[str, int]:
    """Return the verified email this token proves and how long it stays valid, or raise 401.

    Refuses a token issued to any OAuth client but the allowed ones: otherwise any app a listed user
    signs in to could replay that user's token here.
    """
    if 'error' in token_info:
        logging.warning(f'tokeninfo rejected the access token: {token_info.get("error")}')
        raise HTTPException(HTTPStatus.UNAUTHORIZED)

    # azp is the client that requested the token; aud can differ for clients in the same project
    azp = token_info.get('azp')
    aud = token_info.get('aud')
    if azp not in allowed_client_ids or aud not in allowed_client_ids:
        logging.warning(f'Refusing a token issued to a client that is not allowed. azp={azp!r} aud={aud!r}')
        raise HTTPException(HTTPStatus.UNAUTHORIZED)

    try:
        expires_in = int(token_info.get('expires_in', ''))
    except ValueError:
        expires_in = 0
    if expires_in <= 0:
        logging.warning(f'Refusing a token with no remaining lifetime. expires_in={token_info.get("expires_in")!r}')
        raise HTTPException(HTTPStatus.UNAUTHORIZED)

    email = token_info.get('email')
    if not email:
        logging.error(
            'tokeninfo returned no email claim. The user consented without the email scope, or — if this '
            'is happening for every request — IGV is not being provisioned with the email scope at all.',
        )
        raise HTTPException(HTTPStatus.UNAUTHORIZED)

    email_verified = token_info.get('email_verified')
    if email_verified is not True and email_verified != 'true':
        logging.error(f'Refusing an unverified email address. email_verified={email_verified!r}')
        raise HTTPException(HTTPStatus.UNAUTHORIZED)

    # sub is stable where the email is not: logged so a re-registered address can be traced
    logging.info(f'Verified access token. email={mask_email(email)} sub={token_info.get("sub")} azp={azp}')
    return email, expires_in


class UserIdentityResolver:
    """Resolves the caller's identity from their Google access token."""

    def __init__(
        self,
        redis_client: RateLimitRedisClient,
        http_client: httpx.AsyncClient,
        user_token: str,
        allowed_client_ids: Collection[str],
    ) -> None:
        """Initialize identity cache and tokeninfo clients."""
        self.redis_client = redis_client
        self.http_client = http_client
        self.user_token = user_token
        self.allowed_client_ids = allowed_client_ids

    async def resolve(self) -> str:
        """Return the caller's verified email from their access token, or raise 401."""
        token_hash = hashlib.sha256(self.user_token.encode('utf-8')).hexdigest()

        try:
            email = await self.get_authenticated_email(token_hash)
        except tenacity.RetryError as err:
            logging.error(f'Failed to get token info after retrying. {err}')
            email = None

        if email is None:
            raise HTTPException(HTTPStatus.UNAUTHORIZED)

        return email

    @retry(retry=retry_if_result(is_none), wait=wait_exponential_jitter(initial=1, max=16), stop=stop_after_attempt(5))
    async def get_authenticated_email(self, token_hash: str) -> str | None:
        """Check cache or Google's tokeninfo endpoint to resolve the user's access token."""
        # Already cached.
        token_key = f'{TOKEN_HASH_PREFIX}:{token_hash}'
        email = await self.redis_client.get(token_key)
        if email:
            return email

        lock_key = f'{LOCK_PREFIX}:{token_hash}'

        # Try to acquire the lock
        # Only one request is allowed to invoke tokeninfo endpoint if there are concurrent requests with the same token
        request_uuid = uuid.uuid4()
        acquired = await self.redis_client.set(lock_key, request_uuid.bytes, nx=True, ex=10)

        if acquired:
            # recheck after lock acquisition
            email = await self.redis_client.get(token_key)
            if email:
                return email
            try:
                token_info = await self.fetch_token_info()
                if token_info is None:
                    # A transport failure, not a verdict on the token. Worth another attempt.
                    return None

                # Raises 401 before caching, so only a verified email is ever cached
                email, expires_in = verify_token_info(token_info, self.allowed_client_ids)
                await self.redis_client.set(
                    token_key,
                    email,
                    # never outlive the token itself
                    ex=min(expires_in, TOKEN_CACHE_TTL_SECS),
                    nx=True,
                )
                return email
            finally:
                await self.redis_client.release_lock(lock_key, request_uuid)

        return None

    # tokeninfo, not userinfo: userinfo accepts any Google token carrying the user's email,
    # so another app the user signed in to could replay its token here. tokeninfo returns
    # azp/aud, letting us accept only tokens issued to the allow-listed IGV OAuth clients.
    async def fetch_token_info(self) -> dict | None:
        """Fetch token info from Google's tokeninfo endpoint, or None on a failure worth retrying."""
        try:
            # In the body, not the query string: httpx logs request URLs, and a URL would put the token in the logs
            response = await self.http_client.post(TOKENINFO_URL, data={'access_token': self.user_token})
            status = response.status_code
            if status == HTTPStatus.TOO_MANY_REQUESTS or status >= HTTPStatus.INTERNAL_SERVER_ERROR:
                # Throttled or down, not a verdict on the token. Worth another attempt.
                logging.error(f'tokeninfo returned {status}.')
                return None
            return response.json()
        except (httpx.HTTPError, ValueError) as err:
            logging.error(f'Failed to fetch token info. {err}')
            return None
