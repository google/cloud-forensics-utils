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
"""Tests for the gcp module - gke.py"""

import typing
import unittest
from unittest import mock

from google.auth.exceptions import DefaultCredentialsError
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError
import urllib3

import libcloudforensics.providers.kubernetes.cluster as k8s
from libcloudforensics import errors
from libcloudforensics.providers.gcp.internal import gke


class GoogleKubernetesEngineTest(unittest.TestCase):
  """Test Google Kubernetes Engine class."""

  @typing.no_type_check
  # The next two decorators enable GkeCluster to be instantiated
  @mock.patch.object(k8s.K8sCluster, '_AuthorizationCheck', mock.Mock)
  @mock.patch.object(gke.GkeCluster, '_GetK8sApiClient', mock.Mock)
  @mock.patch.object(gke.GoogleKubernetesEngine, 'GkeApi')
  def testGetCluster(self, mock_gke_api):
    """Test GkeCluster calls the API correctly and returns its response."""
    clusters_api = mock_gke_api().projects().locations().clusters()
    clusters_api.get.return_value.execute.return_value = {
      'key': 'ddbjnaxz'
    }

    cluster = gke.GkeCluster('fake-project-id', 'fake-zone', 'fake-cluster-id')
    get_operation_result = cluster.GetOperation()

    clusters_api.get.assert_called_once_with(name=cluster.name)
    self.assertEqual({'key': 'ddbjnaxz'}, get_operation_result)

    # Test error case
    clusters_api.get.return_value.execute.side_effect = HttpError(
        resp=mock.Mock(status=404), content=b'Cluster not found')
    with self.assertRaises(errors.ResourceNotFoundError):
      cluster.GetOperation()

  @typing.no_type_check
  @mock.patch.object(k8s.K8sCluster, '_AuthorizationCheck')
  @mock.patch('libcloudforensics.providers.gcp.internal.common.default')
  @mock.patch.object(gke.GkeCluster, 'GetOperation')
  def testDnsEndpointSelectedWhenAllowExternalTraffic(
      self, mock_get_op, mock_default, _):
    """Tests DNS endpoint selection with OAuth2 Bearer auth and public PKI."""
    mock_get_op.return_value = {
        'endpoint': '10.0.0.2',
        'masterAuth': {'clusterCaCertificate': 'ZmFrZS1jYQ=='},
        'privateClusterConfig': {'enablePrivateEndpoint': True},
        'controlPlaneEndpointsConfig': {
            'dnsEndpointConfig': {
                'endpoint': 'gke-abc.us-central1.gke.goog',
                'allowExternalTraffic': True,
            }
        },
    }
    mock_creds = mock.MagicMock()
    mock_creds.valid = False
    mock_creds.token = None

    def _FakeRefresh(_):
      mock_creds.valid = True
      mock_creds.token = 'oauth2-test-token'

    mock_creds.refresh.side_effect = _FakeRefresh
    mock_default.return_value = (mock_creds, 'fake-project-id')

    cluster = gke.GkeCluster('fake-project-id', 'us-central1', 'private-dns')
    cfg = cluster._api_client.configuration  # pylint: disable=protected-access
    self.assertEqual(cfg.host, 'https://gke-abc.us-central1.gke.goog')
    self.assertTrue(cfg.verify_ssl)
    self.assertIsNone(cfg.ssl_ca_cert)
    self.assertEqual(
        cfg.api_key,
        {
            'authorization': 'oauth2-test-token',
            'BearerToken': 'oauth2-test-token',
        })
    self.assertEqual(
        cfg.api_key_prefix,
        {'authorization': 'Bearer', 'BearerToken': 'Bearer'})
    mock_default.assert_called_once_with(scopes=gke.CLOUD_PLATFORM_SCOPES)
    mock_creds.refresh.assert_called_once()

  @typing.no_type_check
  @mock.patch.object(k8s.K8sCluster, '_AuthorizationCheck')
  @mock.patch('libcloudforensics.providers.gcp.internal.common.default')
  @mock.patch.object(gke.GkeCluster, 'GetOperation')
  def testDnsEndpointSkipsRefreshForValidStaticToken(
      self, mock_get_op, mock_default, _):
    """Ensures pre-populated static OAuth2 tokens do not call refresh()."""
    mock_get_op.return_value = {
        'controlPlaneEndpointsConfig': {
            'dnsEndpointConfig': {
                'endpoint': 'gke-xyz.us-central1.gke.goog',
                'allowExternalTraffic': False,
            }
        },
    }
    mock_creds = mock.MagicMock()
    mock_creds.valid = True
    mock_creds.token = 'static-oauth2-token'
    mock_default.return_value = (mock_creds, 'fake-project-id')

    with self.assertLogs(gke.logger, level='WARNING') as log_ctx:
      cluster = gke.GkeCluster(
          'fake-project-id', 'us-central1', 'dns-forced', use_dns_endpoint=True)
    self.assertTrue(
        any('allowExternalTraffic' in msg for msg in log_ctx.output))
    cfg = cluster._api_client.configuration  # pylint: disable=protected-access
    self.assertEqual(cfg.host, 'https://gke-xyz.us-central1.gke.goog')
    self.assertEqual(
        cfg.api_key,
        {
            'authorization': 'static-oauth2-token',
            'BearerToken': 'static-oauth2-token',
        })
    self.assertEqual(
        cfg.get_api_key_with_prefix('authorization'),
        'Bearer static-oauth2-token')
    self.assertEqual(
        cfg.get_api_key_with_prefix('BearerToken'),
        'Bearer static-oauth2-token')
    mock_creds.refresh.assert_not_called()

  @typing.no_type_check
  @mock.patch.object(k8s.K8sCluster, '_AuthorizationCheck')
  @mock.patch('libcloudforensics.providers.gcp.internal.common.default')
  @mock.patch.object(gke.GkeCluster, 'GetOperation')
  def testDnsEndpointRefreshesExpiredTokenViaHook(
      self, mock_get_op, mock_default, _):
    """Tests refresh_api_key_hook refreshes expired tokens and wraps errors."""
    mock_get_op.return_value = {
        'controlPlaneEndpointsConfig': {
            'dnsEndpointConfig': {
                'endpoint': 'gke-abc.us-central1.gke.goog',
                'allowExternalTraffic': True,
            }
        },
    }
    tokens = iter(['initial-token', 'refreshed-token'])
    mock_creds = mock.MagicMock()
    mock_creds.valid = False
    mock_creds.token = None

    def _FakeRefresh(_):
      mock_creds.valid = True
      mock_creds.token = next(tokens)

    mock_creds.refresh.side_effect = _FakeRefresh
    mock_default.return_value = (mock_creds, 'fake-project-id')

    cluster = gke.GkeCluster('fake-project-id', 'us-central1', 'private-dns')
    cfg = cluster._api_client.configuration  # pylint: disable=protected-access
    self.assertIsNotNone(cfg.refresh_api_key_hook)

    # While still valid, hook does not trigger another refresh.
    self.assertEqual(
        cfg.get_api_key_with_prefix('authorization'), 'Bearer initial-token')
    self.assertEqual(mock_creds.refresh.call_count, 1)

    # Once expired, hook refreshes and updates both bearer api_key entries.
    mock_creds.valid = False
    self.assertEqual(
        cfg.get_api_key_with_prefix('authorization'), 'Bearer refreshed-token')
    self.assertEqual(
        cfg.get_api_key_with_prefix('BearerToken'), 'Bearer refreshed-token')
    self.assertEqual(cfg.api_key['authorization'], 'refreshed-token')
    self.assertEqual(cfg.api_key['BearerToken'], 'refreshed-token')
    self.assertEqual(mock_creds.refresh.call_count, 2)

    # RefreshError during hook execution is wrapped as
    # CredentialsConfigurationError.
    mock_creds.valid = False
    mock_creds.refresh.side_effect = RefreshError('token refresh failed')
    with self.assertRaises(errors.CredentialsConfigurationError):
      cfg.get_api_key_with_prefix('authorization')

  @typing.no_type_check
  @mock.patch('libcloudforensics.providers.gcp.internal.common.default')
  @mock.patch.object(gke.GkeCluster, 'GetOperation')
  def testDnsEndpointCredentialErrorsRaise(self, mock_get_op, mock_default):
    """Tests _BuildDnsApiClient wraps DefaultCredentialsError & RefreshError."""
    mock_get_op.return_value = {
        'controlPlaneEndpointsConfig': {
            'dnsEndpointConfig': {
                'endpoint': 'gke-abc.us-central1.gke.goog',
                'allowExternalTraffic': True,
            }
        },
    }

    mock_default.side_effect = DefaultCredentialsError('no adc')
    with self.assertRaises(errors.CredentialsConfigurationError):
      gke.GkeCluster('fake-project-id', 'us-central1', 'dns-cluster')

    mock_default.side_effect = RefreshError('adc refresh error')
    with self.assertRaises(errors.CredentialsConfigurationError):
      gke.GkeCluster('fake-project-id', 'us-central1', 'dns-cluster')

    mock_creds = mock.MagicMock()
    mock_creds.valid = False
    mock_creds.token = None
    mock_creds.refresh.side_effect = RefreshError('initial refresh failed')
    mock_default.side_effect = None
    mock_default.return_value = (mock_creds, 'fake-project-id')
    with self.assertRaises(errors.CredentialsConfigurationError):
      gke.GkeCluster('fake-project-id', 'us-central1', 'dns-cluster')

  @typing.no_type_check
  @mock.patch.object(gke.GkeCluster, 'GetOperation')
  def testForceDnsEndpointWithoutConfigRaises(self, mock_get_op):
    """Tests use_dns_endpoint=True raises when cluster has no DNS endpoint."""
    mock_get_op.return_value = {'endpoint': '35.1.2.3'}
    with self.assertRaises(errors.ResourceNotFoundError):
      gke.GkeCluster(
          'fake-project-id', 'us-central1', 'no-dns', use_dns_endpoint=True)

  @typing.no_type_check
  @mock.patch.object(k8s.K8sCluster, '_AuthorizationCheck')
  @mock.patch('kubernetes.config.kube_config.KubeConfigLoader')
  @mock.patch.object(gke.GkeCluster, 'GetOperation')
  def testIpEndpointFallbackWhenExternalDnsDisabled(
      self, mock_get_op, mock_loader_cls, mock_auth_check):
    """Tests IP fallback on public clusters and unwrapped MaxRetryError."""
    mock_get_op.return_value = {
        'endpoint': '35.192.0.10',
        'masterAuth': {'clusterCaCertificate': 'ZmFrZS1jYQ=='},
        'controlPlaneEndpointsConfig': {
            'dnsEndpointConfig': {
                'endpoint': 'gke-abc.us-central1.gke.goog',
                'allowExternalTraffic': False,
            }
        },
    }

    cluster = gke.GkeCluster(
        'fake-project-id', 'us-central1', 'public-ip-cluster')
    loader_arg = mock_loader_cls.call_args[0][0]
    self.assertEqual(
        loader_arg['clusters'][0]['cluster']['server'], 'https://35.192.0.10')
    self.assertEqual(
        loader_arg['clusters'][0]['cluster']['certificate-authority-data'],
        'ZmFrZS1jYQ==')
    mock_auth_check.assert_called_once_with()
    self.assertIsNone(
        cluster._api_client.configuration.retries)  # pylint: disable=protected-access

    # Non-private IP MaxRetryError propagates unwrapped.
    mock_auth_check.side_effect = urllib3.exceptions.MaxRetryError(
        pool=None, url='https://35.192.0.10', reason=TimeoutError('timed out'))
    with self.assertRaises(urllib3.exceptions.MaxRetryError):
      gke.GkeCluster('fake-project-id', 'us-central1', 'public-ip-cluster')

  @typing.no_type_check
  @mock.patch.object(k8s.K8sCluster, '_AuthorizationCheck')
  @mock.patch('kubernetes.config.kube_config.KubeConfigLoader')
  @mock.patch.object(gke.GkeCluster, 'GetOperation')
  def testPublicEndpointForceIpWhenExternalDnsAllowed(
      self, mock_get_op, mock_loader_cls, mock_auth_check):
    """Tests use_dns_endpoint=False forces IP fallback on a public cluster."""
    mock_get_op.return_value = {
        'endpoint': '35.192.0.10',
        'masterAuth': {'clusterCaCertificate': 'ZmFrZS1jYQ=='},
        'controlPlaneEndpointsConfig': {
            'dnsEndpointConfig': {
                'endpoint': 'gke-pub.us-central1.gke.goog',
                'allowExternalTraffic': True,
            },
            'ipEndpointsConfig': {
                'enabled': True,
                'enablePublicEndpoint': True,
            },
        },
    }

    with self.assertNoLogs(gke.logger, level='WARNING'):
      cluster = gke.GkeCluster(
          'fake-project-id', 'us-central1', 'public-cluster',
          use_dns_endpoint=False)
    loader_arg = mock_loader_cls.call_args[0][0]
    self.assertEqual(
        loader_arg['clusters'][0]['cluster']['server'], 'https://35.192.0.10')
    mock_auth_check.assert_called_once_with()
    self.assertIsNone(
        cluster._api_client.configuration.retries)  # pylint: disable=protected-access

  @typing.no_type_check
  @mock.patch.object(k8s.K8sCluster, '_AuthorizationCheck')
  @mock.patch('kubernetes.config.kube_config.KubeConfigLoader')
  @mock.patch.object(gke.GkeCluster, 'GetOperation')
  def testPrivateEndpointLogsWarningAndWrapsTimeout(
      self, mock_get_op, mock_loader_cls, mock_auth_check):
    """Tests private-endpoint cluster warns, still tries IP, wraps timeout."""
    mock_get_op.return_value = {
        'endpoint': '10.128.0.2',
        'masterAuth': {'clusterCaCertificate': 'ZmFrZS1jYQ=='},
        'privateClusterConfig': {'enablePrivateEndpoint': True},
        'controlPlaneEndpointsConfig': {
            'dnsEndpointConfig': {
                'endpoint': 'gke-priv.us-central1.gke.goog',
                'allowExternalTraffic': False,
            }
        },
    }

    # Case 1: Bastion/VPC connectivity works -> succeeds with warning logged
    with self.assertLogs(gke.logger, level='WARNING') as log_ctx:
      cluster = gke.GkeCluster('fake-project-id', 'us-central1', 'priv-cluster')
    self.assertTrue(
        any('Cloud Asset Inventory' in msg for msg in log_ctx.output))
    mock_loader_cls.assert_called_once()
    mock_auth_check.assert_called_once_with(
        request_timeout=gke.PRIVATE_ENDPOINT_AUTH_TIMEOUT)
    cfg = cluster._api_client.configuration  # pylint: disable=protected-access
    self.assertEqual(cfg.retries.connect, 0)
    self.assertEqual(cfg.retries.total, 3)

    # Case 2: Unreachable outside VPC -> wraps MaxRetryError with CAI guidance
    mock_auth_check.side_effect = urllib3.exceptions.MaxRetryError(
        pool=None, url='https://10.128.0.2', reason=TimeoutError('timed out'))
    with self.assertRaises(errors.OperationFailedError) as ctx:
      gke.GkeCluster('fake-project-id', 'us-central1', 'priv-cluster')
    self.assertIn('Cloud Asset Inventory', str(ctx.exception))

    # Case 3: Non-network urllib3 HTTPError is NOT mislabeled as VPC failure
    mock_auth_check.side_effect = urllib3.exceptions.DecodeError('bad gzip')
    with self.assertRaises(urllib3.exceptions.DecodeError):
      gke.GkeCluster('fake-project-id', 'us-central1', 'priv-cluster')

  @typing.no_type_check
  @mock.patch('kubernetes.client.AuthorizationV1Api')
  @mock.patch('kubernetes.config.kube_config.KubeConfigLoader')
  @mock.patch.object(gke.GkeCluster, 'GetOperation')
  def testPrivateEndpointAuthCheckForwardsRequestTimeout(
      self, mock_get_op, _, mock_auth_api_cls):
    """Tests private-IP auth check forwards _request_timeout to k8s client."""
    mock_get_op.return_value = {
        'endpoint': '10.128.0.2',
        'masterAuth': {'clusterCaCertificate': 'ZmFrZS1jYQ=='},
        'privateClusterConfig': {'enablePrivateEndpoint': True},
    }
    mock_auth_api = mock_auth_api_cls.return_value
    mock_auth_api.create_self_subject_access_review.return_value.status.allowed = True  # pylint: disable=line-too-long

    with self.assertLogs(gke.logger, level='WARNING'):
      gke.GkeCluster('fake-project-id', 'us-central1', 'priv-cluster')

    _, call_kwargs = (
        mock_auth_api.create_self_subject_access_review.call_args)
    self.assertEqual(
        call_kwargs['_request_timeout'], gke.PRIVATE_ENDPOINT_AUTH_TIMEOUT)

  @typing.no_type_check
  @mock.patch.object(k8s.K8sCluster, '_AuthorizationCheck')
  @mock.patch('kubernetes.config.kube_config.KubeConfigLoader')
  @mock.patch.object(gke.GkeCluster, 'GetOperation')
  def testPrivateEndpointForceIpWhenExternalDnsAllowed(
      self, mock_get_op, mock_loader_cls, mock_auth_check):
    """Tests use_dns_endpoint=False warns and wraps errors on private IP."""
    mock_get_op.return_value = {
        'endpoint': '10.128.0.2',
        'masterAuth': {'clusterCaCertificate': 'ZmFrZS1jYQ=='},
        'privateClusterConfig': {'enablePrivateEndpoint': True},
        'controlPlaneEndpointsConfig': {
            'dnsEndpointConfig': {
                'endpoint': 'gke-priv.us-central1.gke.goog',
                'allowExternalTraffic': True,
            }
        },
    }

    with self.assertLogs(gke.logger, level='WARNING') as log_ctx:
      gke.GkeCluster(
          'fake-project-id', 'us-central1', 'priv-cluster',
          use_dns_endpoint=False)
    self.assertTrue(
        any('use_dns_endpoint=False' in msg for msg in log_ctx.output))
    mock_loader_cls.assert_called_once()

    mock_auth_check.side_effect = urllib3.exceptions.MaxRetryError(
        pool=None, url='https://10.128.0.2', reason=TimeoutError('timed out'))
    with self.assertRaises(errors.OperationFailedError) as ctx:
      gke.GkeCluster(
          'fake-project-id', 'us-central1', 'priv-cluster',
          use_dns_endpoint=False)
    self.assertIn('Cloud Asset Inventory', str(ctx.exception))

  @typing.no_type_check
  @mock.patch('kubernetes.config.kube_config.KubeConfigLoader')
  @mock.patch.object(gke.GkeCluster, 'GetOperation')
  def testDnsOnlyClusterRejectsIpFallback(self, mock_get_op, mock_loader_cls):
    """Tests DNS-only clusters raise a clear error instead of TLS failure."""
    dns_host = 'gke-only.us-central1.gke.goog'

    # Case 1: Explicit use_dns_endpoint=False when ipEndpointsConfig disabled.
    mock_get_op.return_value = {
        'endpoint': dns_host,
        'masterAuth': {'clusterCaCertificate': 'ZmFrZS1jYQ=='},
        'controlPlaneEndpointsConfig': {
            'dnsEndpointConfig': {
                'endpoint': dns_host,
                'allowExternalTraffic': True,
            },
            'ipEndpointsConfig': {'enabled': False},
        },
    }
    with self.assertRaises(errors.ResourceNotFoundError) as ctx:
      gke.GkeCluster(
          'fake-project-id', 'us-central1', 'dns-only',
          use_dns_endpoint=False)
    self.assertIn('IP endpoints disabled', str(ctx.exception))
    self.assertIn('use_dns_endpoint=False', str(ctx.exception))

    # Case 2: allowExternalTraffic=False with use_dns_endpoint=None or False
    # must direct caller to enable allowExternalTraffic (not suggest removing
    # use_dns_endpoint=False, which would fail again).
    mock_get_op.return_value['controlPlaneEndpointsConfig'][
        'dnsEndpointConfig']['allowExternalTraffic'] = False
    for flag in (None, False):
      with self.assertRaises(errors.ResourceNotFoundError) as ctx:
        gke.GkeCluster(
            'fake-project-id', 'us-central1', 'dns-only',
            use_dns_endpoint=flag)
      self.assertIn('allowExternalTraffic', str(ctx.exception))
      self.assertNotIn('Remove use_dns_endpoint=False', str(ctx.exception))

    # Case 3: ipEndpointsConfig omits enabled (proto3 default), top-level
    # endpoint mirrors dnsEndpointConfig.endpoint.
    mock_get_op.return_value = {
        'endpoint': dns_host,
        'masterAuth': {'clusterCaCertificate': 'ZmFrZS1jYQ=='},
        'controlPlaneEndpointsConfig': {
            'dnsEndpointConfig': {
                'endpoint': dns_host,
                'allowExternalTraffic': False,
            },
            'ipEndpointsConfig': {},
        },
    }
    with self.assertRaises(errors.ResourceNotFoundError) as ctx:
      gke.GkeCluster('fake-project-id', 'us-central1', 'dns-only')
    self.assertIn('IP endpoints disabled', str(ctx.exception))

    # Case 4: IP endpoints disabled and no DNS endpoint configured (both
    # use_dns_endpoint=None and use_dns_endpoint=False).
    mock_get_op.return_value = {
        'controlPlaneEndpointsConfig': {
            'ipEndpointsConfig': {'enabled': False},
        },
    }
    for flag in (None, False):
      with self.assertRaises(errors.ResourceNotFoundError) as ctx:
        gke.GkeCluster(
            'fake-project-id', 'us-central1', 'no-endpoints',
            use_dns_endpoint=flag)
      self.assertIn('no DNS endpoint configured', str(ctx.exception))

    mock_loader_cls.assert_not_called()

  def testClusterPostureHelpers(self) -> None:
    """Tests shared cluster posture functions on Standard & Autopilot dicts."""
    standard_insecure: typing.Dict[str, typing.Any] = {
        'endpoint': '35.1.2.3',
        'nodeConfig': {},
    }
    self.assertFalse(gke.IsAutopilotEnabled(standard_insecure))
    self.assertFalse(gke.IsWorkloadIdentityEnabled(standard_insecure))
    self.assertFalse(gke.IsLegacyEndpointsDisabled(standard_insecure))
    self.assertFalse(gke.IsNetworkPolicyEnabled(standard_insecure))
    self.assertFalse(gke.IsPrivateEndpointEnabled(standard_insecure))
    self.assertFalse(gke.IsPrivateNodesEnabled(standard_insecure))
    self.assertFalse(gke.IsDnsExternalTrafficAllowed(standard_insecure))
    self.assertFalse(gke.IsMasterAuthorizedNetworksEnabled(standard_insecure))

    autopilot_private: typing.Dict[str, typing.Any] = {
        'autopilot': {'enabled': True},
        'workloadIdentityConfig': {'workloadPool': 'proj.svc.id.goog'},
        'networkConfig': {
            'datapathProvider': 'ADVANCED_DATAPATH',
            'defaultEnablePrivateNodes': True,
        },
        'controlPlaneEndpointsConfig': {
            'dnsEndpointConfig': {
                'endpoint': 'gke-ap.us-central1.gke.goog',
                'allowExternalTraffic': True,
            },
            'ipEndpointsConfig': {
                'enabled': True,
                'enablePublicEndpoint': False,
                'authorizedNetworksConfig': {'enabled': True},
            },
        },
    }
    self.assertTrue(gke.IsAutopilotEnabled(autopilot_private))
    self.assertTrue(gke.IsWorkloadIdentityEnabled(autopilot_private))
    self.assertTrue(gke.IsLegacyEndpointsDisabled(autopilot_private))
    self.assertTrue(gke.IsNetworkPolicyEnabled(autopilot_private))
    self.assertTrue(gke.IsPrivateEndpointEnabled(autopilot_private))
    self.assertTrue(gke.IsPrivateNodesEnabled(autopilot_private))
    self.assertTrue(gke.IsDnsExternalTrafficAllowed(autopilot_private))
    self.assertTrue(gke.IsMasterAuthorizedNetworksEnabled(autopilot_private))

    # ipEndpointsConfig variants where IsPrivateEndpointEnabled must be False.
    self.assertFalse(
        gke.IsPrivateEndpointEnabled({
            'controlPlaneEndpointsConfig': {
                'ipEndpointsConfig': {
                    'enabled': True,
                    'enablePublicEndpoint': True,
                }
            }
        }))
    self.assertFalse(
        gke.IsPrivateEndpointEnabled({
            'controlPlaneEndpointsConfig': {
                'ipEndpointsConfig': {'enabled': False},
            }
        }))

  def testIsWorkloadIdentityEnabledNodePools(self) -> None:
    """Tests Standard node pool checks and partially migrated clusters."""
    # Cluster-level workloadPool alone without GKE_METADATA must return False.
    cluster_level_only: typing.Dict[str, typing.Any] = {
        'workloadIdentityConfig': {'workloadPool': 'proj.svc.id.goog'},
        'nodeConfig': {},
    }
    self.assertFalse(gke.IsWorkloadIdentityEnabled(cluster_level_only))

    # Cluster-level workloadPool with explicit GCE_METADATA -> False.
    gce_metadata_only: typing.Dict[str, typing.Any] = {
        'workloadIdentityConfig': {'workloadPool': 'proj.svc.id.goog'},
        'nodeConfig': {'workloadMetadataConfig': {'mode': 'GCE_METADATA'}},
    }
    self.assertFalse(gke.IsWorkloadIdentityEnabled(gce_metadata_only))

    # Partially migrated Standard cluster: top-level nodeConfig mirrors pool 0
    # (GKE_METADATA), but pool 1 still uses GCE_METADATA -> False.
    partially_migrated: typing.Dict[str, typing.Any] = {
        'workloadIdentityConfig': {'workloadPool': 'proj.svc.id.goog'},
        'nodeConfig': {'workloadMetadataConfig': {'mode': 'GKE_METADATA'}},
        'nodePools': [
            {'config': {'workloadMetadataConfig': {'mode': 'GKE_METADATA'}}},
            {'config': {'workloadMetadataConfig': {'mode': 'GCE_METADATA'}}},
        ],
    }
    self.assertFalse(gke.IsWorkloadIdentityEnabled(partially_migrated))

    # Standard cluster with a pool missing workloadMetadataConfig -> False.
    unset_pool_mode: typing.Dict[str, typing.Any] = {
        'workloadIdentityConfig': {'workloadPool': 'proj.svc.id.goog'},
        'nodePools': [
            {'config': {'workloadMetadataConfig': {'mode': 'GKE_METADATA'}}},
            {'config': {}},
        ],
    }
    self.assertFalse(gke.IsWorkloadIdentityEnabled(unset_pool_mode))

    # Standard cluster with all pools on GKE_METADATA -> True.
    all_migrated: typing.Dict[str, typing.Any] = {
        'workloadIdentityConfig': {'workloadPool': 'proj.svc.id.goog'},
        'nodePools': [
            {'config': {'workloadMetadataConfig': {'mode': 'GKE_METADATA'}}},
            {'config': {'workloadMetadataConfig': {'mode': 'GKE_METADATA'}}},
        ],
    }
    self.assertTrue(gke.IsWorkloadIdentityEnabled(all_migrated))

    # Autopilot enforces GKE_METADATA even without nodeConfig or nodePools.
    self.assertTrue(
        gke.IsWorkloadIdentityEnabled({'autopilot': {'enabled': True}}))

  def testIsLegacyEndpointsDisabledNodePools(self) -> None:
    """Tests Standard node pool checks for disable-legacy-endpoints."""
    # Partially migrated: nodeConfig mirrors pool 0 ('true'), pool 1 is 'false'.
    partially_disabled: typing.Dict[str, typing.Any] = {
        'nodeConfig': {'metadata': {'disable-legacy-endpoints': 'true'}},
        'nodePools': [
            {'config': {'metadata': {'disable-legacy-endpoints': 'true'}}},
            {'config': {'metadata': {'disable-legacy-endpoints': 'false'}}},
        ],
    }
    self.assertFalse(gke.IsLegacyEndpointsDisabled(partially_disabled))

    # Standard cluster with a pool missing disable-legacy-endpoints -> False.
    unset_pool: typing.Dict[str, typing.Any] = {
        'nodePools': [
            {'config': {'metadata': {'disable-legacy-endpoints': 'true'}}},
            {'config': {'metadata': {}}},
        ],
    }
    self.assertFalse(gke.IsLegacyEndpointsDisabled(unset_pool))

    # Standard cluster with all pools disabling legacy endpoints -> True.
    all_disabled: typing.Dict[str, typing.Any] = {
        'nodePools': [
            {'config': {'metadata': {'disable-legacy-endpoints': 'true'}}},
            {'config': {'metadata': {'disable-legacy-endpoints': 'true'}}},
        ],
    }
    self.assertTrue(gke.IsLegacyEndpointsDisabled(all_disabled))

    # Autopilot disables legacy endpoints even without nodeConfig or nodePools.
    self.assertTrue(
        gke.IsLegacyEndpointsDisabled({'autopilot': {'enabled': True}}))

  def testIsPrivateNodesEnabledNodePools(self) -> None:
    """Tests per-pool enablePrivateNodes overrides against cluster defaults."""
    # Cluster default True, but pool 1 overrides enablePrivateNodes=False.
    overridden_public: typing.Dict[str, typing.Any] = {
        'networkConfig': {'defaultEnablePrivateNodes': True},
        'nodePools': [
            {'networkConfig': {}},
            {'networkConfig': {'enablePrivateNodes': False}},
        ],
    }
    self.assertFalse(gke.IsPrivateNodesEnabled(overridden_public))

    # Cluster default True, pool 0 inherits default, pool 1 sets True.
    inherited_private: typing.Dict[str, typing.Any] = {
        'networkConfig': {'defaultEnablePrivateNodes': True},
        'nodePools': [
            {'networkConfig': {}},
            {'networkConfig': {'enablePrivateNodes': True}},
        ],
    }
    self.assertTrue(gke.IsPrivateNodesEnabled(inherited_private))

    # Cluster default False, all pools explicitly set enablePrivateNodes=True.
    explicit_all_private: typing.Dict[str, typing.Any] = {
        'networkConfig': {'defaultEnablePrivateNodes': False},
        'nodePools': [
            {'networkConfig': {'enablePrivateNodes': True}},
            {'networkConfig': {'enablePrivateNodes': True}},
        ],
    }
    self.assertTrue(gke.IsPrivateNodesEnabled(explicit_all_private))

  @typing.no_type_check
  @mock.patch.object(k8s.K8sCluster, '_AuthorizationCheck')
  @mock.patch('kubernetes.config.kube_config.KubeConfigLoader')
  @mock.patch.object(gke.GkeCluster, 'GetOperation')
  def testNullFieldsReturnDefaultsAndNonDictRaises(
      self, mock_get_op, mock_loader_cls, _):
    """Tests explicit None fields return defaults while non-dicts raise."""
    null_fields_cluster = {
        'endpoint': '35.192.0.10',
        'masterAuth': {'clusterCaCertificate': 'ZmFrZS1jYQ=='},
        'autopilot': None,
        'nodeConfig': None,
        'nodePools': None,
        'networkPolicy': None,
        'networkConfig': None,
        'privateClusterConfig': None,
        'controlPlaneEndpointsConfig': None,
        'masterAuthorizedNetworksConfig': None,
    }
    self.assertFalse(gke.IsAutopilotEnabled(null_fields_cluster))
    self.assertFalse(gke.IsWorkloadIdentityEnabled(null_fields_cluster))
    self.assertFalse(gke.IsLegacyEndpointsDisabled(null_fields_cluster))
    self.assertFalse(gke.IsNetworkPolicyEnabled(null_fields_cluster))
    self.assertFalse(gke.IsPrivateEndpointEnabled(null_fields_cluster))
    self.assertFalse(gke.IsPrivateNodesEnabled(null_fields_cluster))
    self.assertFalse(gke.IsDnsExternalTrafficAllowed(null_fields_cluster))
    self.assertFalse(
        gke.IsMasterAuthorizedNetworksEnabled(null_fields_cluster))

    # _GetK8sApiClient also tolerates explicit None config blocks.
    mock_get_op.return_value = null_fields_cluster
    gke.GkeCluster('fake-project-id', 'us-central1', 'null-fields')
    mock_loader_cls.assert_called_once()

    # Non-dict, non-None intermediate values still fail explicitly.
    with self.assertRaises(KeyError):
      gke.IsAutopilotEnabled({'autopilot': 'invalid'})

  @typing.no_type_check
  @mock.patch.object(k8s.K8sCluster, '_AuthorizationCheck', mock.Mock)
  @mock.patch.object(gke.GkeCluster, '_GetK8sApiClient', mock.Mock)
  @mock.patch.object(gke.GkeCluster, 'GetOperation')
  def testGkeClusterPostureInstanceMethods(self, mock_get_op):
    """Tests GkeCluster posture instance methods delegate properly."""
    mock_get_op.return_value = {
        'privateClusterConfig': {
            'enablePrivateEndpoint': True,
            'enablePrivateNodes': True,
        },
        'masterAuthorizedNetworksConfig': {'enabled': True},
        'networkPolicy': {'enabled': True},
        'nodeConfig': {
            'workloadMetadataConfig': {'mode': 'GKE_METADATA'},
            'metadata': {'disable-legacy-endpoints': 'true'},
        },
        'controlPlaneEndpointsConfig': {
            'dnsEndpointConfig': {
                'endpoint': 'gke-1.us-central1.gke.goog',
                'allowExternalTraffic': True,
            }
        },
    }
    cluster = gke.GkeCluster('fake-project-id', 'us-central1', 'hardened')
    self.assertTrue(cluster.IsPrivateEndpointEnabled())
    self.assertTrue(cluster.IsPrivateNodesEnabled())
    self.assertTrue(cluster.IsMasterAuthorizedNetworksEnabled())
    self.assertTrue(cluster.IsNetworkPolicyEnabled())
    self.assertTrue(cluster.IsWorkloadIdentityEnabled())
    self.assertTrue(cluster.IsLegacyEndpointsDisabled())
    self.assertTrue(cluster.IsDnsExternalTrafficAllowed())
    self.assertFalse(cluster.IsAutopilotEnabled())


if __name__ == '__main__':
  unittest.main()
