import os
import re


class KubernetesToolError(RuntimeError):
    """Raised when Kubernetes pod status cannot be read."""


class KubernetesTool:
    """Read pod health from one configured Kubernetes namespace."""

    LOG_TAIL_LINES = 100
    LOG_SINCE_SECONDS = 900
    MAX_LOG_PODS = 5
    MAX_LOG_CONTAINERS = 10
    MAX_LOG_FINDINGS = 30

    def __init__(
        self,
        namespace: str,
        core_v1_api=None,
        apps_v1_api=None,
        networking_v1_api=None,
    ):
        self.namespace = namespace

        # Import lazily so deployments that do not enable Kubernetes need not
        # initialize Kubernetes client configuration during application startup.
        try:
            from kubernetes import client, config
            from kubernetes.client.exceptions import ApiException
            from kubernetes.config.config_exception import ConfigException
        except ImportError as exc:
            raise KubernetesToolError(
                "Install the kubernetes Python package to enable pod inspection."
            ) from exc

        self.api_exception = ApiException
        if core_v1_api is not None:
            self.core_v1_api = core_v1_api
            self.apps_v1_api = apps_v1_api
            self.networking_v1_api = networking_v1_api
            return

        try:
            if os.getenv("KUBERNETES_SERVICE_HOST"):
                config.load_incluster_config()
            else:
                config.load_kube_config()
            self.core_v1_api = client.CoreV1Api()
            self.apps_v1_api = client.AppsV1Api()
            self.networking_v1_api = client.NetworkingV1Api()
        except ConfigException as exc:
            raise KubernetesToolError(
                "Kubernetes client configuration is not available."
            ) from exc

    def list_pods(self) -> dict:
        try:
            response = self.core_v1_api.list_namespaced_pod(
                namespace=self.namespace,
            )
        except self.api_exception as exc:
            # Do not expose raw API bodies or credentials in the public response.
            raise KubernetesToolError(
                f"Kubernetes pod listing failed with HTTP {exc.status}."
            ) from exc

        pods = [self._pod_summary(pod) for pod in response.items]
        warning_events = self._warning_events()
        evidence_gaps = []
        events_by_pod = {}
        for event in warning_events:
            events_by_pod.setdefault(event["pod_name"], []).append(event)

        for pod in pods:
            pod["warning_events"] = events_by_pod.get(pod["name"], [])[:3]

        services, service_gaps = self._services()
        endpoints, endpoint_gaps = self._endpoints()
        deployments, deployment_gaps = self._deployments()
        network_policies, network_policy_gaps = self._network_policies()
        log_findings, log_gaps = self._pod_log_findings(pods)
        evidence_gaps.extend(
            service_gaps
            + endpoint_gaps
            + deployment_gaps
            + network_policy_gaps
            + log_gaps
        )

        return {
            "namespace": self.namespace,
            "pods": pods,
            "pod_count": len(pods),
            "unhealthy_pod_count": sum(not pod["ready"] for pod in pods),
            "services": services,
            "endpoints": endpoints,
            "deployments": deployments,
            "network_policies": network_policies,
            "pod_log_findings": log_findings,
            "evidence_gaps": evidence_gaps,
        }

    def _services(self) -> tuple[list[dict], list[str]]:
        try:
            response = self.core_v1_api.list_namespaced_service(
                namespace=self.namespace,
            )
        except self.api_exception as exc:
            return [], [
                f"Kubernetes Service evidence unavailable with HTTP {exc.status}."
            ]

        services = []
        for service in response.items:
            spec = service.spec
            services.append(
                {
                    "name": service.metadata.name,
                    "type": spec.type,
                    "cluster_ip": spec.cluster_ip,
                    "selector": spec.selector or {},
                    "ports": [
                        {
                            "name": port.name,
                            "protocol": port.protocol,
                            "port": port.port,
                            "target_port": port.target_port,
                        }
                        for port in spec.ports or []
                    ],
                }
            )
        return services, []

    def _endpoints(self) -> tuple[list[dict], list[str]]:
        try:
            response = self.core_v1_api.list_namespaced_endpoints(
                namespace=self.namespace,
            )
        except self.api_exception as exc:
            return [], [
                f"Kubernetes endpoint evidence unavailable with HTTP {exc.status}."
            ]

        endpoints = []
        for item in response.items:
            ready_addresses = []
            not_ready_addresses = []
            for subset in item.subsets or []:
                ready_addresses.extend(
                    address.ip for address in subset.addresses or []
                )
                not_ready_addresses.extend(
                    address.ip for address in subset.not_ready_addresses or []
                )
            endpoints.append(
                {
                    "service_name": item.metadata.name,
                    "ready_addresses": ready_addresses,
                    "not_ready_addresses": not_ready_addresses,
                    "ready_address_count": len(ready_addresses),
                    "not_ready_address_count": len(not_ready_addresses),
                }
            )
        return endpoints, []

    def _deployments(self) -> tuple[list[dict], list[str]]:
        if self.apps_v1_api is None:
            return [], ["Kubernetes Deployment evidence is unavailable."]

        try:
            response = self.apps_v1_api.list_namespaced_deployment(
                namespace=self.namespace,
            )
        except self.api_exception as exc:
            return [], [
                f"Kubernetes Deployment evidence unavailable with HTTP {exc.status}."
            ]

        deployments = []
        for deployment in response.items:
            spec = deployment.spec
            status = deployment.status
            deployments.append(
                {
                    "name": deployment.metadata.name,
                    "desired_replicas": spec.replicas or 0,
                    "ready_replicas": status.ready_replicas or 0,
                    "available_replicas": status.available_replicas or 0,
                    "updated_replicas": status.updated_replicas or 0,
                    "selector": spec.selector.match_labels or {},
                    "conditions": [
                        {
                            "type": condition.type,
                            "status": condition.status,
                            "reason": condition.reason,
                            "message": condition.message,
                        }
                        for condition in status.conditions or []
                    ],
                }
            )
        return deployments, []

    def _network_policies(self) -> tuple[list[dict], list[str]]:
        if self.networking_v1_api is None:
            return [], ["Kubernetes NetworkPolicy evidence is unavailable."]

        try:
            response = self.networking_v1_api.list_namespaced_network_policy(
                namespace=self.namespace,
            )
        except self.api_exception as exc:
            return [], [
                f"Kubernetes NetworkPolicy evidence unavailable with HTTP {exc.status}."
            ]

        policies = []
        for item in response.items:
            spec = item.spec
            policies.append(
                {
                    "name": item.metadata.name,
                    "pod_selector": self._selector_summary(
                        spec.pod_selector
                    ),
                    "policy_types": spec.policy_types or [],
                    "ingress_rules": self._network_policy_rules(
                        spec.ingress or []
                    ),
                    "egress_rules": self._network_policy_rules(
                        spec.egress or []
                    ),
                }
            )
        return policies, []

    @staticmethod
    def _selector_summary(selector) -> dict | None:
        if selector is None:
            return None
        return {
            "match_labels": selector.match_labels or {},
            "match_expressions": [
                {
                    "key": expression.key,
                    "operator": expression.operator,
                    "values": expression.values or [],
                }
                for expression in selector.match_expressions or []
            ],
        }

    @staticmethod
    def _network_policy_rules(rules) -> list[dict]:
        summaries = []
        for rule in rules:
            peers = []
            peer_rules = getattr(rule, "_from", None)
            if peer_rules is None:
                peer_rules = getattr(rule, "to", None)
            for peer in peer_rules or []:
                peers.append(
                    {
                        "pod_selector": (
                            KubernetesTool._selector_summary(
                                peer.pod_selector
                            )
                            if peer.pod_selector
                            else None
                        ),
                        "namespace_selector": (
                            KubernetesTool._selector_summary(
                                peer.namespace_selector
                            )
                            if peer.namespace_selector
                            else None
                        ),
                        "ip_block": (
                            {
                                "cidr": peer.ip_block.cidr,
                                "except": getattr(
                                    peer.ip_block,
                                    "_except",
                                    None,
                                )
                                or [],
                            }
                            if peer.ip_block
                            else None
                        ),
                    }
                )
            summaries.append(
                {
                    "peers": peers,
                    "ports": [
                        {
                            "protocol": port.protocol,
                            "port": port.port,
                            "end_port": port.end_port,
                        }
                        for port in rule.ports or []
                    ],
                }
            )
        return summaries

    @staticmethod
    def _redact_log_line(line: str) -> str:
        line = re.sub(
            r"(?i)\b(authorization\s*[:=]\s*)"
            r"(?:Bearer\s+)?(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)",
            r"\1[REDACTED]",
            line,
        )
        line = re.sub(
            r"(?i)\b(password|passwd|token|secret|api[_-]?key|"
            r"credential|cookie|session|access[_-]?key)"
            r"(\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)",
            r"\1\2[REDACTED]",
            line,
        )
        line = re.sub(
            r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@",
            r"\1[REDACTED]@",
            line,
        )
        line = re.sub(
            r"(?i)\b(Bearer\s+)[^\s,;]+",
            r"\1[REDACTED]",
            line,
        )
        line = re.sub(
            r"\beyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b",
            "[REDACTED]",
            line,
        )
        return re.sub(
            r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
            "[REDACTED]",
            line,
        )

    def _pod_log_findings(
        self,
        pods: list[dict],
    ) -> tuple[list[dict], list[str]]:
        findings = []
        evidence_gaps = []
        error_pattern = re.compile(
            r"\b(error|exception|fatal|panic|failed|failure|timeout|denied)\b",
            re.IGNORECASE,
        )
        selected_pods = sorted(pods, key=lambda pod: pod["name"])
        if len(selected_pods) > self.MAX_LOG_PODS:
            evidence_gaps.append(
                f"Recent logs were sampled from {self.MAX_LOG_PODS} of "
                f"{len(selected_pods)} Pods in namespace {self.namespace}."
            )

        container_count = 0
        for pod in selected_pods[: self.MAX_LOG_PODS]:
            containers = pod.get("containers", [])
            if not containers:
                evidence_gaps.append(
                    f"Recent logs unavailable for Pod {self.namespace}/"
                    f"{pod['name']}: no container status was reported."
                )
                continue

            for container in containers:
                if container_count >= self.MAX_LOG_CONTAINERS:
                    evidence_gaps.append(
                        f"Recent log collection was capped at "
                        f"{self.MAX_LOG_CONTAINERS} containers."
                    )
                    return findings, evidence_gaps
                container_count += 1
                try:
                    log_text = self.core_v1_api.read_namespaced_pod_log(
                        name=pod["name"],
                        namespace=self.namespace,
                        container=container["name"],
                        tail_lines=self.LOG_TAIL_LINES,
                        since_seconds=self.LOG_SINCE_SECONDS,
                        timestamps=True,
                    )
                except self.api_exception as exc:
                    evidence_gaps.append(
                        f"Recent logs unavailable for Pod {self.namespace}/"
                        f"{pod['name']} container {container['name']} "
                        f"with HTTP {exc.status}."
                    )
                    continue

                for line_number, line in enumerate(log_text.splitlines(), start=1):
                    if not error_pattern.search(line):
                        continue
                    findings.append(
                        {
                            "pod_name": pod["name"],
                            "container_name": container["name"],
                            "namespace": self.namespace,
                            "sample_line": self._redact_log_line(line[:500]),
                            "sample_line_number": line_number,
                        }
                    )
                    if len(findings) >= self.MAX_LOG_FINDINGS:
                        evidence_gaps.append(
                            f"Recent log findings were capped at "
                            f"{self.MAX_LOG_FINDINGS} excerpts."
                        )
                        return findings, evidence_gaps

        return findings, evidence_gaps

    def _warning_events(self) -> list[dict]:
        try:
            response = self.core_v1_api.list_namespaced_event(
                namespace=self.namespace,
                field_selector="type=Warning",
            )
        except self.api_exception as exc:
            raise KubernetesToolError(
                f"Kubernetes warning event lookup failed with HTTP {exc.status}."
            ) from exc

        events = []
        for event in response.items:
            involved_object = getattr(event, "involved_object", None)
            if (
                not involved_object
                or involved_object.kind != "Pod"
                or not involved_object.name
            ):
                continue
            events.append(
                {
                    "pod_name": involved_object.name,
                    "reason": event.reason,
                    "message": event.message,
                    "count": event.count,
                    "last_seen": self._timestamp(
                        getattr(event, "last_timestamp", None)
                        or getattr(event, "event_time", None)
                    ),
                }
            )
        events.sort(key=lambda event: event["last_seen"] or "", reverse=True)
        return events

    @staticmethod
    def _timestamp(value):
        return value.isoformat() if hasattr(value, "isoformat") else value

    @staticmethod
    def _pod_summary(pod) -> dict:
        status = pod.status
        container_statuses = (status.container_statuses or []) if status else []
        container_summaries = []

        for container in container_statuses:
            state = container.state
            waiting = getattr(state, "waiting", None)
            terminated = getattr(state, "terminated", None)
            container_summaries.append(
                {
                    "name": container.name,
                    "ready": container.ready,
                    "restart_count": container.restart_count,
                    "state": (
                        "waiting"
                        if waiting
                        else "terminated"
                        if terminated
                        else "running"
                        if getattr(state, "running", None)
                        else "unknown"
                    ),
                    "reason": (
                        waiting.reason
                        if waiting
                        else terminated.reason
                        if terminated
                        else None
                    ),
                }
            )

        ready = bool(container_statuses) and all(
            container.ready for container in container_statuses
        )
        return {
            "name": pod.metadata.name,
            "namespace": pod.metadata.namespace,
            "phase": status.phase if status and status.phase else "Unknown",
            "ready": ready,
            "node": pod.spec.node_name,
            "pod_ip": status.pod_ip if status else None,
            "restart_count": sum(
                container.restart_count for container in container_statuses
            ),
            "containers": container_summaries,
        }
