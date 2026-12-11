# -*- coding: utf-8 -*-
# Copyright 2026 Google Inc.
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
"""Google Cloud Asset Inventory functionality."""

import copy
import re
from typing import (
    TYPE_CHECKING, Any, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple,
    Union
)

from google.auth.credentials import CredentialsWithQuotaProject
from google.auth.exceptions import DefaultCredentialsError
from google.auth.exceptions import RefreshError

from libcloudforensics import errors
from libcloudforensics import logging_utils
from libcloudforensics.providers.gcp.internal import common

if TYPE_CHECKING:
  import googleapiclient

logging_utils.SetUpLogger(__name__)
logger = logging_utils.GetLogger(__name__)

GKE_CORE_ASSET_TYPES: List[str] = [
    'container.googleapis.com/Cluster',
    'container.googleapis.com/NodePool',
    'k8s.io/Node',
    'k8s.io/Pod',
    'k8s.io/Service',
    'networking.k8s.io/Ingress',
    'networking.k8s.io/NetworkPolicy',
]

GKE_WORKLOAD_ASSET_TYPES: List[str] = [
    'apps.k8s.io/Deployment',
    'apps.k8s.io/DaemonSet',
    'apps.k8s.io/StatefulSet',
    'apps.k8s.io/ReplicaSet',
]

GKE_RBAC_ASSET_TYPES: List[str] = [
    'rbac.authorization.k8s.io/ClusterRoleBinding',
    'rbac.authorization.k8s.io/RoleBinding',
    'rbac.authorization.k8s.io/ClusterRole',
    'rbac.authorization.k8s.io/Role',
]

GKE_ALL_ASSET_TYPES: List[str] = (
    GKE_CORE_ASSET_TYPES + GKE_WORKLOAD_ASSET_TYPES + GKE_RBAC_ASSET_TYPES)

_GKE_ASSET_GROUPS: Tuple[str, ...] = (
    'clusters',
    'node_pools',
    'nodes',
    'pods',
    'services',
    'ingresses',
    'network_policies',
    'workloads',
    'rbac',
    'other',
)

_GKE_ASSET_TYPE_TO_GROUP: Dict[str, str] = {
    'container.googleapis.com/Cluster': 'clusters',
    'container.googleapis.com/NodePool': 'node_pools',
    'k8s.io/Node': 'nodes',
    'k8s.io/Pod': 'pods',
    'k8s.io/Service': 'services',
    'networking.k8s.io/Ingress': 'ingresses',
    'networking.k8s.io/NetworkPolicy': 'network_policies',
    'apps.k8s.io/Deployment': 'workloads',
    'apps.k8s.io/DaemonSet': 'workloads',
    'apps.k8s.io/StatefulSet': 'workloads',
    'apps.k8s.io/ReplicaSet': 'workloads',
    'rbac.authorization.k8s.io/ClusterRoleBinding': 'rbac',
    'rbac.authorization.k8s.io/RoleBinding': 'rbac',
    'rbac.authorization.k8s.io/ClusterRole': 'rbac',
    'rbac.authorization.k8s.io/Role': 'rbac',
}

_GKE_ASSET_NAME_RE = re.compile(
    r'^//container\.googleapis\.com/projects/[^/]+/'
    r'(?:locations|zones)/(?P<location>[^/]+)/'
    r'clusters/(?P<cluster>[^/]+)(?:/|$)'
)

PUBLIC_OR_WILDCARD_SUBJECTS = frozenset({
    'system:anonymous',
    'system:unauthenticated',
    'system:authenticated',
    'system:serviceaccounts',
})

# Maps built-in K8s/GKE ClusterRoles to the specific public/wildcard Group
# subjects they are bound to by default, so unexpected anonymous or
# unauthenticated bindings to those roles are still flagged.
DEFAULT_PUBLIC_ROLE_ALLOWLIST: Dict[str, FrozenSet[str]] = {
    'system:public-info-viewer': frozenset({
        'system:authenticated',
        'system:unauthenticated',
    }),
    'system:discovery': frozenset({'system:authenticated'}),
    'system:basic-user': frozenset({'system:authenticated'}),
    'system:service-account-issuer-discovery': frozenset({
        'system:serviceaccounts',
    }),
    'system:cluster-trust-bundle-discovery': frozenset({
        'system:serviceaccounts',
    }),
    'system:oauth-token-deleter': frozenset({'system:authenticated'}),
}

SYSTEM_SERVICE_ACCOUNT_NAMESPACES = frozenset({
    'kube-system',
    'gke-system',
    'gmp-system',
    'gke-gmp-system',
})

PRIVILEGED_RBAC_VERBS = frozenset({
    'escalate',
    'bind',
    'impersonate',
})


def _AsDict(value: Any) -> Dict[str, Any]:
  """Returns `value` if it is a dict, otherwise an empty dict.

  Args:
    value (Any): Candidate dictionary value from a parsed API payload.

  Returns:
    Dict[str, Any]: `value` when it is a dict, or `{}` otherwise.
  """
  return value if isinstance(value, dict) else {}


def _EmptyGkeAssetGroup() -> Dict[str, List[Dict[str, Any]]]:
  """Returns an empty grouped GKE asset dictionary.

  Returns:
    Dict[str, List[Dict[str, Any]]]: Empty lists keyed by GKE asset group.
  """
  return {group: [] for group in _GKE_ASSET_GROUPS}


def ParseGkeClusterFromAssetName(asset_name: str) -> Optional[Tuple[str, str]]:
  """Extracts (location, cluster_name) from a Cloud Asset Inventory (CAI) name.

  Args:
    asset_name (str): Cloud Asset Inventory full resource name, e.g.
        `//container.googleapis.com/projects/p/locations/l/clusters/c/...`.

  Returns:
    Optional[Tuple[str, str]]: Tuple of `(location, cluster_name)` if the
        asset name matches a GKE cluster resource, or None otherwise.
  """
  match = _GKE_ASSET_NAME_RE.match(asset_name)
  if not match:
    return None
  return (match.group('location'), match.group('cluster'))


def GroupGkeAssetsByType(
    assets: Iterable[Dict[str, Any]]
) -> Dict[str, List[Dict[str, Any]]]:
  """Groups CAI GKE assets by logical resource category.

  Args:
    assets (Iterable[Dict[str, Any]]): Cloud Asset Inventory asset dicts.

  Returns:
    Dict[str, List[Dict[str, Any]]]: Dictionary keyed by `clusters`,
        `node_pools`, `nodes`, `pods`, `services`, `ingresses`,
        `network_policies`, `workloads`, `rbac`, and `other`.
  """
  grouped = _EmptyGkeAssetGroup()
  for asset in assets:
    asset_type = asset.get('assetType') or ''
    group = _GKE_ASSET_TYPE_TO_GROUP.get(asset_type, 'other')
    grouped[group].append(asset)
  return grouped


def GroupGkeAssetsByCluster(
    assets: Iterable[Dict[str, Any]]
) -> Dict[Tuple[str, str], Dict[str, List[Dict[str, Any]]]]:
  """Groups CAI GKE assets by (location, cluster_name) and resource category.

  Args:
    assets (Iterable[Dict[str, Any]]): Cloud Asset Inventory asset dicts.

  Returns:
    Dict[Tuple[str, str], Dict[str, List[Dict[str, Any]]]]: Mapping from
        `(location, cluster_name)` to its grouped asset dictionary.
  """
  by_cluster: Dict[Tuple[str, str], Dict[str, List[Dict[str, Any]]]] = {}
  for asset in assets:
    asset_name = asset.get('name') or ''
    parsed = ParseGkeClusterFromAssetName(asset_name)
    if not parsed:
      logger.debug(
          'Skipping asset without GKE cluster path: {0:s}'.format(asset_name))
      continue
    group = _GKE_ASSET_TYPE_TO_GROUP.get(asset.get('assetType') or '', 'other')
    if parsed not in by_cluster:
      by_cluster[parsed] = _EmptyGkeAssetGroup()
    by_cluster[parsed][group].append(asset)
  return by_cluster


def _IsSystemServiceAccountNamespace(namespace: str) -> bool:
  """Returns whether a namespace holds built-in K8s/GKE system service accounts.

  Args:
    namespace (str): Kubernetes namespace name.

  Returns:
    bool: True if the namespace is a built-in K8s/GKE system namespace.
  """
  return (
      namespace in SYSTEM_SERVICE_ACCOUNT_NAMESPACES
      or namespace.startswith('gke-managed-')
  )


def _IsSystemSubject(
    subject_kind: str,
    subject_name: str,
    subject_namespace: str) -> bool:
  """Determines whether an RBAC subject is a built-in K8s/GKE system identity.

  Public/wildcard subjects (such as `system:anonymous`,
  `system:authenticated`, `system:unauthenticated`, and
  `system:serviceaccounts`) and non-system ServiceAccounts (whether bound as
  `kind: ServiceAccount` or as `kind: User` with a `system:serviceaccount:`
  prefix) are intentionally NOT treated as safe system subjects.

  Args:
    subject_kind (str): Kubernetes subject kind (User, Group, ServiceAccount).
    subject_name (str): Subject name.
    subject_namespace (str): Subject namespace (for ServiceAccount subjects).

  Returns:
    bool: True if the subject is a built-in Kubernetes/GKE system identity.
  """
  if subject_kind == 'ServiceAccount':
    return _IsSystemServiceAccountNamespace(subject_namespace)
  if subject_name in PUBLIC_OR_WILDCARD_SUBJECTS:
    return False
  if subject_name.startswith('system:serviceaccount:'):
    parts = subject_name.split(':')
    return (
        subject_kind == 'User'
        and len(parts) == 4
        and bool(parts[3])
        and _IsSystemServiceAccountNamespace(parts[2])
    )
  if subject_name.startswith('system:serviceaccounts:'):
    return False
  return subject_name.startswith('system:')


def _AnalyzeRoleRules(role_data: Optional[Dict[str, Any]]) -> List[str]:
  """Inspects RBAC Role/ClusterRole rules for privilege-escalation risks.

  Args:
    role_data (Dict[str, Any]): Optional. The `resource.data` dict of a
        ClusterRole or Role asset.

  Returns:
    List[str]: List of unique risk descriptions found in the role rules.
  """
  if not isinstance(role_data, dict):
    return []

  reasons: List[str] = []
  seen: Set[str] = set()

  def _AddReason(reason: str) -> None:
    if reason not in seen:
      seen.add(reason)
      reasons.append(reason)

  raw_rules = role_data.get('rules')
  if not isinstance(raw_rules, list):
    return []

  for rule in raw_rules:
    if not isinstance(rule, dict):
      continue
    raw_verbs = rule.get('verbs')
    raw_resources = rule.get('resources')
    verbs = set(raw_verbs) if isinstance(raw_verbs, list) else set()
    resources = set(raw_resources) if isinstance(raw_resources, list) else set()

    if '*' in verbs:
      _AddReason('Role grants wildcard verb (*)')
    if '*' in resources:
      _AddReason('Role grants wildcard resource (*)')
    if 'nodes/proxy' in resources:
      _AddReason('Role grants access to nodes/proxy')
    if 'serviceaccounts/token' in resources and (
        'create' in verbs or '*' in verbs):
      _AddReason('Role grants serviceaccounts/token creation')
    matched_verbs = sorted(verbs & PRIVILEGED_RBAC_VERBS)
    if matched_verbs:
      _AddReason(
          'Role grants privileged verb(s): {0:s}'.format(
              ', '.join(matched_verbs)))
  return reasons


def FindInsecureRbacBindings(
    assets: Union[Iterable[Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]
) -> List[Dict[str, Any]]:
  """Identifies insecure Kubernetes RBAC bindings from CAI assets.

  Role lookups are scoped per GKE cluster (parsed from each asset's `name`) so
  assets from multiple clusters can be analyzed safely without cross-cluster
  role-name collisions.

  Flags:
    1. Public/wildcard subjects (`system:anonymous`,
       `system:unauthenticated`, `system:authenticated`,
       `system:serviceaccounts`) bound to roles outside the default GKE
       discovery/public-info allowlist.
    2. Non-system subjects bound to `cluster-admin` or to a `ClusterRole` /
       `Role` granting `nodes/proxy`, `escalate`, `bind`,
       `impersonate`, `serviceaccounts/token` creation, or wildcard `*`
       verbs/resources.

  Args:
    assets (Union[Iterable[Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]):
        Either an iterable of CAI asset dicts or a grouped dictionary returned
        by `ListGkeClusterAssets`.

  Returns:
    List[Dict[str, Any]]: List of finding dictionaries with keys
        `location`, `cluster`, `binding_kind`, `namespace`, `binding_name`,
        `role_kind`, `role_name`, `subject_kind`, `subject_name`, and
        `reason`.
  """
  if isinstance(assets, dict):
    asset_iter: Iterable[Dict[str, Any]] = assets.get('rbac') or []
  else:
    asset_iter = assets

  cluster_roles: Dict[
      Tuple[Optional[Tuple[str, str]], str], Dict[str, Any]] = {}
  roles: Dict[
      Tuple[Optional[Tuple[str, str]], str, str], Dict[str, Any]] = {}
  bindings: List[Tuple[Optional[Tuple[str, str]], str, Dict[str, Any]]] = []

  for asset in asset_iter:
    if not isinstance(asset, dict):
      continue
    asset_type = asset.get('assetType') or ''
    raw_name = asset.get('name')
    cluster_key = ParseGkeClusterFromAssetName(
        raw_name if isinstance(raw_name, str) else '')
    resource = _AsDict(asset.get('resource'))
    data = _AsDict(resource.get('data'))
    metadata = _AsDict(data.get('metadata'))
    name = metadata.get('name') or ''
    namespace = metadata.get('namespace') or ''

    if asset_type == 'rbac.authorization.k8s.io/ClusterRole' and name:
      cluster_roles[(cluster_key, name)] = data
    elif asset_type == 'rbac.authorization.k8s.io/Role' and name:
      roles[(cluster_key, namespace, name)] = data
    elif asset_type == 'rbac.authorization.k8s.io/ClusterRoleBinding':
      bindings.append((cluster_key, 'ClusterRoleBinding', data))
    elif asset_type == 'rbac.authorization.k8s.io/RoleBinding':
      bindings.append((cluster_key, 'RoleBinding', data))

  findings: List[Dict[str, Any]] = []
  for cluster_key, binding_kind, binding in bindings:
    metadata = _AsDict(binding.get('metadata'))
    binding_name = metadata.get('name') or ''
    binding_namespace = metadata.get('namespace') or ''
    role_ref = _AsDict(binding.get('roleRef'))
    role_kind = role_ref.get('kind') or ''
    role_name = role_ref.get('name') or ''

    role_data: Optional[Dict[str, Any]] = None
    if role_kind == 'ClusterRole':
      role_data = cluster_roles.get((cluster_key, role_name))
    elif role_kind == 'Role':
      role_data = roles.get((cluster_key, binding_namespace, role_name))

    role_reasons: List[str] = []
    if role_kind == 'ClusterRole' and role_name == 'cluster-admin':
      role_reasons.append('Bound to cluster-admin')
    else:
      role_reasons.extend(_AnalyzeRoleRules(role_data))

    allowed_public_subjects: FrozenSet[str] = (
        DEFAULT_PUBLIC_ROLE_ALLOWLIST.get(role_name, frozenset())
        if role_kind == 'ClusterRole' else frozenset()
    )

    raw_subjects = binding.get('subjects')
    subjects = raw_subjects if isinstance(raw_subjects, list) else []
    finding_location, finding_cluster = cluster_key if cluster_key else ('', '')

    for subject in subjects:
      if not isinstance(subject, dict):
        continue
      subject_kind = subject.get('kind') or ''
      subject_name = subject.get('name') or ''
      subject_namespace = subject.get('namespace') or (
          binding_namespace if subject_kind == 'ServiceAccount' else '')

      reasons: List[str] = []
      if subject_name in PUBLIC_OR_WILDCARD_SUBJECTS:
        is_allowlisted_public_pair = (
            subject_kind == 'Group'
            and subject_name in allowed_public_subjects
        )
        if not is_allowlisted_public_pair:
          reasons.append(
              'Public/wildcard subject "{0:s}" bound to {1:s}/{2:s}'.format(
                  subject_name, role_kind, role_name))
          reasons.extend(role_reasons)
        elif role_reasons:
          reasons.extend(role_reasons)
      elif role_reasons and not _IsSystemSubject(
          subject_kind, subject_name, subject_namespace):
        reasons.extend(role_reasons)

      if reasons:
        formatted_subject = (
            '{0:s}/{1:s}'.format(subject_namespace, subject_name)
            if subject_kind == 'ServiceAccount' and subject_namespace
            else subject_name
        )
        findings.append({
            'location': finding_location,
            'cluster': finding_cluster,
            'binding_kind': binding_kind,
            'namespace': binding_namespace,
            'binding_name': binding_name,
            'role_kind': role_kind,
            'role_name': role_name,
            'subject_kind': subject_kind,
            'subject_name': formatted_subject,
            'reason': '; '.join(reasons),
        })

  return findings


def _CloneHttpWithQuotaProject(
    request_http: Any, quota_project_id: str) -> Any:
  """Clones an authorized HTTP transport with an updated quota project.

  `google.auth.credentials.Credentials.apply` writes `x-goog-user-project` from
  `credentials.quota_project_id` when executing requests, overwriting a manual
  `X-Goog-User-Project` header whenever ADC has a default quota project.
  Cloning the transport with `credentials.with_quota_project` applies the
  override cleanly without mutating the shared client or changing the 2-arg
  `common.CreateService` contract.

  Args:
    request_http (Any): The HTTP transport attached to a Google API request.
    quota_project_id (str): Billing/quota project ID to apply.

  Returns:
    Any: A shallow copy of `request_http` with updated credentials, or None if
        the transport's credentials do not support `with_quota_project`.
  """
  creds = getattr(request_http, 'credentials', None)
  if isinstance(creds, CredentialsWithQuotaProject):
    cloned_http = copy.copy(request_http)
    cloned_http.credentials = creds.with_quota_project(  # type: ignore [no-untyped-call]
        quota_project_id)
    return cloned_http
  return None


class GoogleCloudAsset:
  """Class to call Google Cloud Asset Inventory APIs.

  Attributes:
    project_id (str): Google Cloud project ID.
    billing_project (str): Optional. Quota/billing project sent via
        the `X-Goog-User-Project` HTTP header.
  """

  CLOUD_ASSET_API_VERSION = 'v1'
  MAX_PAGE_SIZE = 1000
  MAX_HISTORY_DAYS = 35

  def __init__(
      self,
      project_id: str,
      billing_project: Optional[str] = None) -> None:
    """Initialize the GoogleCloudAsset object.

    Args:
      project_id (str): Google Cloud project ID.
      billing_project (str): Optional. Quota/billing project ID for
          `X-Goog-User-Project` header propagation.
    """
    self.project_id = project_id
    self.billing_project = billing_project

  def CaiApi(self) -> 'googleapiclient.discovery.Resource':
    """Get a Cloud Asset Inventory service object.

    Returns:
      googleapiclient.discovery.Resource: A Cloud Asset API service object.
    """
    return common.CreateService('cloudasset', self.CLOUD_ASSET_API_VERSION)

  def ListAssets(
      self,
      asset_types: Optional[List[str]] = None,
      content_type: str = 'RESOURCE',
      read_time: Optional[str] = None,
      billing_project: Optional[str] = None,
      page_size: int = MAX_PAGE_SIZE) -> List[Dict[str, Any]]:
    """Lists assets in the project via cloudasset.googleapis.com v1 assets.list.

    Args:
      asset_types (List[str]): Optional. List of CAI asset types to
          filter on (e.g. `['k8s.io/Pod']`).
      content_type (str): Optional. Asset content type. Defaults to
          `'RESOURCE'`.
      read_time (str): Optional. RFC3339 timestamp within the last
          `MAX_HISTORY_DAYS` (35) days for point-in-time queries.
      billing_project (str): Optional. Overrides the instance's
          `billing_project` for the `X-Goog-User-Project` request header.
      page_size (int): Optional. Maximum number of assets per page (clamped to
          `[1, MAX_PAGE_SIZE]`).

    Returns:
      List[Dict[str, Any]]: List of Cloud Asset Inventory asset dictionaries.

    Raises:
      CredentialsConfigurationError: If Application Default Credentials fail.
      googleapiclient.errors.HttpError: If the Cloud Asset Inventory API
          returns an HTTP error (e.g. 403 Permission Denied or API disabled).
    """
    effective_billing = billing_project or self.billing_project
    service = self.CaiApi().assets()  # pylint: disable=no-member
    kwargs: Dict[str, Any] = {
        'parent': 'projects/{0:s}'.format(self.project_id),
        'contentType': content_type,
        'pageSize': max(1, min(page_size, self.MAX_PAGE_SIZE)),
    }
    if asset_types:
      kwargs['assetTypes'] = asset_types
    if read_time:
      kwargs['readTime'] = read_time

    assets: List[Dict[str, Any]] = []
    next_token: Optional[str] = None
    quota_http: Any = None
    checked_quota_http = False
    while True:
      if next_token:
        kwargs['pageToken'] = next_token
      request = service.list(**kwargs)
      if effective_billing:
        if not checked_quota_http:
          quota_http = _CloneHttpWithQuotaProject(
              getattr(request, 'http', None), effective_billing)
          checked_quota_http = True
        if quota_http is None:
          request.headers['X-Goog-User-Project'] = effective_billing
      try:
        response = (
            request.execute(http=quota_http)
            if quota_http is not None else request.execute())
      except (RefreshError, DefaultCredentialsError) as exception:
        raise errors.CredentialsConfigurationError(
            ': {0!s}. Something is wrong with your Application Default '
            'Credentials. Try running: $ gcloud auth application-default '
            'login'.format(exception),
            __name__) from exception
      assets.extend(response.get('assets', []))
      next_token = response.get('nextPageToken')
      if not next_token:
        return assets

  def ListGkeClusterAssets(
      self,
      cluster_name: Optional[str] = None,
      location: Optional[str] = None,
      asset_types: Optional[List[str]] = None,
      read_time: Optional[str] = None,
      billing_project: Optional[str] = None,
      include_workloads: bool = True,
      include_rbac: bool = True) -> Dict[str, List[Dict[str, Any]]]:
    """Lists and groups GKE assets in the project via Cloud Asset Inventory.

    Args:
      cluster_name (str): Optional. Filter to a single GKE cluster name.
      location (str): Optional. Filter to a specific GKE region or zone.
      asset_types (List[str]): Optional. Explicit list of CAI asset
          types to request. If omitted, defaults to `GKE_CORE_ASSET_TYPES`
          plus workloads/RBAC according to `include_workloads` and
          `include_rbac`.
      read_time (str): Optional. RFC3339 point-in-time timestamp
          (up to 35 days in the past).
      billing_project (str): Optional. Quota/billing project for
          `X-Goog-User-Project`.
      include_workloads (bool): Optional. Include `GKE_WORKLOAD_ASSET_TYPES`
          when `asset_types` is omitted. Defaults to True.
      include_rbac (bool): Optional. Include `GKE_RBAC_ASSET_TYPES` when
          `asset_types` is omitted. Defaults to True.

    Returns:
      Dict[str, List[Dict[str, Any]]]: Grouped asset dictionary keyed by
          `clusters`, `node_pools`, `nodes`, `pods`, `services`,
          `ingresses`, `network_policies`, `workloads`, `rbac`, and `other`
          (for custom K8s asset types outside the standard groups).
    """
    if asset_types is not None and not asset_types:
      return _EmptyGkeAssetGroup()

    if asset_types is None:
      effective_types = list(GKE_CORE_ASSET_TYPES)
      if include_workloads:
        effective_types.extend(GKE_WORKLOAD_ASSET_TYPES)
      if include_rbac:
        effective_types.extend(GKE_RBAC_ASSET_TYPES)
    else:
      effective_types = list(asset_types)

    assets = self.ListAssets(
        asset_types=effective_types,
        content_type='RESOURCE',
        read_time=read_time,
        billing_project=billing_project,
    )

    if cluster_name or location:
      filtered: List[Dict[str, Any]] = []
      for asset in assets:
        parsed = ParseGkeClusterFromAssetName(asset.get('name') or '')
        if not parsed:
          continue
        asset_location, asset_cluster = parsed
        if cluster_name and asset_cluster != cluster_name:
          continue
        if location and asset_location != location:
          continue
        filtered.append(asset)
      return GroupGkeAssetsByType(filtered)

    return GroupGkeAssetsByType(assets)
