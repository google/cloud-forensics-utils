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
"""Tests for the gcp module - cloudasset.py."""

import json
import typing
import unittest
from unittest import mock

from google.auth.exceptions import DefaultCredentialsError
from google.auth.exceptions import RefreshError
from google.oauth2 import credentials as oauth2_credentials
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest

from libcloudforensics import errors
from libcloudforensics.providers.gcp.internal import cloudasset
from libcloudforensics.providers.gcp.internal import project as gcp_project


def _MakeRbacAsset(
    asset_type: str,
    name: str,
    data: typing.Dict[str, typing.Any],
    cluster: str = 'c1') -> typing.Dict[str, typing.Any]:
  """Builds a minimal CAI RBAC asset dictionary for tests."""
  return {
      'name': (
          '//container.googleapis.com/projects/fake-proj/locations/us-central1/'
          'clusters/{0:s}/rbac.authorization.k8s.io/{1:s}'.format(
              cluster, name)),
      'assetType': asset_type,
      'resource': {'data': data},
  }


class GoogleCloudAssetTest(unittest.TestCase):
  """Tests for GoogleCloudAsset, grouping helpers, and RBAC analysis."""

  @typing.no_type_check
  @mock.patch('libcloudforensics.providers.gcp.internal.common.CreateService')
  def testCaiApiUsesTwoArgCreateService(self, mock_create_service):
    """Ensures CaiApi preserves the 2-arg common.CreateService contract."""
    client = cloudasset.GoogleCloudAsset('fake-project')
    client.CaiApi()
    mock_create_service.assert_called_once_with('cloudasset', 'v1')

  @typing.no_type_check
  @mock.patch.object(cloudasset.GoogleCloudAsset, 'CaiApi')
  def testListAssetsPaginationHeadersAndReadTime(self, mock_cai_api):
    """Tests pagination, pageSize capping, billing header, and readTime."""
    req_page1 = mock.MagicMock()
    req_page1.headers = {}
    req_page1.execute.return_value = {
        'assets': [{'name': 'asset-1', 'assetType': 'k8s.io/Pod'}],
        'nextPageToken': 'token-2',
    }
    req_page2 = mock.MagicMock()
    req_page2.headers = {}
    req_page2.execute.return_value = {
        'assets': [{'name': 'asset-2', 'assetType': 'k8s.io/Node'}],
    }

    list_fn = mock_cai_api.return_value.assets.return_value.list
    list_fn.side_effect = [req_page1, req_page2]

    cai = cloudasset.GoogleCloudAsset(
        'target-proj', billing_project='default-billing')
    assets = cai.ListAssets(
        asset_types=['k8s.io/Pod', 'k8s.io/Node'],
        read_time='2026-11-01T00:00:00Z',
        billing_project='override-billing',
        page_size=5000,
    )

    self.assertEqual(len(assets), 2)
    self.assertEqual(assets[0]['name'], 'asset-1')
    self.assertEqual(assets[1]['name'], 'asset-2')
    self.assertEqual(
        req_page1.headers['X-Goog-User-Project'], 'override-billing')
    self.assertEqual(
        req_page2.headers['X-Goog-User-Project'], 'override-billing')

    first_call = list_fn.call_args_list[0].kwargs
    second_call = list_fn.call_args_list[1].kwargs
    self.assertEqual(first_call['parent'], 'projects/target-proj')
    self.assertEqual(first_call['contentType'], 'RESOURCE')
    self.assertEqual(first_call['pageSize'], 1000)
    self.assertEqual(first_call['readTime'], '2026-11-01T00:00:00Z')
    self.assertEqual(
        first_call['assetTypes'], ['k8s.io/Pod', 'k8s.io/Node'])
    self.assertNotIn('pageToken', first_call)
    self.assertEqual(second_call['pageToken'], 'token-2')

  @typing.no_type_check
  @mock.patch.object(cloudasset.GoogleCloudAsset, 'CaiApi')
  def testListAssetsDefaultBillingProjectAndErrors(self, mock_cai_api):
    """Tests default billing_project header and credential/HTTP errors."""
    req = mock.MagicMock()
    req.headers = {}
    req.execute.return_value = {'assets': []}
    mock_cai_api.return_value.assets.return_value.list.return_value = req

    cai = cloudasset.GoogleCloudAsset(
        'target-proj', billing_project='billing-proj')
    cai.ListAssets(page_size=0)
    self.assertEqual(req.headers['X-Goog-User-Project'], 'billing-proj')
    self.assertEqual(
        mock_cai_api.return_value.assets.return_value.list.call_args.kwargs[
            'pageSize'],
        1)

    req.execute.side_effect = DefaultCredentialsError('no creds')
    with self.assertRaises(errors.CredentialsConfigurationError):
      cai.ListAssets()

    req.execute.side_effect = RefreshError('expired')
    with self.assertRaises(errors.CredentialsConfigurationError):
      cai.ListAssets()

    req.execute.side_effect = HttpError(
        resp=mock.Mock(status=403), content=b'Permission denied')
    with self.assertRaises(HttpError):
      cai.ListAssets()

  @typing.no_type_check
  @mock.patch.object(cloudasset.GoogleCloudAsset, 'CaiApi')
  def testListAssetsOverridesAdcQuotaProjectViaClonedTransport(
      self, mock_cai_api):
    """Tests billing_project overrides ADC quota_project_id on the wire."""
    captured_headers: typing.List[typing.Dict[str, str]] = []
    pages = iter([
        {
            'assets': [{'name': 'asset-1', 'assetType': 'k8s.io/Pod'}],
            'nextPageToken': 'token-2',
        },
        {
            'assets': [{'name': 'asset-2', 'assetType': 'k8s.io/Node'}],
        },
    ])

    class _AuthorizedTransport:
      """Minimal AuthorizedHttp-compatible transport capturing wire headers."""

      def __init__(self, credentials):
        self.credentials = credentials

      def request(  # pylint: disable=invalid-name
          self, uri, method='GET', body=None, headers=None, **kwargs):
        """Captures wire headers after applying credentials."""
        del body, kwargs
        req_headers = dict(headers or {})
        self.credentials.before_request(mock.Mock(), method, uri, req_headers)
        captured_headers.append(req_headers)
        payload = json.dumps(next(pages)).encode('utf-8')
        return mock.Mock(status=200), payload

    adc_creds = oauth2_credentials.Credentials(
        token='adc-token', quota_project_id='adc-default-quota-proj')
    auth_http = _AuthorizedTransport(adc_creds)

    def _MakeRequest(**_):
      return HttpRequest(
          auth_http,
          lambda _resp, content: json.loads(content.decode('utf-8')),
          'https://cloudasset.googleapis.com/v1/projects/target-proj/assets')

    mock_cai_api.return_value.assets.return_value.list.side_effect = (
        _MakeRequest)

    cai = cloudasset.GoogleCloudAsset(
        'target-proj', billing_project='override-billing-proj')
    assets = cai.ListAssets()

    self.assertEqual(len(assets), 2)
    self.assertEqual(len(captured_headers), 2)
    for hdrs in captured_headers:
      self.assertEqual(hdrs.get('x-goog-user-project'), 'override-billing-proj')
      self.assertNotIn('X-Goog-User-Project', hdrs)
    # Original shared transport credentials must not be mutated.
    self.assertEqual(adc_creds.quota_project_id, 'adc-default-quota-proj')
    self.assertEqual(
        auth_http.credentials.quota_project_id, 'adc-default-quota-proj')

  def testParseGkeClusterFromAssetName(self) -> None:
    """Tests regional, zonal, numeric project, and non-GKE asset names."""
    self.assertEqual(
        cloudasset.ParseGkeClusterFromAssetName(
            '//container.googleapis.com/projects/my-proj/locations/'
            'us-central1/clusters/prod-1'),
        ('us-central1', 'prod-1'))
    self.assertEqual(
        cloudasset.ParseGkeClusterFromAssetName(
            '//container.googleapis.com/projects/123456/zones/us-east1-b/'
            'clusters/zonal-c/k8s/namespaces/default/pods/web-1'),
        ('us-east1-b', 'zonal-c'))
    self.assertIsNone(
        cloudasset.ParseGkeClusterFromAssetName(
            '//compute.googleapis.com/projects/my-proj/zones/us-central1-a/'
            'instances/vm-1'))

  def testGroupGkeAssetsByCluster(self) -> None:
    """Tests grouping multi-cluster CAI assets by (location, cluster)."""
    raw_assets = [
        {
            'name': (
                '//container.googleapis.com/projects/p1/locations/us-central1/'
                'clusters/c1'),
            'assetType': 'container.googleapis.com/Cluster',
        },
        {
            'name': (
                '//container.googleapis.com/projects/p1/locations/us-central1/'
                'clusters/c1/k8s/namespaces/default/pods/p1'),
            'assetType': 'k8s.io/Pod',
        },
        {
            'name': (
                '//container.googleapis.com/projects/p1/zones/europe-west1-b/'
                'clusters/c2/k8s/nodes/n1'),
            'assetType': 'k8s.io/Node',
        },
        {
            'name': '//storage.googleapis.com/some-bucket',
            'assetType': 'storage.googleapis.com/Bucket',
        },
    ]

    grouped = cloudasset.GroupGkeAssetsByCluster(raw_assets)
    self.assertEqual(
        set(grouped.keys()),
        {('us-central1', 'c1'), ('europe-west1-b', 'c2')})
    self.assertEqual(len(grouped[('us-central1', 'c1')]['clusters']), 1)
    self.assertEqual(len(grouped[('us-central1', 'c1')]['pods']), 1)
    self.assertEqual(len(grouped[('europe-west1-b', 'c2')]['nodes']), 1)

  @typing.no_type_check
  @mock.patch.object(cloudasset.GoogleCloudAsset, 'ListAssets')
  def testListGkeClusterAssetsFilteringAndGrouping(self, mock_list_assets):
    """Tests ListGkeClusterAssets filters by cluster/location and groups."""
    mock_list_assets.return_value = [
        {
            'name': (
                '//container.googleapis.com/projects/p1/locations/us-central1/'
                'clusters/target-c'),
            'assetType': 'container.googleapis.com/Cluster',
        },
        {
            'name': (
                '//container.googleapis.com/projects/p1/locations/us-central1/'
                'clusters/target-c/k8s/namespaces/default/pods/app'),
            'assetType': 'k8s.io/Pod',
        },
        {
            'name': (
                '//container.googleapis.com/projects/p1/locations/us-central1/'
                'clusters/other-c/k8s/namespaces/default/pods/other'),
            'assetType': 'k8s.io/Pod',
        },
        {
            'name': (
                '//container.googleapis.com/projects/p1/locations/us-east1/'
                'clusters/target-c/k8s/namespaces/default/pods/wrong-loc'),
            'assetType': 'k8s.io/Pod',
        },
        {
            'name': (
                '//container.googleapis.com/projects/p1/locations/us-central1/'
                'clusters/target-c/apps/namespaces/default/deployments/web'),
            'assetType': 'apps.k8s.io/Deployment',
        },
    ]

    cai = cloudasset.GoogleCloudAsset('p1')
    grouped = cai.ListGkeClusterAssets(
        cluster_name='target-c',
        location='us-central1',
        read_time='2026-11-15T12:00:00Z',
        billing_project='quota-proj',
    )

    mock_list_assets.assert_called_once_with(
        asset_types=cloudasset.GKE_ALL_ASSET_TYPES,
        content_type='RESOURCE',
        read_time='2026-11-15T12:00:00Z',
        billing_project='quota-proj',
    )
    self.assertEqual(len(grouped['clusters']), 1)
    self.assertEqual(len(grouped['pods']), 1)
    self.assertEqual(len(grouped['workloads']), 1)
    self.assertEqual(grouped['nodes'], [])

  @typing.no_type_check
  @mock.patch.object(cloudasset.GoogleCloudAsset, 'ListAssets')
  def testListGkeClusterAssetsToggleOptionalTypes(self, mock_list_assets):
    """Tests include_workloads=False and include_rbac=False."""
    mock_list_assets.return_value = []
    cai = cloudasset.GoogleCloudAsset('p1')
    cai.ListGkeClusterAssets(include_workloads=False, include_rbac=False)
    mock_list_assets.assert_called_once_with(
        asset_types=cloudasset.GKE_CORE_ASSET_TYPES,
        content_type='RESOURCE',
        read_time=None,
        billing_project=None,
    )

  @typing.no_type_check
  @mock.patch.object(cloudasset.GoogleCloudAsset, 'ListAssets')
  def testListGkeClusterAssetsEmptyAndCustomAssetTypes(self, mock_list_assets):
    """Tests empty asset_types skips RPC and custom types land in 'other'."""
    cai = cloudasset.GoogleCloudAsset('p1')

    # Explicit empty list returns empty group without querying CAI.
    empty = cai.ListGkeClusterAssets(asset_types=[])
    mock_list_assets.assert_not_called()
    self.assertEqual(empty['pods'], [])
    self.assertEqual(empty['other'], [])

    # Custom K8s asset types (e.g. CronJob) are preserved under 'other'.
    cron_asset = {
        'name': (
            '//container.googleapis.com/projects/p1/locations/us-central1/'
            'clusters/target-c/batch/namespaces/default/cronjobs/nightly'),
        'assetType': 'batch.k8s.io/CronJob',
    }
    mock_list_assets.return_value = [cron_asset]
    grouped = cai.ListGkeClusterAssets(
        cluster_name='target-c',
        location='us-central1',
        asset_types=['batch.k8s.io/CronJob'],
    )
    mock_list_assets.assert_called_once_with(
        asset_types=['batch.k8s.io/CronJob'],
        content_type='RESOURCE',
        read_time=None,
        billing_project=None,
    )
    self.assertEqual(grouped['other'], [cron_asset])

  def testFindInsecureRbacBindings(self) -> None:
    """Tests positive detections and default GKE allowlist filtering."""
    rbac_assets = [
        # Default GKE public discovery binding -> MUST be ignored
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRoleBinding',
            'clusterrolebindings/system-public-info',
            {
                'metadata': {'name': 'system:public-info-viewer'},
                'roleRef': {
                    'kind': 'ClusterRole',
                    'name': 'system:public-info-viewer',
                },
                'subjects': [
                    {'kind': 'Group', 'name': 'system:unauthenticated'},
                    {'kind': 'Group', 'name': 'system:authenticated'},
                ],
            }),
        # Default system:masters & kube-system SA cluster-admin -> ignored
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRoleBinding',
            'clusterrolebindings/cluster-admin',
            {
                'metadata': {'name': 'cluster-admin'},
                'roleRef': {'kind': 'ClusterRole', 'name': 'cluster-admin'},
                'subjects': [
                    {'kind': 'Group', 'name': 'system:masters'},
                    {
                        'kind': 'ServiceAccount',
                        'name': 'gke-controller',
                        'namespace': 'kube-system',
                    },
                    {
                        'kind': 'ServiceAccount',
                        'name': 'cim-agent',
                        'namespace': 'gke-managed-cim',
                    },
                ],
            }),
        # Insecure: system:anonymous bound to non-default role -> flagged
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRoleBinding',
            'clusterrolebindings/anon-view',
            {
                'metadata': {'name': 'anon-view'},
                'roleRef': {'kind': 'ClusterRole', 'name': 'view'},
                'subjects': [{'kind': 'User', 'name': 'system:anonymous'}],
            }),
        # Insecure: system:serviceaccounts bound to custom role -> flagged
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRoleBinding',
            'clusterrolebindings/all-sas-admin',
            {
                'metadata': {'name': 'all-sas-admin'},
                'roleRef': {'kind': 'ClusterRole', 'name': 'cluster-admin'},
                'subjects': [
                    {'kind': 'Group', 'name': 'system:serviceaccounts'},
                ],
            }),
        # Insecure: non-system user bound to cluster-admin -> flagged
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRoleBinding',
            'clusterrolebindings/dev-admin',
            {
                'metadata': {'name': 'dev-admin'},
                'roleRef': {'kind': 'ClusterRole', 'name': 'cluster-admin'},
                'subjects': [
                    {'kind': 'User', 'name': 'alice@example.com'},
                    {
                        'kind': 'ServiceAccount',
                        'name': 'app-sa',
                        'namespace': 'default',
                    },
                ],
            }),
        # Custom ClusterRole granting nodes/proxy + impersonate + token create
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRole',
            'clusterroles/custom-escalator',
            {
                'metadata': {'name': 'custom-escalator'},
                'rules': [
                    {
                        'apiGroups': [''],
                        'resources': ['nodes/proxy', 'serviceaccounts/token'],
                        'verbs': ['get', 'create'],
                    },
                    {
                        'apiGroups': [''],
                        'resources': ['users'],
                        'verbs': ['impersonate', 'escalate'],
                    },
                ],
            }),
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRoleBinding',
            'clusterrolebindings/escalator-binding',
            {
                'metadata': {'name': 'escalator-binding'},
                'roleRef': {
                    'kind': 'ClusterRole',
                    'name': 'custom-escalator',
                },
                'subjects': [{'kind': 'User', 'name': 'bob@example.com'}],
            }),
        # Custom namespaced Role granting wildcard verb/resource -> flagged
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/Role',
            'namespaces/prod/roles/ns-wildcard',
            {
                'metadata': {'name': 'ns-wildcard', 'namespace': 'prod'},
                'rules': [
                    {'apiGroups': ['*'], 'resources': ['*'], 'verbs': ['*']},
                ],
            }),
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/RoleBinding',
            'namespaces/prod/rolebindings/prod-wildcard-rb',
            {
                'metadata': {'name': 'prod-wildcard-rb', 'namespace': 'prod'},
                'roleRef': {'kind': 'Role', 'name': 'ns-wildcard'},
                'subjects': [
                    {'kind': 'ServiceAccount', 'name': 'worker-sa'},
                ],
            }),
        # Spoofed namespaced Role named system:discovery bound to
        # system:authenticated -> MUST NOT be allowlisted
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/RoleBinding',
            'namespaces/prod/rolebindings/spoofed-discovery',
            {
                'metadata': {
                    'name': 'spoofed-discovery',
                    'namespace': 'prod',
                },
                'roleRef': {'kind': 'Role', 'name': 'system:discovery'},
                'subjects': [
                    {'kind': 'Group', 'name': 'system:authenticated'},
                ],
            }),
    ]

    # Verify both raw list and grouped dict inputs produce identical findings.
    findings = cloudasset.FindInsecureRbacBindings(rbac_assets)
    grouped_findings = cloudasset.FindInsecureRbacBindings(
        cloudasset.GroupGkeAssetsByType(rbac_assets))
    self.assertEqual(findings, grouped_findings)

    by_key = {
        (f['binding_name'], f['subject_name']): f for f in findings
    }
    self.assertEqual(len(findings), 7)

    self.assertIn(('anon-view', 'system:anonymous'), by_key)
    self.assertIn(
        'Public/wildcard subject',
        by_key[('anon-view', 'system:anonymous')]['reason'])

    self.assertIn(('all-sas-admin', 'system:serviceaccounts'), by_key)
    self.assertIn(
        'Bound to cluster-admin',
        by_key[('all-sas-admin', 'system:serviceaccounts')]['reason'])

    self.assertIn(('dev-admin', 'alice@example.com'), by_key)
    self.assertIn(('dev-admin', 'default/app-sa'), by_key)

    escalator = by_key[('escalator-binding', 'bob@example.com')]
    self.assertIn('nodes/proxy', escalator['reason'])
    self.assertIn('serviceaccounts/token', escalator['reason'])
    self.assertIn('escalate, impersonate', escalator['reason'])

    ns_wild = by_key[('prod-wildcard-rb', 'prod/worker-sa')]
    self.assertEqual(ns_wild['binding_kind'], 'RoleBinding')
    self.assertEqual(ns_wild['namespace'], 'prod')
    self.assertIn('wildcard verb', ns_wild['reason'])
    self.assertIn('wildcard resource', ns_wild['reason'])

    self.assertIn(('spoofed-discovery', 'system:authenticated'), by_key)

  def testFindInsecureRbacBindingsMultiClusterAndNullFields(self) -> None:
    """Tests per-cluster role isolation, attribution, and malformed fields."""
    assets: typing.List[typing.Dict[str, typing.Any]] = [
        # Explicit None and non-dict fields must not crash.
        {
            'name': None,
            'assetType': 'rbac.authorization.k8s.io/ClusterRoleBinding',
            'resource': None,
        },
        {
            'name': (
                '//container.googleapis.com/projects/fake-proj/locations/'
                'us-central1/clusters/c1/rbac.authorization.k8s.io/'
                'clusterrolebindings/malformed'),
            'assetType': 'rbac.authorization.k8s.io/ClusterRoleBinding',
            'resource': {'data': 'not-a-dict'},
        },
        {
            'name': (
                '//container.googleapis.com/projects/fake-proj/locations/'
                'us-central1/clusters/c1/rbac.authorization.k8s.io/'
                'clusterrolebindings/malformed-nested'),
            'assetType': 'rbac.authorization.k8s.io/ClusterRoleBinding',
            'resource': {
                'data': {
                    'metadata': 'not-a-dict',
                    'roleRef': ['not-a-dict'],
                    'subjects': 'not-a-list',
                }
            },
        },
        # Synthetic asset without a GKE cluster path -> empty location/cluster.
        {
            'name': 'synthetic-binding',
            'assetType': 'rbac.authorization.k8s.io/ClusterRoleBinding',
            'resource': {
                'data': {
                    'metadata': {'name': 'no-cluster-admin'},
                    'roleRef': {'kind': 'ClusterRole', 'name': 'cluster-admin'},
                    'subjects': [{'kind': 'User', 'name': 'ext@example.com'}],
                }
            },
        },
        # Cluster c1 has a benign ClusterRole named 'ops-role'.
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRole',
            'clusterroles/ops-role',
            {
                'metadata': {'name': 'ops-role'},
                'rules': [{'resources': ['pods'], 'verbs': ['get', 'list']}],
            },
            cluster='c1'),
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRoleBinding',
            'clusterrolebindings/c1-ops',
            {
                'metadata': {'name': 'c1-ops'},
                'roleRef': {'kind': 'ClusterRole', 'name': 'ops-role'},
                'subjects': [{'kind': 'User', 'name': 'benign@example.com'}],
            },
            cluster='c1'),
        # Cluster c2 has a privileged ClusterRole with the same name 'ops-role'.
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRole',
            'clusterroles/ops-role',
            {
                'metadata': {'name': 'ops-role'},
                'rules': [{'resources': ['*'], 'verbs': ['*']}],
            },
            cluster='c2'),
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRoleBinding',
            'clusterrolebindings/c2-ops',
            {
                'metadata': {'name': 'c2-ops'},
                'roleRef': {'kind': 'ClusterRole', 'name': 'ops-role'},
                'subjects': [{'kind': 'User', 'name': 'priv@example.com'}],
            },
            cluster='c2'),
    ]

    findings = cloudasset.FindInsecureRbacBindings(assets)
    by_binding = {f['binding_name']: f for f in findings}
    self.assertEqual(set(by_binding.keys()), {'c2-ops', 'no-cluster-admin'})
    self.assertEqual(by_binding['c2-ops']['location'], 'us-central1')
    self.assertEqual(by_binding['c2-ops']['cluster'], 'c2')
    self.assertEqual(by_binding['c2-ops']['subject_name'], 'priv@example.com')
    self.assertEqual(by_binding['no-cluster-admin']['location'], '')
    self.assertEqual(by_binding['no-cluster-admin']['cluster'], '')

  def testFindInsecureRbacBindingsUserBoundServiceAccount(self) -> None:
    """Tests ServiceAccounts bound as kind: User cannot bypass detection."""
    assets = [
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRoleBinding',
            'clusterrolebindings/user-sa-admin',
            {
                'metadata': {'name': 'user-sa-admin'},
                'roleRef': {'kind': 'ClusterRole', 'name': 'cluster-admin'},
                'subjects': [
                    # Non-system SA bound as User -> MUST be flagged
                    {
                        'kind': 'User',
                        'name': 'system:serviceaccount:default:app-sa',
                    },
                    # Built-in system SAs bound as User -> ignored
                    {
                        'kind': 'User',
                        'name': 'system:serviceaccount:kube-system:controller',
                    },
                    {
                        'kind': 'User',
                        'name': 'system:serviceaccount:gke-managed-cim:agent',
                    },
                    # Malformed / non-User system:serviceaccount: -> flagged
                    {
                        'kind': 'User',
                        'name': 'system:serviceaccount:kube-system:a:b',
                    },
                    {
                        'kind': 'User',
                        'name': 'system:serviceaccount:kube-system:',
                    },
                    {
                        'kind': 'Group',
                        'name': 'system:serviceaccount:kube-system:grp',
                    },
                ],
            }),
    ]

    findings = cloudasset.FindInsecureRbacBindings(assets)
    flagged_subjects = {f['subject_name'] for f in findings}
    self.assertEqual(
        flagged_subjects,
        {
            'system:serviceaccount:default:app-sa',
            'system:serviceaccount:kube-system:a:b',
            'system:serviceaccount:kube-system:',
            'system:serviceaccount:kube-system:grp',
        })

  def testFindInsecureRbacBindingsScopedPublicRoleAllowlist(self) -> None:
    """Tests public-role allowlist is scoped per (role, subject) pair."""
    assets = [
        # Default bindings -> MUST be ignored
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRoleBinding',
            'clusterrolebindings/default-discovery',
            {
                'metadata': {'name': 'default-discovery'},
                'roleRef': {'kind': 'ClusterRole', 'name': 'system:discovery'},
                'subjects': [
                    {'kind': 'Group', 'name': 'system:authenticated'},
                ],
            }),
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRoleBinding',
            'clusterrolebindings/default-trust-bundle',
            {
                'metadata': {'name': 'default-trust-bundle'},
                'roleRef': {
                    'kind': 'ClusterRole',
                    'name': 'system:cluster-trust-bundle-discovery',
                },
                'subjects': [
                    {'kind': 'Group', 'name': 'system:serviceaccounts'},
                ],
            }),
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRoleBinding',
            'clusterrolebindings/default-oidc',
            {
                'metadata': {'name': 'default-oidc'},
                'roleRef': {
                    'kind': 'ClusterRole',
                    'name': 'system:service-account-issuer-discovery',
                },
                'subjects': [
                    {'kind': 'Group', 'name': 'system:serviceaccounts'},
                ],
            }),
        # Unexpected anonymous/unauthenticated bindings on allowlisted roles ->
        # MUST be flagged
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRoleBinding',
            'clusterrolebindings/unauth-discovery',
            {
                'metadata': {'name': 'unauth-discovery'},
                'roleRef': {'kind': 'ClusterRole', 'name': 'system:discovery'},
                'subjects': [
                    {'kind': 'Group', 'name': 'system:unauthenticated'},
                    {'kind': 'User', 'name': 'system:anonymous'},
                ],
            }),
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRoleBinding',
            'clusterrolebindings/anon-public-info',
            {
                'metadata': {'name': 'anon-public-info'},
                'roleRef': {
                    'kind': 'ClusterRole',
                    'name': 'system:public-info-viewer',
                },
                'subjects': [
                    {'kind': 'User', 'name': 'system:anonymous'},
                ],
            }),
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRoleBinding',
            'clusterrolebindings/unauth-trust-bundle',
            {
                'metadata': {'name': 'unauth-trust-bundle'},
                'roleRef': {
                    'kind': 'ClusterRole',
                    'name': 'system:cluster-trust-bundle-discovery',
                },
                'subjects': [
                    {'kind': 'Group', 'name': 'system:unauthenticated'},
                ],
            }),
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRoleBinding',
            'clusterrolebindings/unauth-basic-user',
            {
                'metadata': {'name': 'unauth-basic-user'},
                'roleRef': {'kind': 'ClusterRole', 'name': 'system:basic-user'},
                'subjects': [
                    {'kind': 'Group', 'name': 'system:authenticated'},
                    {'kind': 'Group', 'name': 'system:unauthenticated'},
                ],
            }),
    ]

    findings = cloudasset.FindInsecureRbacBindings(assets)
    flagged_pairs = {(f['binding_name'], f['subject_name']) for f in findings}
    self.assertEqual(
        flagged_pairs,
        {
            ('unauth-discovery', 'system:unauthenticated'),
            ('unauth-discovery', 'system:anonymous'),
            ('anon-public-info', 'system:anonymous'),
            ('unauth-trust-bundle', 'system:unauthenticated'),
            ('unauth-basic-user', 'system:unauthenticated'),
        })

  def testFindInsecureRbacBindingsRoleBindingClusterRoleAndNsGroup(
      self) -> None:
    """Tests RoleBinding -> ClusterRole and system:serviceaccounts:<ns>."""
    assets = [
        # RoleBinding referencing ClusterRole/cluster-admin -> MUST flag
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/RoleBinding',
            'namespaces/prod/rolebindings/prod-admin-rb',
            {
                'metadata': {'name': 'prod-admin-rb', 'namespace': 'prod'},
                'roleRef': {'kind': 'ClusterRole', 'name': 'cluster-admin'},
                'subjects': [
                    {'kind': 'User', 'name': 'alice@example.com'},
                    {'kind': 'Group', 'name': 'system:serviceaccounts:prod'},
                ],
            }),
        # Custom privileged ClusterRole referenced via RoleBinding by a
        # namespace SA group -> MUST flag
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRole',
            'clusterroles/role-binder',
            {
                'metadata': {'name': 'role-binder'},
                'rules': [
                    {
                        'apiGroups': ['rbac.authorization.k8s.io'],
                        'resources': ['roles'],
                        'verbs': ['bind'],
                    },
                ],
            }),
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/RoleBinding',
            'namespaces/staging/rolebindings/staging-binder-rb',
            {
                'metadata': {
                    'name': 'staging-binder-rb',
                    'namespace': 'staging',
                },
                'roleRef': {'kind': 'ClusterRole', 'name': 'role-binder'},
                'subjects': [
                    {
                        'kind': 'Group',
                        'name': 'system:serviceaccounts:staging',
                    },
                ],
            }),
        # Benign ClusterRole bound to namespace SA group -> NOT flagged
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/ClusterRole',
            'clusterroles/pod-reader',
            {
                'metadata': {'name': 'pod-reader'},
                'rules': [{'resources': ['pods'], 'verbs': ['get', 'list']}],
            }),
        _MakeRbacAsset(
            'rbac.authorization.k8s.io/RoleBinding',
            'namespaces/staging/rolebindings/staging-reader-rb',
            {
                'metadata': {
                    'name': 'staging-reader-rb',
                    'namespace': 'staging',
                },
                'roleRef': {'kind': 'ClusterRole', 'name': 'pod-reader'},
                'subjects': [
                    {
                        'kind': 'Group',
                        'name': 'system:serviceaccounts:staging',
                    },
                ],
            }),
    ]

    findings = cloudasset.FindInsecureRbacBindings(assets)
    by_key = {(f['binding_name'], f['subject_name']): f for f in findings}
    self.assertEqual(
        set(by_key.keys()),
        {
            ('prod-admin-rb', 'alice@example.com'),
            ('prod-admin-rb', 'system:serviceaccounts:prod'),
            ('staging-binder-rb', 'system:serviceaccounts:staging'),
        })
    prod_ns_group = by_key[('prod-admin-rb', 'system:serviceaccounts:prod')]
    self.assertEqual(prod_ns_group['binding_kind'], 'RoleBinding')
    self.assertEqual(prod_ns_group['namespace'], 'prod')
    self.assertEqual(prod_ns_group['role_kind'], 'ClusterRole')
    self.assertEqual(prod_ns_group['role_name'], 'cluster-admin')
    self.assertIn('Bound to cluster-admin', prod_ns_group['reason'])

    staging_binder = by_key[
        ('staging-binder-rb', 'system:serviceaccounts:staging')]
    self.assertEqual(staging_binder['binding_kind'], 'RoleBinding')
    self.assertEqual(staging_binder['role_kind'], 'ClusterRole')
    self.assertIn('bind', staging_binder['reason'])

  def testProjectCloudAssetProperty(self) -> None:
    """Tests GoogleCloudProject.cloudasset lazy initialization."""
    proj = gcp_project.GoogleCloudProject('fake-project')
    cai = proj.cloudasset
    self.assertIsInstance(cai, cloudasset.GoogleCloudAsset)
    self.assertEqual(cai.project_id, 'fake-project')
    self.assertIs(proj.cloudasset, cai)


if __name__ == '__main__':
  unittest.main()
