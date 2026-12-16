import os

import pulumi
import pulumi_docker as docker
import pulumi_gcp as gcp
from pulumi import ResourceOptions, get_stack
from pulumi_docker import BuilderVersion
from stats_exporter_cloud_function import create_download_stats_exporter_resources

stack = get_stack()

_gcp_region = os.environ['PULUMI_CONFIG_GCP_REGION']
_gcp_project = os.environ['PULUMI_CONFIG_GCP_PROJECT']
_app_domain = os.environ['PULUMI_CONFIG_APP_DOMAIN']
_private_config_stack = os.environ['PULUMI_CONFIG_PRIVATE_CONFIG_STACK']
_allowed_client_ids = os.environ['PULUMI_CONFIG_ALLOWED_CLIENT_IDS']
_deployer_service_account_name = os.environ['DEPLOY_SERVICE_ACCOUNT_NAME']

gcp_provider = gcp.Provider('gcp', project=_gcp_project, region=_gcp_region)
gcp_opts = ResourceOptions(provider=gcp_provider)

# set up artifact registry
gcp.artifactregistry.Repository(
    'igv-desktop-proxy-repository',
    location=_gcp_region,
    repository_id=f'igv-desktop-proxy-repository-{stack}',
    format='DOCKER',
    description='igv-desktop-proxy docker repository',
    # Remove any versions that are older than 30 days and are untagged
    # this means that the latest version will always be kept but older
    # versions that are already deployed will not.
    cleanup_policies=[
        {
            'id': 'delete-untagged',
            'action': 'DELETE',
            'condition': {'tag_state': 'UNTAGGED', 'older_than': '30d'},
        },
    ],
    opts=gcp_opts,
)


image = docker.Image(
    'igv-desktop-proxy-image',
    image_name=f'{_gcp_region}-docker.pkg.dev/{_gcp_project}/igv-desktop-proxy-repository-{stack}/igv-desktop-proxy-image:latest',
    build=docker.DockerBuildArgs(
        context='../',
        dockerfile='Dockerfile',
        args={
            'BUILDKIT_INLINE_CACHE': '1',
        },
        builder_version=BuilderVersion.BUILDER_BUILD_KIT,
        platform='linux/amd64',
    ),
)


service_account = gcp.serviceaccount.Account(
    'igv-desktop-proxy-service-account',
    account_id=f'igv-desktop-proxy-{stack}',
    display_name=f'IGV Desktop Proxy ({stack})',
    opts=gcp_opts,
)

# Allow the deployer service account to actAs the Cloud Run service account
deploy_sa_act_as_cloud_run_sa = gcp.serviceaccount.IAMMember(
    'deploy-sa-act-as-cloud-run-sa',
    service_account_id=service_account.name,
    role='roles/iam.serviceAccountUser',
    member=f'serviceAccount:{_deployer_service_account_name}',
    opts=gcp_opts,
)

# creating vpc for redis connection
network = gcp.compute.Network(
    'igv-desktop-proxy-network',
    name=f'igv-proxy-network-{stack}',
    auto_create_subnetworks=False,
    opts=gcp_opts,
)

subnetwork = gcp.compute.Subnetwork(
    'igv-desktop-proxy-subnetwork',
    name=f'igv-proxy-subnetwork-{stack}',
    ip_cidr_range='10.0.0.0/24',
    region=_gcp_region,
    network=network.id,
    opts=gcp_opts,
)

redis_instance = gcp.redis.Instance(
    'igv-desktop-proxy-redis',
    name=f'igv-proxy-redis-{stack}',
    memory_size_gb=1,
    tier='BASIC',
    redis_version='REDIS_7_2',
    region=_gcp_region,
    authorized_network=network.id,
    auth_enabled=True,
    transit_encryption_mode='SERVER_AUTHENTICATION',
    opts=gcp_opts,
)

# Store Redis password in Secret Manager
redis_password_secret = gcp.secretmanager.Secret(
    'redis-password',
    secret_id='redis-password',  # noqa:S106
    replication=gcp.secretmanager.SecretReplicationArgs(
        auto=gcp.secretmanager.SecretReplicationAutoArgs(),
    ),
    opts=gcp_opts,
)

redis_password_version = gcp.secretmanager.SecretVersion(
    'redis-password-version',
    secret=redis_password_secret.id,
    secret_data=redis_instance.auth_string,
    opts=gcp_opts,
)

# provide secret manager access to cloud run service account
redis_iam = gcp.secretmanager.SecretIamMember(
    'igv-desktop-proxy-redis-secret-accessor',
    project=_gcp_project,
    secret_id=redis_password_secret.secret_id,
    role='roles/secretmanager.secretAccessor',
    member=service_account.email.apply(lambda e: f'serviceAccount:{e}'),
    opts=gcp_opts,
)

# Store Redis CA Certificate in Secret Manager
redis_ca_cert_secret = gcp.secretmanager.Secret(
    'redis-ca-cert',
    secret_id=f'redis-ca-cert-{stack}',
    replication=gcp.secretmanager.SecretReplicationArgs(
        auto=gcp.secretmanager.SecretReplicationAutoArgs(),
    ),
    opts=gcp_opts,
)

redis_ca_cert_version = gcp.secretmanager.SecretVersion(
    'redis-ca-cert-version',
    secret=redis_ca_cert_secret.id,
    secret_data=redis_instance.server_ca_certs.apply(
        lambda certs: certs[0]['cert'] if certs else '',
    ),
    opts=gcp_opts,
)

# provide secret manager access to cloud run service account
gcp.secretmanager.SecretIamMember(
    'igv-desktop-proxy-redis-cert-accessor',
    project=_gcp_project,
    secret_id=redis_ca_cert_secret.secret_id,
    role='roles/secretmanager.secretAccessor',
    member=service_account.email.apply(lambda e: f'serviceAccount:{e}'),
    opts=gcp_opts,
)

cloud_run = gcp.cloudrunv2.Service(
    'igv-desktop-proxy',
    name=f'igv-desktop-proxy-{stack}',
    ingress='INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER',  # accepts traffic only from the ALB
    location=_gcp_region,
    default_uri_disabled=True,
    template=gcp.cloudrunv2.ServiceTemplateArgs(
        service_account=service_account.email,
        timeout='3600s',  # Max cloudrun timeout is 1 hour
        scaling=gcp.cloudrunv2.ServiceTemplateScalingArgs(
            min_instance_count=0,
            max_instance_count=10,
        ),
        vpc_access=gcp.cloudrunv2.ServiceTemplateVpcAccessArgs(  # configure connection to the redis instance
            network_interfaces=[
                gcp.cloudrunv2.ServiceTemplateVpcAccessNetworkInterfaceArgs(
                    network=network.id,
                    subnetwork=subnetwork.id,
                ),
            ],
            egress='PRIVATE_RANGES_ONLY',
        ),
        volumes=[
            gcp.cloudrunv2.ServiceTemplateVolumeArgs(
                name='redis-ca-cert-volume',
                secret=gcp.cloudrunv2.ServiceTemplateVolumeSecretArgs(
                    secret=redis_ca_cert_secret.secret_id,
                    items=[
                        gcp.cloudrunv2.ServiceTemplateVolumeSecretItemArgs(
                            version='latest',
                            path='redis_ca.crt',
                        ),
                    ],
                ),
            ),
        ],
        containers=[
            gcp.cloudrunv2.ServiceTemplateContainerArgs(
                image=image.repo_digest,
                resources=gcp.cloudrunv2.ServiceTemplateContainerResourcesArgs(
                    limits={
                        'memory': '2Gi' if stack == 'dev' else '4Gi',
                        'cpu': '1' if stack == 'dev' else '2',
                    },
                    startup_cpu_boost=True,  # Allocate extra CPU during startup to improve cold start times
                ),
                volume_mounts=[
                    gcp.cloudrunv2.ServiceTemplateContainerVolumeMountArgs(
                        name='redis-ca-cert-volume',
                        mount_path='/etc/secrets/redis',
                    ),
                ],
                envs=[
                    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(
                        name='REDIS_HOST',
                        value=redis_instance.host,
                    ),
                    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(
                        name='REDIS_PORT',
                        value=redis_instance.port.apply(lambda p: str(p)),
                    ),
                    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(
                        name='REDIS_PASSWORD',
                        value_source=gcp.cloudrunv2.ServiceTemplateContainerEnvValueSourceArgs(
                            secret_key_ref=gcp.cloudrunv2.ServiceTemplateContainerEnvValueSourceSecretKeyRefArgs(
                                secret=redis_password_secret.secret_id,
                                version='latest',
                            ),
                        ),
                    ),
                    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(
                        name='REDIS_CERT_PATH',
                        value='/etc/secrets/redis/redis_ca.crt',
                    ),
                    # Project holding igv-proxy-config (SET-1249). Explicit, not inferred:
                    # on a laptop, ADC resolves to the developer's own project.
                    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(
                        name='IGV_PROXY_CONFIG_PROJECT',
                        value=_gcp_project,
                    ),
                    # OAuth client IDs whose access tokens the proxy accepts: CPG's IGV clients only
                    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(
                        name='IGV_PROXY_ALLOWED_CLIENT_IDS',
                        value=_allowed_client_ids,
                    ),
                ],
                ports=gcp.cloudrunv2.ServiceTemplateContainerPortsArgs(
                    name='http1',
                    container_port=8080,
                ),
            ),
        ],
    ),
    opts=ResourceOptions(
        provider=gcp_provider,
        depends_on=[redis_iam, redis_password_version, deploy_sa_act_as_cloud_run_sa],
    ),
)

# Allow all users access to cloud run service
gcp.cloudrunv2.ServiceIamMember(
    'igv-desktop-proxy-public-access-binding',
    project=cloud_run.project,
    location=cloud_run.location,
    name=cloud_run.name,
    role='roles/run.invoker',
    member='allUsers',
    opts=gcp_opts,
)


neg = gcp.compute.RegionNetworkEndpointGroup(
    'igv-desktop-proxy-neg',
    network_endpoint_type='SERVERLESS',
    region=_gcp_region,
    cloud_run=gcp.compute.RegionNetworkEndpointGroupCloudRunArgs(
        service=cloud_run.name,
    ),
    opts=gcp_opts,
)

# integrate with cloud armor
private_stack = pulumi.StackReference(_private_config_stack)
security_policy_id = private_stack.get_output('security_policy_id')

backend_service = gcp.compute.BackendService(
    'igv-desktop-proxy-backend-service',
    enable_cdn=False,
    log_config=gcp.compute.BackendServiceLogConfigArgs(enable=True),
    protocol='HTTPS',
    security_policy=security_policy_id,
    backends=[gcp.compute.BackendServiceBackendArgs(group=neg.id)],
    opts=gcp_opts,
)


ip_address = gcp.compute.GlobalAddress(
    'igv-desktop-proxy-ip-address',
    name=f'igv-desktop-proxy-ip-address-{stack}',
    opts=gcp_opts,
)

ssl_cert = gcp.compute.ManagedSslCertificate(
    'igv-desktop-proxy-ssl-cert',
    name=f'igv-desktop-proxy-ssl-cert-{stack}',
    managed={
        'domains': [_app_domain],
    },
    opts=gcp_opts,
)

url_map = gcp.compute.URLMap(
    'igv-desktop-proxy-url-map',
    name=f'igv-desktop-proxy-url-map-{stack}',
    default_service=backend_service.id,
    opts=gcp_opts,
)

https_proxy = gcp.compute.TargetHttpsProxy(
    'igv-desktop-proxy-https-proxy',
    name=f'igv-desktop-proxy-https-proxy-{stack}',
    url_map=url_map.id,
    ssl_certificates=[ssl_cert.id],
    opts=gcp_opts,
)

# Setup Global forwarding rule
gcp.compute.GlobalForwardingRule(
    'igv-desktop-proxy-forwarding-rule',
    name=f'igv-desktop-proxy-forwarding-rule-{stack}',
    target=https_proxy.id,
    port_range='443',
    ip_address=ip_address.address,
    opts=gcp_opts,
)

# create cloud run function to export download stats
create_download_stats_exporter_resources(
    stack=stack,
    redis_instance=redis_instance,
    redis_password_secret=redis_password_secret,
    redis_password_version=redis_password_version,
    redis_ca_cert_secret=redis_ca_cert_secret,
    redis_ca_cert_version=redis_ca_cert_version,
    network=network,
    subnetwork=subnetwork,
    gcp_provider=gcp_provider,
)
