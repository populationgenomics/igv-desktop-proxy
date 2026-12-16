from http import HTTPStatus
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import tenacity
from fastapi import HTTPException

from server.services.user_identity import UserIdentityResolver, verify_token_info
from tests.helpers import ALLOWED_CLIENT_ID, OTHER_CLIENT_ID, tokeninfo_response

ALLOWED = frozenset({ALLOWED_CLIENT_ID})


def verify(payload: dict) -> str:
    """Return the email verify_token_info yields against the allowed client."""
    email, _ = verify_token_info(payload, ALLOWED)
    return email


class TestUserIdentityResolver:
    """Tests for UserIdentityResolver."""

    @pytest.fixture(autouse=True)
    def set_up(self, mock_redis_client: MagicMock, mock_httpx_client: httpx.AsyncClient):
        """Set up the user identity resolver."""
        self.resolver = UserIdentityResolver(
            redis_client=mock_redis_client,
            http_client=mock_httpx_client,
            user_token='fake_token',  # noqa: S106
            allowed_client_ids=ALLOWED,
        )
        self.redis_client = mock_redis_client

    @pytest.mark.asyncio
    async def test_resolve_returns_email(self):
        """Test resolve returns the verified email the request flow keys on."""
        with patch.object(self.resolver, 'get_authenticated_email', return_value='alice@example.com'):
            assert await self.resolver.resolve() == 'alice@example.com'

    @pytest.mark.asyncio
    async def test_resolve_raises_401_on_failed_identification(self):
        """Test resolve raises 401 when no identity could be established."""
        with (
            patch.object(self.resolver, 'get_authenticated_email', return_value=None),
            pytest.raises(HTTPException) as exc,
        ):
            await self.resolver.resolve()
        assert exc.value.status_code == HTTPStatus.UNAUTHORIZED

    @pytest.mark.asyncio
    async def test_resolve_raises_401_on_retry_failure(self):
        """Test resolve raises 401 when get_authenticated_email exhausts its retries."""
        with (
            patch.object(
                self.resolver,
                'get_authenticated_email',
                side_effect=tenacity.RetryError(MagicMock()),
            ),
            pytest.raises(HTTPException) as exc,
        ):
            await self.resolver.resolve()
        assert exc.value.status_code == HTTPStatus.UNAUTHORIZED

    @pytest.mark.asyncio
    async def test_get_authenticated_email_cached(self):
        """Test a cached email is returned without calling tokeninfo."""
        self.redis_client.get.return_value = 'alice@example.com'

        with patch.object(self.resolver, 'fetch_token_info') as mock_fetch:
            assert await self.resolver.get_authenticated_email('hash123') == 'alice@example.com'
        mock_fetch.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_authenticated_email_refetches_an_empty_cache_value(self):
        """Test an empty cached value is refetched rather than trusted."""
        self.redis_client.get.return_value = ''

        with patch.object(self.resolver, 'fetch_token_info', return_value=tokeninfo_response()):
            email = await self.resolver.get_authenticated_email('hash_empty')

        assert email == 'alice@example.com'

    @pytest.mark.asyncio
    async def test_get_authenticated_email_caches_the_email(self):
        """Test the email is cached for the token's remaining lifetime, never past it."""
        self.redis_client.get.return_value = None

        with patch.object(self.resolver, 'fetch_token_info', return_value=tokeninfo_response(expires_in='1200')):
            await self.resolver.get_authenticated_email('hash_fresh')

        cache_write = next(
            call for call in self.redis_client.set.call_args_list if call.args[0].startswith('token_hash_v3:')
        )
        assert cache_write.args[1] == 'alice@example.com'
        assert cache_write.kwargs['ex'] == 1200  # noqa: PLR2004

    @pytest.mark.asyncio
    async def test_get_authenticated_email_caps_the_cache_at_an_hour(self):
        """Test a token claiming a longer life is still cached for at most an hour."""
        self.redis_client.get.return_value = None

        with patch.object(self.resolver, 'fetch_token_info', return_value=tokeninfo_response(expires_in='86400')):
            await self.resolver.get_authenticated_email('hash_long')

        cache_write = next(
            call for call in self.redis_client.set.call_args_list if call.args[0].startswith('token_hash_v3:')
        )
        assert cache_write.kwargs['ex'] == 3600  # noqa: PLR2004

    @pytest.mark.asyncio
    async def test_get_authenticated_email_retry_logic(self) -> None:
        """Test get_authenticated_email retries to acquire the lock before invoking tokeninfo."""
        with (
            patch('asyncio.sleep', new_callable=AsyncMock),
            patch.object(self.resolver, 'fetch_token_info', return_value=tokeninfo_response()),
        ):
            self.redis_client.get.return_value = None

            # 1st attempt: lock fails
            # 2nd attempt: lock fails
            # 3rd attempt: lock succeeds, then it caches the result (called again for caching)
            self.redis_client.set.side_effect = [False, False, True, True]
            email = await self.resolver.get_authenticated_email('hash_retry')
            assert email == 'alice@example.com'
            assert self.redis_client.set.call_count == 4  # noqa: PLR2004

    @pytest.mark.asyncio
    async def test_get_authenticated_email_retry_gets_cached_value(self):
        """Test get_authenticated_email gets the value another request cached, on retry."""
        self.redis_client.get.side_effect = [None, 'bob@example.com']
        self.redis_client.set.return_value = False

        with patch('asyncio.sleep', new_callable=AsyncMock), patch.object(self.resolver, 'fetch_token_info'):
            email = await self.resolver.get_authenticated_email('hash_concurrent')

            assert email == 'bob@example.com'
            assert self.redis_client.get.call_count == 2  # noqa: PLR2004
            # called 1 time (on the first attempt to acquire lock, second returns early from cache)
            assert self.redis_client.set.call_count == 1

    @pytest.mark.asyncio
    async def test_get_authenticated_email_raises_retry_error_on_exhaustion(self):
        """Test get_authenticated_email raises RetryError after all retry attempts return None."""
        self.redis_client.get.return_value = None  # no cache hit on any attempt
        self.redis_client.set.return_value = False  # lock never acquired -> always returns None

        with patch('asyncio.sleep', new_callable=AsyncMock), pytest.raises(tenacity.RetryError):
            await self.resolver.get_authenticated_email('hash_exhausted')

    @pytest.mark.asyncio
    async def test_invalid_token_raises_401_without_caching_none(self):
        """Test a rejected token 401s immediately and never writes None into the identity cache."""
        self.redis_client.get.return_value = None

        with (
            patch.object(self.resolver, 'fetch_token_info', return_value={'error': 'invalid_request'}),
            pytest.raises(HTTPException) as exc,
        ):
            await self.resolver.get_authenticated_email('hash_invalid')

        assert exc.value.status_code == HTTPStatus.UNAUTHORIZED
        assert not [call for call in self.redis_client.set.call_args_list if call.args[0].startswith('token_hash')]
        self.redis_client.release_lock.assert_called_once()

    @pytest.mark.asyncio
    async def test_token_from_another_client_raises_401_without_caching(self):
        """Test a token issued to an unrelated OAuth client 401s and never enters the identity cache."""
        self.redis_client.get.return_value = None
        payload = tokeninfo_response(azp=OTHER_CLIENT_ID, aud=OTHER_CLIENT_ID)

        with (
            patch.object(self.resolver, 'fetch_token_info', return_value=payload),
            pytest.raises(HTTPException) as exc,
        ):
            await self.resolver.get_authenticated_email('hash_other_client')

        assert exc.value.status_code == HTTPStatus.UNAUTHORIZED
        assert not [call for call in self.redis_client.set.call_args_list if call.args[0].startswith('token_hash')]
        self.redis_client.release_lock.assert_called_once()

    @pytest.mark.asyncio
    async def test_fetch_token_info_calls_the_tokeninfo_endpoint(self):
        """Test the proxy asks Google's tokeninfo endpoint, which reports the issuing client."""
        mock_response = httpx.Response(HTTPStatus.OK, json=tokeninfo_response())

        with patch.object(self.resolver.http_client, 'post', return_value=mock_response) as mock_get:
            token_info = await self.resolver.fetch_token_info()

        assert token_info == tokeninfo_response()
        assert mock_get.call_args.args[0] == 'https://oauth2.googleapis.com/tokeninfo'
        assert mock_get.call_args.kwargs['data'] == {'access_token': 'fake_token'}
        assert 'params' not in mock_get.call_args.kwargs  # a token in the URL would be logged

    @pytest.mark.asyncio
    @pytest.mark.parametrize('status', [HTTPStatus.TOO_MANY_REQUESTS, HTTPStatus.SERVICE_UNAVAILABLE])
    async def test_fetch_token_info_retries_when_throttled_or_down(self, status: HTTPStatus):
        """Test a throttled or failing tokeninfo is retried, not taken as a verdict on the token."""
        mock_response = httpx.Response(status, json={'error': 'rate_limit_exceeded'})

        with patch.object(self.resolver.http_client, 'post', return_value=mock_response):
            assert await self.resolver.fetch_token_info() is None

    @pytest.mark.asyncio
    async def test_fetch_token_info_failure(self):
        """Test fetch_token_info returns None on a transport failure, so the call is retried."""
        with patch.object(self.resolver.http_client, 'post', side_effect=httpx.HTTPError('Error Requesting')):
            assert await self.resolver.fetch_token_info() is None

    def test_verify_accepts_a_well_formed_token(self):
        """Test a token from the allowed client with a verified email yields it and its lifetime."""
        assert verify_token_info(tokeninfo_response(), ALLOWED) == ('alice@example.com', 3568)

    def test_verify_accepts_any_listed_client(self):
        """Test every client in the allow-list is accepted, not only the first."""
        payload = tokeninfo_response(azp=OTHER_CLIENT_ID, aud=OTHER_CLIENT_ID)
        email, _ = verify_token_info(payload, frozenset({ALLOWED_CLIENT_ID, OTHER_CLIENT_ID}))
        assert email == 'alice@example.com'

    @pytest.mark.parametrize(
        'overrides',
        [
            {'azp': OTHER_CLIENT_ID, 'aud': OTHER_CLIENT_ID},
            {'azp': OTHER_CLIENT_ID},  # requested by another client in the project, for ours
            {'aud': OTHER_CLIENT_ID},
            {'azp': None, 'aud': None},
        ],
    )
    def test_verify_rejects_a_token_from_another_client(self, overrides: dict):
        """Test a token is refused unless both its authorised party and audience are allowed."""
        payload = tokeninfo_response(**overrides)
        for claim, value in overrides.items():
            if value is None:
                del payload[claim]
        with pytest.raises(HTTPException) as exc:
            verify(payload)
        assert exc.value.status_code == HTTPStatus.UNAUTHORIZED

    @pytest.mark.parametrize('expires_in', ['0', '-5', 'soon', None])
    def test_verify_rejects_a_token_with_no_lifetime_left(self, expires_in: str | None):
        """Test an expired token, or one whose lifetime can't be read, is refused."""
        payload = tokeninfo_response(expires_in=expires_in)
        if expires_in is None:
            del payload['expires_in']
        with pytest.raises(HTTPException) as exc:
            verify(payload)
        assert exc.value.status_code == HTTPStatus.UNAUTHORIZED

    def test_verify_rejects_a_token_tokeninfo_rejected(self):
        """Test a tokeninfo error payload is refused."""
        with pytest.raises(HTTPException) as exc:
            verify({'error': 'invalid_token', 'error_description': 'Invalid Value'})
        assert exc.value.status_code == HTTPStatus.UNAUTHORIZED

    def test_verify_logs_the_subject_alongside_the_email(self, caplog: pytest.LogCaptureFixture):
        """Test sub is logged, so an email re-registered to another account can be traced."""
        with caplog.at_level('INFO'):
            verify(tokeninfo_response())
        assert 'email=alice@example.com sub=110000000000000000001' in caplog.text

    def test_verify_rejects_a_token_with_no_email(self):
        """Test a token granted without the email scope is refused, not silently unauthorized."""
        payload = tokeninfo_response()
        del payload['email']
        with pytest.raises(HTTPException) as exc:
            verify(payload)
        assert exc.value.status_code == HTTPStatus.UNAUTHORIZED

    @pytest.mark.parametrize('verified', [True, 'true'])
    def test_verify_accepts_a_verified_email(self, verified: object):
        """Test both the boolean and string form of a verified email are trusted."""
        assert verify(tokeninfo_response(email_verified=verified)) == 'alice@example.com'

    @pytest.mark.parametrize('verified', [False, 'false', 'True', 1, '', None])
    def test_verify_rejects_an_unverified_email(self, verified: object):
        """Test only an affirmatively verified email is trusted against an email-keyed access map."""
        with pytest.raises(HTTPException) as exc:
            verify(tokeninfo_response(email_verified=verified))
        assert exc.value.status_code == HTTPStatus.UNAUTHORIZED

    def test_verify_rejects_an_absent_email_verified(self):
        """Test an absent email_verified claim refuses, exactly as an explicit false does."""
        payload = tokeninfo_response()
        del payload['email_verified']
        with pytest.raises(HTTPException) as exc:
            verify(payload)
        assert exc.value.status_code == HTTPStatus.UNAUTHORIZED
