# IGV desktop Proxy Testing

This directory contains the test suite for the IGV desktop proxy server.

## Execution

Run the tests using the `uv` environment:

```bash
uv run pytest tests/
```

## Manual end-to-end test

The unit tests mock Google. This checks the real wiring: tokeninfo, the `igv-proxy-config` secret,
the proxy service account's bucket IAM and GCS itself. It runs the proxy locally as the dev proxy
service account, so you need `gcloud`, `docker` and `jq`, and permission to grant IAM on that
service account and the buckets under test.

### 1. Set up (once)

```bash
export DEV_PROJECT=<dev proxy project>          # the PULUMI_CONFIG_GCP_PROJECT secret
export BUCKETS="cpg-fewgenomes-test app-test-data-bucket"   # optional; this is the default
export BUCKET=cpg-fewgenomes-test               # the one of BUCKETS that smoke.sh checks
export CRAM=cram/<sample>.cram                   # path inside BUCKET, no bucket prefix; .crai beside it
export UNREADABLE_BUCKET=<bucket you can read but the proxy SA cannot>   # optional

bash tests/manual/setup.sh
```

This lets you impersonate the dev proxy service account, grants it read on each of `BUCKETS`, adds
you to the dev access map for them, and points your application default credentials at the service
account. It prints a command to restore the access map afterwards. Keep it.

### 2. Start the proxy

```bash
docker run --name igv-dsk-proxy-test -d -p 6379:6379 redis:7.2
export IGV_PROXY_ALLOWED_CLIENT_IDS=<dev IGV OAuth client ID>   # the dev PULUMI_CONFIG_ALLOWED_CLIENT_IDS secret
IGV_PROXY_CONFIG_PROJECT=$DEV_PROJECT uv run uvicorn --port 8080 --host localhost server.main:app
```

### 3. Get a token from the dev IGV OAuth client

Open a second terminal with the same variables exported; the rest runs there, as the first is
running the proxy.

The proxy refuses tokens from any OAuth client but the ones in `IGV_PROXY_ALLOWED_CLIENT_IDS`,
so `gcloud auth print-access-token` won't do: `smoke.sh` uses that one to check it gets a 401.
Mint one through the dev IGV client instead, with the same credentials file IGV downloads from
the OAuth provisioning URL (the dev file is on the *IGV Desktop OAuth credentials file*
Confluence page):

```bash
export TOKEN=$(uv run python tests/manual/mint_token.py <dev-igv-oauth-credentials.json>)
```

It opens Google's sign-in page and asks only for `openid email`, as IGV does. Sign in as the
account `setup.sh` added to the access map. The token lasts an hour.

### 4. Run the checks

```bash
bash tests/manual/smoke.sh
```

Every line should read `PASS`. To check another bucket, rerun with `BUCKET` and `CRAM` pointing
at it, e.g. `BUCKET=app-test-data-bucket CRAM=<path> bash tests/manual/smoke.sh`. Then load the
CRAM through IGV Desktop (see the main [README](../README.md#testing-the-igv-desktop-python-proxy-locally)) and check reads appear.

### 5. Clean up

```bash
<restore command printed by setup.sh>
for bucket in ${BUCKETS:-cpg-fewgenomes-test app-test-data-bucket}; do
    gcloud storage buckets remove-iam-policy-binding gs://$bucket \
        --member=serviceAccount:igv-desktop-proxy-dev@$DEV_PROJECT.iam.gserviceaccount.com --role=roles/storage.objectViewer
done
gcloud auth application-default login           # back to your own credentials
docker rm -f igv-dsk-proxy-test
```

### Troubleshooting

| Symptom | Cause |
|---|---|
| `gcloud` hangs | DNS. `dig +short oauth2.googleapis.com` should answer instantly. |
| `iam.serviceAccounts.getAccessToken denied` | You lack Token Creator on the service account. Ask a dev project admin. |
| `401` on every check | `TOKEN` is not from a client in `IGV_PROXY_ALLOWED_CLIENT_IDS`, or has expired. The proxy logs `Refusing a token issued to a client that is not allowed`. |
| `403` | You or the bucket are not in the access map the proxy loaded. The proxy logs `Refused <masked email, e.g. a***@example.com> access to <bucket>`. It reloads the map every 5 minutes; restart it to reload now. |
| `502` | The proxy service account cannot read the bucket, or `CRAM` includes the bucket name. |
