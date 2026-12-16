# IGV Desktop Proxy

A lightweight FastAPI-based reverse proxy designed to facilitate [IGV (Integrative Genomics Viewer)](https://igv.org/) Desktop's access to files stored in Google Cloud Storage (GCS).

## Local Development

This project uses [`uv`](https://docs.astral.sh/uv/) for fast Python dependency management.

### Prerequisites

- [uv](https://docs.astral.sh/uv/) installed on your system.
- Python 3.11+.

### Setup

1. **Clone the repository**:

    ```bash
    git clone git@github.com:populationgenomics/igv-desktop-proxy.git
    cd igv-desktop-proxy
    ```

2. **Install dependencies**:

    ```bash
    uv sync
    ```

3. **Configure redis instance locally**:

    ```bash
    docker pull redis:7.2
    docker run --name igv-dsk-proxy-test -d -p 6379:6379 redis:7.2
    ```

    To visualize redis data - checkout [Redis insights](https://redis.io/docs/latest/operate/redisinsight/install/install-on-docker/)

4. **Configure the proxy**:

    ```bash
    export IGV_PROXY_CONFIG_PROJECT="<gcp-project-holding-the-igv-proxy-config-secret>"
    export IGV_PROXY_ALLOWED_CLIENT_IDS="<cpg-igv-oauth-client-id>[,<another-client-id>]"
    ```

    Both are required; the server refuses to start without them.

    `IGV_PROXY_CONFIG_PROJECT` is the project holding the `igv-proxy-config` secret, which maps
    each permitted user to the buckets they may read. It is explicit rather than inferred from your
    credentials, which would silently point at your own gcloud project.

    `IGV_PROXY_ALLOWED_CLIENT_IDS` lists the OAuth client IDs whose access tokens the proxy accepts:
    CPG's IGV clients, as served by the OAuth provisioning URL. See [How access is granted](#how-access-is-granted).

    You also need application default credentials with read access to that secret and to the
    buckets you want to serve: `gcloud auth application-default login`.

5. **Run the local server**:

    ```bash
    uv run uvicorn --port 8080 --host localhost server.main:app
    ```

    The server will start at `http://localhost:8080`.

### Pulumi Setup

The pulumi scripts related to the GCP infrastructure is the `infrastructure` directory.
For the `dev` and `prod` environments. Set the following env variables to work.

```bash
export PULUMI_CONFIG_APP_DOMAIN="<app-domain-here>"
export PULUMI_CONFIG_ALLOWED_CLIENT_IDS="<comma-separated-cpg-igv-oauth-client-ids>"
export PULUMI_CONFIG_GCP_PROJECT="<gcp-project-here>"
export PULUMI_CONFIG_GCP_REGION="australia-southeast1"
```

## How access is granted

The proxy reads GCS with its own service account rather than forwarding the caller's token, so it
decides for itself who may read what. It resolves the caller's identity from their access token,
then checks that (email, bucket) pair against the `igv-proxy-config` secret.

That secret is built by cpg-infrastructure from the `igv-desktop-access` key in a dataset's
`members.yaml`. To grant someone access, add their email to that list — the proxy picks the change
up within `ACCESS_LIST_TTL_SECS` (5 minutes).

The proxy resolves identity with Google's `tokeninfo` endpoint and accepts a token only if both
its authorised party (`azp`) and audience (`aud`) are in `IGV_PROXY_ALLOWED_CLIENT_IDS`: CPG's own
IGV OAuth clients, served to IGV by the OAuth provisioning URL. A token any other application
obtained for a listed user, including one from IGV's built-in default client, gets a 401. Without
this, any app a listed user signs in to with Google could replay their token to read their data.
A cached identity never outlives the token it came from.

Residual risks:

- IGV Desktop is a public OAuth client: its client ID and secret ship in the provisioning
  config, so any program the user runs and consents to can mint tokens that pass. Pinning the
  client keeps out other applications' tokens; it does not prove the caller is the IGV binary.
- Identity is still bound to the `email` claim. The token's stable subject ID (`sub`) is logged
  alongside the email at each validation, so an address re-registered to a different Google
  account can be traced, but it is not yet enforced.

A user who holds personal IAM on a bucket does not need the proxy at all: IGV Desktop has native
Google/GCS support. The proxy exists for people who deliberately have no personal IAM, so that
"IGV viewing access" can be a narrower grant than "bucket read access".

## Testing the IGV Desktop Python Proxy Locally

Follow the steps below to test the IGV desktop Python proxy locally.

### 1. Install IGV Desktop

[Install the IGV desktop application](https://igv.org/doc/desktop/):
Launch IGV once the installation is complete.

### 2. Configure Google Login in IGV

- Open **IGV Desktop**
- Go to:
  - View → Preferences → General
  - Enable Google access
- Click **Save changes**

After saving, a new **Google** tab will appear.

- Navigate to:
  - Google → Login
- Follow the Google authentication prompts to complete login.


### 3. Configure OAuth Provisioning URL

To enable request proxying:

- Go to:
  - View → Preferences → Advanced
- Set the **Oauth provisioning URL**.
  - Ensure `localhost` is included in the **hosts** list.
- Save changes.

### 4. Start the Local Proxy Server

Start the local IGV proxy server.

Refer to the [**Local Development**](#local-development) section for instructions on running the proxy.


### 5. Load Data in IGV

Once the proxy server is running, data can be loaded through the proxy.

- In IGV, go to:
  - File → Load from URL
  - Enter the file URL in the format
    - `http://localhost:8080/{gcs-bucket-name}/{cram-file-name}.cram`
  - Submit the request.

IGV will first load the CRAM index file. After it is loaded, navigate to a genomic region and zoom in to load the sequencing data.



## License

MIT (See [LICENSE](LICENSE) for details)
