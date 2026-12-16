"""Mint a Google access token through an IGV OAuth client, the way IGV Desktop does. See tests/README.md.

Usage: uv run python tests/manual/mint_token.py <oauth-credentials.json>

The file is the one IGV downloads from the OAuth provisioning URL: a Desktop app client's JSON with
an `installed` object. The token is issued to that client and carries only `openid email`, as IGV's
does, so the proxy accepts it. The token goes to stdout; everything else goes to stderr.
"""

import base64
import hashlib
import json
import secrets
import sys
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx

SCOPE = 'openid email'  # what the provisioning file's `scope` asks IGV for


class _CallbackHandler(BaseHTTPRequestHandler):
    """Catch the single redirect back from Google's consent page."""

    params: dict[str, str] = {}  # noqa: RUF012  # one request per run, read back by main()

    def do_GET(self) -> None:  # the name BaseHTTPRequestHandler dispatches to
        """Record the redirect's query parameters and tell the user they can close the tab."""
        query = urllib.parse.urlparse(self.path).query
        _CallbackHandler.params = {key: values[0] for key, values in urllib.parse.parse_qs(query).items()}
        self.send_response(HTTPStatus.OK)
        self.send_header('Content-Type', 'text/plain')
        self.end_headers()
        self.wfile.write(b'Signed in. You can close this tab.')

    def log_message(self, *_args: object) -> None:
        """Keep the request log off stderr."""


def main(credentials_path: str) -> str:
    """Run the loopback OAuth flow and return the access token."""
    with open(credentials_path, encoding='utf-8') as file:
        client = json.load(file)['installed']

    # Loopback redirect on a free port, as IGV does: Desktop clients accept any localhost port
    server = HTTPServer(('127.0.0.1', 0), _CallbackHandler)
    redirect_uri = f'http://127.0.0.1:{server.server_port}'

    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    state = secrets.token_urlsafe(16)

    auth_url = (
        client['auth_uri']
        + '?'
        + urllib.parse.urlencode(
            {
                'client_id': client['client_id'],
                'redirect_uri': redirect_uri,
                'response_type': 'code',
                'scope': SCOPE,
                'state': state,
                'code_challenge': challenge,
                'code_challenge_method': 'S256',
            },
        )
    )
    sys.stderr.write(f'Opening the Google sign-in page. If it does not open, visit:\n{auth_url}\n')
    webbrowser.open(auth_url)

    server.handle_request()
    server.server_close()
    params = _CallbackHandler.params

    if params.get('state') != state:
        raise SystemExit('Sign-in redirect did not match this request (state mismatch).')
    if 'code' not in params:
        raise SystemExit(f'Sign-in failed: {params.get("error", "no authorisation code returned")}')

    response = httpx.post(
        client['token_uri'],
        data={
            'code': params['code'],
            'client_id': client['client_id'],
            'client_secret': client['client_secret'],
            'redirect_uri': redirect_uri,
            'grant_type': 'authorization_code',
            'code_verifier': verifier,
        },
    )
    if response.status_code != HTTPStatus.OK:
        raise SystemExit(f'Token exchange failed ({response.status_code}): {response.text}')
    return response.json()['access_token']


if __name__ == '__main__':
    if len(sys.argv) != 2:  # noqa: PLR2004
        raise SystemExit(__doc__)
    sys.stdout.write(main(sys.argv[1]) + '\n')
