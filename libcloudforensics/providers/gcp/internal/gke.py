# -*- coding: utf-8 -*-
# Copyright 2020 Google Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Google Kubernetes Engine functionalities."""
from typing import Any, Dict, Optional, TYPE_CHECKING

from google.auth.exceptions import DefaultCredentialsError
from google.auth.exceptions import RefreshError
from google.auth.transport import requests as google_auth_requests
from googleapiclient.errors import HttpError
import urllib3

from kubernetes import client
from kubernetes.config import kube_config

from libcloudforensics import errors
from libcloudforensics import logging_utils
from libcloudforensics.providers.gcp.internal import common
from libcloudforensics.providers.kubernetes import base
from libcloudforensics.providers.kubernetes import cluster

if TYPE_CHECKING:
  import googleapiclient

logging_utils.SetUpLogger(__name__)
logger = logging_utils.GetLogger(__name__)

CLOUD_PLATFORM_SCOPES = ['https://www.googleapis.com/auth/cloud-platform']
# (connect, read) timeout in seconds for the initial auth check on private IP
# endpoints so unreachable RFC 1918 control planes fail fast outside the VPC.
PRIVATE_ENDPOINT_AUTH_TIMEOUT = (10, 30)


def _GetNestedValue(
    data: Dict[str, Any], *keys: str, default: Any = None) -> Any:
  """Gets a nested value from a dictionary using a sequence of keys.

  Args:
    data (Dict[str, Any]): Source dictionary (e.g. GKE cluster resource data).
    *keys (str): The key path to the nested value.
    default (Any): Optional. Value returned if any key along the path is
        missing or None. Defaults to None.

  Returns:
    Any: The value at the end of the key path, or `default` if absent or None.

  Raises:
    KeyError: If an intermediate object along the key path is neither a dict
        nor None.
  """
  current: Any = data
  for key in keys:
    if current is None:
      return default
    if not isinstance(current, dict):
      raise KeyError('Nested object was not a dict.')
    if key not in current:
      return default
    current = current[key]
  return default if current is None else current


def IsAutopilotEnabled(cluster_data: Dict[str, Any]) -> bool:
  """Returns whether GKE Autopilot is enabled on the cluster.

  Args:
    cluster_data (Dict[str, Any]): GKE cluster resource dictionary (from
        `GkeCluster.GetOperation()` or Cloud Asset Inventory (CAI)
        `container.googleapis.com/Cluster` `resource.data`).

  Returns:
    bool: True if Autopilot is enabled, False otherwise.
  """
  return bool(_GetNestedValue(cluster_data, 'autopilot', 'enabled',
                              default=False))


def IsWorkloadIdentityEnabled(cluster_data: Dict[str, Any]) -> bool:
  """Returns whether GKE Workload Identity is enforced across all nodes.

  Returns True for Autopilot clusters (which enforce `GKE_METADATA` and omit
  `nodeConfig`). For Standard clusters, checks that every pool in `nodePools`
  sets `config.workloadMetadataConfig.mode == 'GKE_METADATA'` so partially
  migrated clusters (where `workloadIdentityConfig.workloadPool` is set or only
  the first pool is migrated) return False. Falls back to the deprecated
  top-level `nodeConfig` field only when `nodePools` is absent or empty.

  Args:
    cluster_data (Dict[str, Any]): GKE cluster resource dictionary.

  Returns:
    bool: True if `GKE_METADATA` is enabled across all node pools (or on
        Autopilot), False otherwise.
  """
  if IsAutopilotEnabled(cluster_data):
    return True
  node_pools = cluster_data.get('nodePools')
  if isinstance(node_pools, list) and node_pools:
    return all(
        isinstance(pool, dict)
        and _GetNestedValue(
            pool, 'config', 'workloadMetadataConfig', 'mode')
        == 'GKE_METADATA'
        for pool in node_pools)
  return bool(
      _GetNestedValue(
          cluster_data, 'nodeConfig', 'workloadMetadataConfig', 'mode')
      == 'GKE_METADATA')


def IsLegacyEndpointsDisabled(cluster_data: Dict[str, Any]) -> bool:
  """Returns whether legacy metadata endpoints are disabled across all nodes.

  Returns True for Autopilot clusters (which disable legacy endpoints and omit
  `nodeConfig`). For Standard clusters, checks that every pool in `nodePools`
  sets `config.metadata['disable-legacy-endpoints'] == 'true'`. Falls back to
  the deprecated top-level `nodeConfig` field only when `nodePools` is absent
  or empty.

  Args:
    cluster_data (Dict[str, Any]): GKE cluster resource dictionary.

  Returns:
    bool: True if legacy endpoints are disabled across all node pools (or on
        Autopilot), False otherwise.
  """
  if IsAutopilotEnabled(cluster_data):
    return True
  node_pools = cluster_data.get('nodePools')
  if isinstance(node_pools, list) and node_pools:
    return all(
        isinstance(pool, dict)
        and _GetNestedValue(
            pool, 'config', 'metadata', 'disable-legacy-endpoints') == 'true'
        for pool in node_pools)
  return bool(
      _GetNestedValue(
          cluster_data, 'nodeConfig', 'metadata',
          'disable-legacy-endpoints') == 'true')


def IsNetworkPolicyEnabled(cluster_data: Dict[str, Any]) -> bool:
  """Returns whether network policy enforcement is enabled on the cluster.

  Checks both legacy `networkPolicy.enabled` and GKE Dataplane V2
  (`networkConfig.datapathProvider == 'ADVANCED_DATAPATH'`).

  Args:
    cluster_data (Dict[str, Any]): GKE cluster resource dictionary.

  Returns:
    bool: True if network policies or Dataplane V2 are enabled, False
        otherwise.
  """
  if _GetNestedValue(cluster_data, 'networkPolicy', 'enabled', default=False):
    return True
  return bool(
      _GetNestedValue(cluster_data, 'networkConfig', 'datapathProvider')
      == 'ADVANCED_DATAPATH')


def IsPrivateEndpointEnabled(cluster_data: Dict[str, Any]) -> bool:
  """Returns whether the cluster uses a private-only IP control plane endpoint.

  Args:
    cluster_data (Dict[str, Any]): GKE cluster resource dictionary.

  Returns:
    bool: True if the control plane IP endpoint is private-only, False
        otherwise.
  """
  if _GetNestedValue(
      cluster_data, 'privateClusterConfig', 'enablePrivateEndpoint',
      default=False):
    return True
  return (
      _GetNestedValue(
          cluster_data, 'controlPlaneEndpointsConfig', 'ipEndpointsConfig',
          'enabled') is True
      and _GetNestedValue(
          cluster_data, 'controlPlaneEndpointsConfig', 'ipEndpointsConfig',
          'enablePublicEndpoint') is False)


def IsPrivateNodesEnabled(cluster_data: Dict[str, Any]) -> bool:
  """Returns whether private worker nodes are enabled across all node pools.

  Uses `privateClusterConfig.enablePrivateNodes` or
  `networkConfig.defaultEnablePrivateNodes` as the cluster default. When
  `nodePools` is present and non-empty, each pool's
  `networkConfig.enablePrivateNodes` overrides the cluster default so clusters
  with any public node pool return False.

  Args:
    cluster_data (Dict[str, Any]): GKE cluster resource dictionary.

  Returns:
    bool: True if private nodes are enabled for all node pools (or by cluster
        default when `nodePools` is absent/empty), False otherwise.
  """
  cluster_default = bool(
      _GetNestedValue(
          cluster_data, 'privateClusterConfig', 'enablePrivateNodes',
          default=False)
      or _GetNestedValue(
          cluster_data, 'networkConfig', 'defaultEnablePrivateNodes',
          default=False))
  node_pools = cluster_data.get('nodePools')
  if isinstance(node_pools, list) and node_pools:
    return all(
        isinstance(pool, dict)
        and bool(
            _GetNestedValue(
                pool, 'networkConfig', 'enablePrivateNodes',
                default=cluster_default))
        for pool in node_pools)
  return cluster_default


def IsDnsExternalTrafficAllowed(cluster_data: Dict[str, Any]) -> bool:
  """Returns whether external traffic is allowed to the cluster DNS endpoint.

  Args:
    cluster_data (Dict[str, Any]): GKE cluster resource dictionary.

  Returns:
    bool: True if a DNS endpoint is configured and allows external traffic,
        False otherwise.
  """
  return bool(
      _GetNestedValue(
          cluster_data, 'controlPlaneEndpointsConfig', 'dnsEndpointConfig',
          'endpoint')
      and _GetNestedValue(
          cluster_data, 'controlPlaneEndpointsConfig', 'dnsEndpointConfig',
          'allowExternalTraffic', default=False))


def IsMasterAuthorizedNetworksEnabled(cluster_data: Dict[str, Any]) -> bool:
  """Returns whether Master Authorized Networks are enabled on the cluster.

  Args:
    cluster_data (Dict[str, Any]): GKE cluster resource dictionary.

  Returns:
    bool: True if Master Authorized Networks are enabled, False otherwise.
  """
  if _GetNestedValue(
      cluster_data, 'masterAuthorizedNetworksConfig', 'enabled', default=False):
    return True
  return bool(
      _GetNestedValue(
          cluster_data, 'controlPlaneEndpointsConfig', 'ipEndpointsConfig',
          'authorizedNetworksConfig', 'enabled', default=False))


class GoogleKubernetesEngine:
  """Base class for calling GKE APIs."""

  GKE_API_VERSION = 'v1'

  def GkeApi(self) -> 'googleapiclient.discovery.Resource':
    """Gets a Google Container service object.

    https://container.googleapis.com/$discovery/rest?version=v1

    Returns:
      googleapiclient.discovery.Resource: A Google Container service object.
    """
    return common.CreateService('container', self.GKE_API_VERSION)


class GkeCluster(cluster.K8sCluster, GoogleKubernetesEngine):
  """Class to call GKE and Kubernetes APIs on a GKE resource.

  https://cloud.google.com/kubernetes-engine/docs/reference/rest
  https://kubernetes.io/docs/reference/

  Attributes:
    project_id (str): The GCP project name.
    location (str): The GCP region/zone for this cluster.
    cluster_id (str): The name of the GKE cluster.
  """

  def __init__(
      self,
      project_id: str,
      location: str,
      cluster_id: str,
      use_dns_endpoint: Optional[bool] = None) -> None:
    """Creates a GKE cluster resource.

    Args:
      project_id (str): The GCP project name.
      location (str): The GCP zone or region for this cluster.
      cluster_id (str): The name of the GKE cluster.
      use_dns_endpoint (bool): Optional. If True, force connecting via the
          cluster's GKE DNS endpoint. If False, force connecting via the IP
          endpoint. If None (default), automatically prefer the DNS endpoint
          when `allowExternalTraffic` is enabled.

    Raises:
      OperationFailedError: If connecting to a private-endpoint-only cluster
          fails due to a network/timeout error.
    """
    self.project_id = project_id
    self.location = location
    self.cluster_id = cluster_id
    self._is_private_ip_connection = False
    api_client = self._GetK8sApiClient(use_dns_endpoint=use_dns_endpoint)
    try:
      if self._is_private_ip_connection:
        cluster.K8sCluster.__init__(
            self,
            api_client,
            auth_check_timeout=PRIVATE_ENDPOINT_AUTH_TIMEOUT)
      else:
        cluster.K8sCluster.__init__(self, api_client)
    except (urllib3.exceptions.TimeoutError,
            urllib3.exceptions.MaxRetryError,
            urllib3.exceptions.ProtocolError,
            OSError) as exception:
      if self._is_private_ip_connection:
        raise errors.OperationFailedError(
            'Unable to reach private GKE control-plane endpoint for {0:s}: '
            '{1!s}. Ensure you have VPC connectivity to the cluster, or use '
            'Cloud Asset Inventory for read-only enumeration.'.format(
                self.name, exception),
            __name__) from exception
      raise

  @property
  def name(self) -> str:
    """Name of the GKE cluster resource, for use in API calls.

    Returns:
      str: Full name of the cluster resource.
    """
    return 'projects/{0:s}/locations/{1:s}/clusters/{2:s}'.format(
        self.project_id,
        self.location,
        self.cluster_id,
    )

  def _BuildDnsApiClient(self, dns_endpoint: str) -> client.ApiClient:
    """Builds a Kubernetes API client targeting a GKE DNS endpoint.

    Uses Google public PKI (standard TLS verification, without overriding
    `ssl_ca_cert` with `clusterCaCertificate`) and OAuth2 Bearer tokens
    obtained via `common.default`.

    Args:
      dns_endpoint (str): The GKE DNS control plane hostname
          (e.g. `gke-xxx.us-central1.gke.goog`).

    Returns:
      client.ApiClient: An authenticated Kubernetes API client.

    Raises:
      CredentialsConfigurationError: If OAuth2 credentials cannot be obtained
          or refreshed.
    """
    try:
      creds, _ = common.default(  # type: ignore [no-untyped-call]
          scopes=CLOUD_PLATFORM_SCOPES)
    except (DefaultCredentialsError, RefreshError) as exception:
      raise errors.CredentialsConfigurationError(
          'Could not obtain OAuth2 token for GKE DNS endpoint {0:s}: '
          '{1!s}'.format(dns_endpoint, exception),
          __name__) from exception

    def _RefreshToken(config: client.Configuration) -> None:
      """Refreshes the OAuth2 bearer token when expired or absent.

      Args:
        config (client.Configuration): Kubernetes client configuration.

      Raises:
        CredentialsConfigurationError: If refreshing the OAuth2 token fails.
      """
      if not creds.valid or not creds.token:
        try:
          creds.refresh(  # type: ignore [no-untyped-call]
              google_auth_requests.Request())
        except RefreshError as exception:
          raise errors.CredentialsConfigurationError(
              'Could not refresh OAuth2 token for GKE DNS endpoint {0:s}: '
              '{1!s}'.format(dns_endpoint, exception),
              __name__) from exception
      config.api_key['authorization'] = creds.token
      config.api_key['BearerToken'] = creds.token

    configuration = client.Configuration()
    configuration.host = 'https://{0:s}'.format(dns_endpoint)
    configuration.verify_ssl = True
    # Populate both 'authorization' (kubernetes <36) and 'BearerToken'
    # (kubernetes >=36) so bearer auth works across client major versions.
    configuration.api_key = {}
    configuration.api_key_prefix = {
        'authorization': 'Bearer',
        'BearerToken': 'Bearer',
    }
    _RefreshToken(configuration)
    configuration.refresh_api_key_hook = _RefreshToken
    return client.ApiClient(configuration)

  def _GetK8sApiClient(
      self, use_dns_endpoint: Optional[bool] = None) -> client.ApiClient:
    """Builds an authenticated Kubernetes API client.

    Prefers the GKE DNS endpoint when `use_dns_endpoint` is True or when
    `use_dns_endpoint` is None and `dnsEndpointConfig.allowExternalTraffic`
    is enabled. Otherwise falls back to building a kubeconfig targeting the
    cluster IP `endpoint` with `masterAuth.clusterCaCertificate`.

    Args:
      use_dns_endpoint (bool): Optional. Override for DNS endpoint selection.

    Returns:
      client.ApiClient: An authenticated Kubernetes API client.

    Raises:
      ResourceNotFoundError: If `use_dns_endpoint` is True but the cluster
          has no `dnsEndpointConfig.endpoint`, or if IP fallback is attempted
          on a DNS-only cluster (`ipEndpointsConfig.enabled` is False).
    """
    # Retrieve cluster information via GKE API
    get_op = self.GetOperation()
    dns_endpoint = _GetNestedValue(
        get_op, 'controlPlaneEndpointsConfig', 'dnsEndpointConfig', 'endpoint')
    allow_external = bool(
        _GetNestedValue(
            get_op, 'controlPlaneEndpointsConfig', 'dnsEndpointConfig',
            'allowExternalTraffic', default=False))

    if use_dns_endpoint is True:
      if not dns_endpoint:
        raise errors.ResourceNotFoundError(
            'Cluster {0:s} does not have a DNS endpoint configured.'.format(
                self.name),
            __name__)
      if not allow_external:
        logger.warning(
            'Cluster %s has dnsEndpointConfig.allowExternalTraffic disabled; '
            'user traffic to DNS endpoint %s is rejected unless '
            'allowExternalTraffic is enabled (or the caller has authorized '
            'access). For read-only enumeration, use Cloud Asset Inventory.',
            self.name, dns_endpoint)
      self._is_private_ip_connection = False
      return self._BuildDnsApiClient(dns_endpoint)

    if use_dns_endpoint is None and dns_endpoint and allow_external:
      self._is_private_ip_connection = False
      return self._BuildDnsApiClient(dns_endpoint)

    ip_enabled = _GetNestedValue(
        get_op, 'controlPlaneEndpointsConfig', 'ipEndpointsConfig', 'enabled')
    ip_endpoints_disabled = (
        ip_enabled is False
        or (bool(dns_endpoint) and get_op.get('endpoint') == dns_endpoint))
    if ip_endpoints_disabled:
      if not dns_endpoint:
        raise errors.ResourceNotFoundError(
            'Cluster {0:s} has IP endpoints disabled and no DNS endpoint '
            'configured.'.format(self.name),
            __name__)
      if use_dns_endpoint is False and allow_external:
        raise errors.ResourceNotFoundError(
            'Cluster {0:s} has IP endpoints disabled (DNS-only control '
            'plane). Remove use_dns_endpoint=False (or pass '
            'use_dns_endpoint=True) to connect via the DNS endpoint, or use '
            'Cloud Asset Inventory for read-only enumeration.'.format(
                self.name),
            __name__)
      raise errors.ResourceNotFoundError(
          'Cluster {0:s} has IP endpoints disabled (DNS-only control plane) '
          'and dnsEndpointConfig.allowExternalTraffic is disabled. Enable '
          'allowExternalTraffic (or pass use_dns_endpoint=True if you have '
          'authorized access to the DNS endpoint), or use Cloud Asset '
          'Inventory for read-only enumeration.'.format(self.name),
          __name__)

    if IsPrivateEndpointEnabled(get_op):
      self._is_private_ip_connection = True
      if dns_endpoint and allow_external:
        logger.warning(
            'Cluster %s uses a private control-plane IP endpoint, and '
            'use_dns_endpoint=False bypassed its external DNS endpoint. '
            'Direct IP access requires VPC connectivity; remove '
            'use_dns_endpoint=False to connect via DNS, or use Cloud Asset '
            'Inventory for read-only enumeration.',
            self.name)
      else:
        logger.warning(
            'Cluster %s uses a private control-plane endpoint without external '
            'DNS traffic enabled. Direct Kubernetes API access requires VPC '
            'connectivity; for read-only enumeration without VPC access, use '
            'Cloud Asset Inventory.',
            self.name)
    else:
      self._is_private_ip_connection = False

    # Extract fields for kubeconfig
    ca_data = get_op['masterAuth']['clusterCaCertificate']
    # Context string is built the same way that gcloud does
    # in get-credentials
    context = '_'.join([
        'gke',
        self.project_id,
        self.location,
        self.name,
    ])
    # Build kubeconfig dict and load
    kubeconfig = client.Configuration()
    loader = kube_config.KubeConfigLoader({
        'apiVersion': self.GKE_API_VERSION,
        'current-context': context,
        'clusters': [{
            'name': context,
            'cluster': {
                'certificate-authority-data': ca_data,
                'server': 'https://{0:s}'.format(get_op['endpoint']),
            }
        }],
        'contexts': [{
            'name': context, 'context': {
                'cluster': context, 'user': context
            }
        }],
        'users': [{
            'name': context, 'user': {
                'auth-provider': {
                    'name': 'gcp'
                }
            }
        }]
    })
    loader.load_and_set(kubeconfig)
    if self._is_private_ip_connection:
      # Disable TCP connect retries so blackholed RFC 1918 control planes fail
      # after one connect timeout instead of 4x, while keeping default total
      # retries for non-connect failures. Note: kubernetes's generated API does
      # not expose per-request retries, so this applies client-wide for the
      # lifetime of the GkeCluster instance (including subsequent calls).
      kubeconfig.retries = urllib3.Retry(total=3, connect=0)
    return client.ApiClient(kubeconfig)

  def GetOperation(self) -> Dict[str, Any]:
    """Get GKE API operation object for the GKE resource.

    Returns:
      Dict[str, Any]: GKE API response to 'get' operation for this cluster.

    Raises:
      ResourceNotFoundError: If the cluster is not found or an API error
          occurs.
    """
    clusters = self.GkeApi().projects().locations().clusters()  # pylint: disable=no-member
    request = clusters.get(name=self.name)
    try:
      response = request.execute()  # type: Dict[str, Any]
    except HttpError as exception:
      if exception.resp.status == 404:
        raise errors.ResourceNotFoundError(
          '{0:s} not found: {1!s}'.format(self.name, exception),
          __name__) from exception
      raise errors.ResourceNotFoundError(
        'Unknown error occured when getting cluster {0:s}: {1!s}'.format(
            self.name, exception),
        __name__) from exception
    return response

  def _MakeQuery(self, query_type: str) -> str:
    """Creates a query string filtering for this cluster and the given type.

    Args:
      query_type (str): The query type string (the value for the resource.type
          key).

    Returns:
      str: The query string filtering for this cluster and the given type.
    """
    return (
        'resource.type="{query_type:s}"\n'
        'resource.labels.project_id="{project_id:s}"\n'
        'resource.labels.cluster_name="{cluster_id:s}"\n'
        'resource.labels.location="{location:s}"\n'.format(
            query_type=query_type,
            project_id=self.project_id,
            cluster_id=self.cluster_id,
            location=self.location))

  def ClusterLogsQuery(
      self, workload: Optional[base.K8sWorkload] = None) -> str:
    """Creates the GCP k8s_cluster logs query string for this cluster.

    A workload may optionally be specified, in which case the returned query
    string will be more specific to only cover that workload.

    Args:
      workload (base.K8sWorkload): Optional. A workload to specify in the query
          string.

    Returns:
      str: The k8s_cluster logs query string.
    """
    query = self._MakeQuery('k8s_cluster')
    if workload:
      query += workload.GcpClusterLogsQuerySupplement()
    return query.strip()

  def ContainerLogsQuery(
      self, workload: Optional[base.K8sWorkload] = None) -> str:
    """Returns the GCP k8s_container logs query string for this cluster.

    A workload may optionally be specified, in which case the returned query
    string will be more specific to only cover that workload.

    Args:
      workload (base.K8sWorkload): Optional. A workload to specify in the query
          string.

    Returns:
      str: The k8s_container logs query string.
    """
    query = self._MakeQuery('k8s_container')
    if workload:
      query += workload.GcpContainerLogsQuerySupplement()
    return query.strip()

  def _GetValue(self, *keys: str, default: Any = None) -> Any:
    """Gets a nested value from this cluster's 'GET' using a list of keys.

    Args:
      *keys (str): The key path to the nested value.
      default (Any): Optional. If a key along the path is missing or None,
          this value will be returned. Defaults to None.

    Returns:
      Any: The value at the end of the key path, or the default value if
          absent or None.

    Raises:
      KeyError: If an intermediate object along the key path is neither a dict
          nor None.
    """
    return _GetNestedValue(self.GetOperation(), *keys, default=default)

  def IsWorkloadIdentityEnabled(self) -> bool:
    """Returns whether workload identity is enabled.

    Returns:
      bool: True if workload identity is enabled, False otherwise.
    """
    return IsWorkloadIdentityEnabled(self.GetOperation())

  def IsLegacyEndpointsDisabled(self) -> bool:
    """Returns whether legacy endpoints are disabled.

    Returns:
      bool: True if legacy endpoints are disabled, False otherwise.
    """
    return IsLegacyEndpointsDisabled(self.GetOperation())

  def IsNetworkPolicyEnabled(self) -> bool:
    """Override of abstract method."""
    return IsNetworkPolicyEnabled(self.GetOperation())

  def IsPrivateEndpointEnabled(self) -> bool:
    """Returns whether the cluster uses a private-only control plane IP.

    Returns:
      bool: True if the control plane IP endpoint is private-only.
    """
    return IsPrivateEndpointEnabled(self.GetOperation())

  def IsPrivateNodesEnabled(self) -> bool:
    """Returns whether private nodes are enabled on this cluster.

    Returns:
      bool: True if private nodes are enabled.
    """
    return IsPrivateNodesEnabled(self.GetOperation())

  def IsDnsExternalTrafficAllowed(self) -> bool:
    """Returns whether external traffic is allowed to the DNS endpoint.

    Returns:
      bool: True if a DNS endpoint is configured with external traffic allowed.
    """
    return IsDnsExternalTrafficAllowed(self.GetOperation())

  def IsAutopilotEnabled(self) -> bool:
    """Returns whether Autopilot is enabled on this cluster.

    Returns:
      bool: True if Autopilot is enabled.
    """
    return IsAutopilotEnabled(self.GetOperation())

  def IsMasterAuthorizedNetworksEnabled(self) -> bool:
    """Returns whether Master Authorized Networks are enabled on this cluster.

    Returns:
      bool: True if Master Authorized Networks are enabled.
    """
    return IsMasterAuthorizedNetworksEnabled(self.GetOperation())
