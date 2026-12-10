"""Query shape checks for the live Sock Shop Prometheus contract."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from aiops.core import config, prom


class PromQueryTests(unittest.TestCase):
    def queries(self):
        with patch.object(prom, "range_query", side_effect=lambda query, *args: query):
            return {
                "p95_ms": prom.q_latency_p95(5),
                "error_rate": prom.q_error_rate(5),
                "replicas": prom.q_replicas(5),
                "cpu": prom.q_cpu(5),
                "mem": prom.q_mem(5),
                "rps": prom.q_rps(5),
            }

    def test_request_queries_use_observed_target_identity(self):
        queries = self.queries()
        self.assertIn('sum by (le, job)', queries["p95_ms"])
        self.assertIn(f'namespace="{config.SOCK_NS}"', queries["p95_ms"])
        self.assertIn('"name", "$1", "job"', queries["p95_ms"])
        self.assertIn('status_code=~"5.."', queries["error_rate"])
        self.assertIn(f'namespace="{config.SOCK_NS}"', queries["error_rate"])
        self.assertIn('or on (job) (0 *', queries["error_rate"])
        self.assertIn('"name", "$1", "job"', queries["error_rate"])
        self.assertIn('request_duration_seconds_count', queries["rps"])
        self.assertIn('"name", "$1", "job"', queries["rps"])

    def test_pod_queries_use_owner_join_and_drop_database_workloads(self):
        queries = self.queries()
        for metric in ("cpu", "mem"):
            self.assertIn("kube_pod_owner", queries[metric])
            self.assertIn("max by (namespace,pod,owner_name)", queries[metric])
            self.assertIn('owner_kind="ReplicaSet"', queries[metric])
            self.assertIn('owner_name!~".*-db-[a-z0-9]{9,10}"', queries[metric])
            self.assertIn('"name", "$1", "owner_name"', queries[metric])
        self.assertIn('rate(container_cpu_usage_seconds_total', queries["cpu"])
        self.assertIn('container_memory_working_set_bytes', queries["mem"])

    def test_replicas_query_is_unchanged(self):
        self.assertEqual(
            self.queries()["replicas"],
            f'label_replace(kube_deployment_status_replicas{{namespace="{config.SOCK_NS}"}},'
            ' "name", "$1", "deployment", "(.+)")',
        )


if __name__ == "__main__":
    unittest.main()
