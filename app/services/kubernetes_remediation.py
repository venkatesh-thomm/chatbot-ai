from datetime import datetime, timezone
import os


class KubernetesRemediationError(RuntimeError):
    """Raised when an approved Kubernetes restart cannot be submitted."""


class KubernetesRemediationTool:
    def __init__(self, apps_v1_api=None):
        if apps_v1_api is not None:
            self.apps_v1_api = apps_v1_api
            return

        try:
            from kubernetes import client, config
            from kubernetes.config.config_exception import ConfigException
        except ImportError as exc:
            raise KubernetesRemediationError(
                "Install the kubernetes Python package to enable approved remediation."
            ) from exc

        try:
            if os.getenv("KUBERNETES_SERVICE_HOST"):
                config.load_incluster_config()
            else:
                config.load_kube_config()
            self.apps_v1_api = client.AppsV1Api()
        except ConfigException as exc:
            raise KubernetesRemediationError(
                "Kubernetes client configuration is not available."
            ) from exc

    def restart_deployment(self, name: str, namespace: str) -> dict:
        restarted_at = datetime.now(timezone.utc).isoformat()
        patch = {
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {
                            "devops-agent/restarted-at": restarted_at,
                        }
                    }
                }
            }
        }

        try:
            deployment = self.apps_v1_api.patch_namespaced_deployment(
                name=name,
                namespace=namespace,
                body=patch,
            )
        except Exception as exc:
            raise KubernetesRemediationError(
                f"Approved Deployment restart failed ({type(exc).__name__})."
            ) from exc

        return {
            "name": deployment.metadata.name,
            "namespace": deployment.metadata.namespace,
            "generation": deployment.metadata.generation,
            "restart_requested_at": restarted_at,
            "rollout_verified": False,
        }
