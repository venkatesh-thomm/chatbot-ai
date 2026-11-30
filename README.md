# Enterprise DevOps Incident Investigation Agent

This project investigates AWS and Kubernetes incidents using live operational
evidence. It reports observations, possible causes, evidence gaps, and
recommended next steps. It is not a general-purpose RAG chatbot and does not
claim a root cause without supporting evidence.

The only infrastructure change currently allowed is a Kubernetes Deployment
restart. It requires a separate human approval and is intended for the
configured development environment.

## Implementation status

| Phase | Status in code | Remaining limitation |
|---|---|---|
| 1. On-demand investigation | Implemented | Validate against the target AWS account and EKS cluster. |
| 2. Deeper evidence | Implemented baseline | NetworkPolicy rules are collected, not simulated against a traffic path. Log excerpts are bounded and redaction is best-effort. |
| 3. Approved remediation | Implemented for `restart_deployment` | Rollout completion is not checked automatically. Approval identity currently uses a shared key. |
| 4. Automated triggers | Implemented wiring | Terraform, manifests, alarms, and notifications still need deployment and live verification. |

The repository code and manifests have not yet been verified end-to-end against
live AWS or Kubernetes resources. Deployment manifests contain placeholder
values that must be replaced before applying them.

## Investigation scope

For an on-demand request, the agent gathers:

- **AWS:** tag-scoped EC2 instance state and status checks, CloudWatch metrics
  and associated alarms, and tag-scoped Application Load Balancers, listeners,
  target groups, and target health.
- **Kubernetes:** Pods and warning events, Services, Endpoints, Deployments,
  NetworkPolicy selectors/rules, and recent error-like container log excerpts.
- **Report:** evidence-linked probable causes, observations, evidence gaps,
  troubleshooting recommendations, and `root_cause_confirmed: false`.

The agent uses evidence-based rules for the health investigation; that path
does not require Bedrock. Kubernetes log collection is limited to the last
15 minutes, 100 lines per container, at most 5 Pods and 10 containers, and 30
matching excerpts. Redaction is best-effort, so avoid collecting sensitive
application output. NetworkPolicy objects are reported but the agent does not
simulate packet flow. DNS, VPC routing, security-group reachability, and
distributed tracing are not fully investigated.

AWS resources are scoped by `DEVOPS_TARGET_TAG_KEY` and
`DEVOPS_TARGET_TAG_VALUE`. Kubernetes reads and the approved restart are scoped
to `DEVOPS_KUBERNETES_NAMESPACE`. A namespace is not a cluster boundary:
configure the Kubernetes context, service account, and IAM role for the
development cluster only.

## Run locally

These commands use Windows PowerShell:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
Copy-Item .env.example .env
```

Set the required values in `.env`. Generate independent agent and approver
keys; do not commit them:

```powershell
$env:DEVOPS_AGENT_API_KEY = (python -c "import secrets; print(secrets.token_urlsafe(32))")
$env:DEVOPS_APPROVER_API_KEY = (python -c "import secrets; print(secrets.token_urlsafe(32))")
```

For local AWS and Kubernetes investigation, also configure AWS credentials
with read permissions, the target tag, the AWS region, and a kubeconfig that
can read resources in the configured namespace. To use the approval workflow,
the DynamoDB approval table must exist and the Kubernetes identity must have
permission to patch Deployments in that namespace.

Start the API:

```powershell
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/docs`. `/health/ready` checks required
configuration values; it does not verify connectivity to AWS, DynamoDB, or
Kubernetes.

## Run an investigation

The authenticated endpoint defaults to a cross-service health investigation:

```powershell
curl.exe -X POST http://127.0.0.1:8000/api/agent/run `
  -H "Content-Type: application/json" `
  -H "X-API-Key: $env:DEVOPS_AGENT_API_KEY" `
  -d '{ "prompt": "The application is not accessible, even though the Pods are Running.", "environment": "development", "region": "us-east-1" }'
```

The response's `output.incident_report` includes the reported issue, incident
category, evidence-linked probable causes, evidence gaps, recommendations, and
whether a root cause was confirmed. The current analyzer does not confirm root
cause.

Available `action` values are:

| Action | Behavior |
|---|---|
| `check_health` | Investigate AWS and Kubernetes using the reported incident. This is the default. |
| `list_instances` | List EC2 instances matching the configured tag. |
| `get_instance_cpu` | Read CPU metrics for a matching EC2 instance; requires `target_instance_id`. |
| `list_pods` | Read Kubernetes workload health in the configured namespace. |
| `plan` | Create an investigation plan; does not execute infrastructure changes. |

## Human-approved Deployment restart

Only the `restart_deployment` action is accepted by the remediation API.
Proposals are stored in the dedicated DynamoDB table and expire after 15
minutes. Approval and execution use conditional state transitions so an
approval cannot be consumed twice. Creating a proposal does not change
Kubernetes.

The agent API key and approver API key must be different. The approver key is a
shared credential, and `X-Approver-Id` is only an audit label—not verified
identity. Before production use, place these endpoints behind your
organization's authenticated identity provider or API gateway.

1. Propose a restart:

   ```powershell
   curl.exe -X POST http://127.0.0.1:8000/api/agent/remediations `
     -H "Content-Type: application/json" `
     -H "X-API-Key: $env:DEVOPS_AGENT_API_KEY" `
     -d '{ "incident": "API is returning errors", "environment": "development", "action": "restart_deployment", "deployment_name": "my-api" }'
   ```

2. Copy the returned `approval_id`, then approve and execute it using the
   separate approver credential:

   ```powershell
   $approvalId = "paste-approval-id"
   curl.exe -X POST "http://127.0.0.1:8000/api/agent/remediations/$approvalId/approve" `
     -H "X-Approver-API-Key: $env:DEVOPS_APPROVER_API_KEY" `
     -H "X-Approver-Id: operator@example.com"
   curl.exe -X POST "http://127.0.0.1:8000/api/agent/remediations/$approvalId/execute" `
     -H "X-Approver-API-Key: $env:DEVOPS_APPROVER_API_KEY" `
     -H "X-Approver-Id: operator@example.com"
   ```

Execution patches the target Deployment's Pod-template restart annotation and
records the resulting Kubernetes generation. It does **not** wait for or
verify rollout completion. Check the rollout in Kubernetes before considering
the incident resolved.

## Scheduled and alarm-triggered investigations

Two read-only triggers are included:

1. **CronJob:** runs a cross-service investigation every five minutes and
   publishes SNS only when the health status changes (including recovery).
2. **CloudWatch alarms:** EventBridge sends alarms entering `ALARM` to SQS.
   The worker deduplicates events, checks that the alarm matches discovered
   resources in the configured development scope, runs an investigation, and
   publishes the report to SNS. Failed events are retried and eventually sent
   to a dead-letter queue.

Neither trigger performs remediation. Any remediation still requires the
separate approval workflow.

## Deploy to the development cluster

The Terraform configuration creates the approval and event-deduplication
DynamoDB tables, alarm SQS queue and DLQ, EventBridge rule, SNS topic, and
separate IAM roles for the API and event worker. Apply it using your configured
AWS credentials and Terraform variables:

```powershell
terraform -chdir=infrastructure/terraform apply
terraform -chdir=infrastructure/terraform output -raw devops_alerts_sns_topic_arn
terraform -chdir=infrastructure/terraform output -raw devops_monitor_state_table_name
terraform -chdir=infrastructure/terraform output -raw devops_agent_approval_table_name
terraform -chdir=infrastructure/terraform output -raw devops_alarm_event_queue_url
terraform -chdir=infrastructure/terraform output -raw devops_alarm_event_dedup_table_name
terraform -chdir=infrastructure/terraform output -raw devops_event_worker_irsa_role_arn
```

Before applying Kubernetes manifests:

1. Put the Terraform output values into `k8s/devops-agent-config.yaml`.
2. Set the event-worker IAM role ARN in `k8s/service-account.yaml`. Confirm the
   API and monitor ServiceAccount IAM role ARN is correct for the cluster.
3. Set real image URIs in `k8s/deployment.yaml`,
   `k8s/devops-event-worker.yaml`, and
   `k8s/devops-health-monitor-cronjob.yaml`.
4. Replace remaining `REPLACE_WITH_...` values, including the EC2 tag and SNS
   topic/table values in the CronJob.
5. Create the Kubernetes Secret with separate `api-key` and
   `approver-api-key` entries:

   ```powershell
   kubectl create secret generic devops-agent-auth `
     --from-literal=api-key="$env:DEVOPS_AGENT_API_KEY" `
     --from-literal=approver-api-key="$env:DEVOPS_APPROVER_API_KEY" `
     --namespace default `
     --dry-run=client -o yaml | kubectl apply -f -
   ```

Apply the resources:

```powershell
kubectl apply -f k8s/devops-agent-rbac.yaml
kubectl apply -f k8s/service-account.yaml
kubectl apply -f k8s/devops-agent-config.yaml
kubectl apply -f k8s/deployment.yaml
kubectl apply -f k8s/devops-event-worker.yaml
kubectl apply -f k8s/devops-health-monitor-cronjob.yaml
kubectl rollout status deployment/enterprise-rag-api -n default
kubectl rollout status deployment/devops-event-worker -n default
kubectl get cronjob,jobs,pods -n default
```

Subscribe to the SNS topic and confirm the subscription to receive alerts.
Check worker and CronJob logs after deployment. Confirm that failed messages
reach the SQS DLQ and establish an operational process to inspect and redrive
them.

The API and monitor share the API IAM role; the event worker has a separate
IRSA role. Kubernetes RBAC grants the API permission to patch Deployments for
the approved restart path, while the monitor and event worker have read-only
Kubernetes access.

## API reference

| Method | Endpoint | Authentication | Purpose |
|---|---|---|---|
| `GET` | `/health/live` | None | Liveness check. |
| `GET` | `/health/ready` | None | Configuration check only; not a dependency health check. |
| `POST` | `/api/agent/run` | `X-API-Key` | Investigation or allowlisted read-only action. |
| `POST` | `/api/agent/remediations` | `X-API-Key` | Create a pending restart proposal; does not execute it. |
| `GET` | `/api/agent/remediations/{id}` | `X-API-Key` | Read proposal and audit state. |
| `POST` | `/api/agent/remediations/{id}/approve` | `X-Approver-API-Key` and `X-Approver-Id` | Approve a pending proposal. |
| `POST` | `/api/agent/remediations/{id}/execute` | `X-Approver-API-Key` and `X-Approver-Id` | Execute a previously approved restart once. |

The chat retrieval and Bedrock response-generation flow is not connected; chat
endpoints return HTTP 503 until that separate capability is implemented.
Legacy destructive routes such as `/api/delete_index`, `/api/undeploy_index`,
and `/api/delete_bucket` are not exposed.

## Tests

Run the project tests with:

```powershell
pip install pytest httpx
pytest -q
```

## Build a Docker image

```powershell
docker build -t enterprise-rag-fastapi:dev .
```

To push to ECR, set the registry, region, and repository to match your AWS
account:

```powershell
$Region = "us-east-1"
$EcrRegistry = "<account-id>.dkr.ecr.$Region.amazonaws.com"
$Repository = "enterprise-rag-dev-api"
$ImageTag = "dev"
aws ecr get-login-password --region $Region |
  docker login --username AWS --password-stdin $EcrRegistry
docker tag enterprise-rag-fastapi:dev "${EcrRegistry}/${Repository}:${ImageTag}"
docker push "${EcrRegistry}/${Repository}:${ImageTag}"
```

Update the Kubernetes image fields to the pushed image before deploying. Do not
use `latest` unless you intentionally publish and deploy that tag.

## Security notes

- Keep API keys and AWS credentials out of source control; use Kubernetes
  Secrets and workload IAM roles.
- The original project contained an exposed Google API key reference. Treat
  that key as compromised, revoke/rotate it in Google Cloud, and rotate any
  related service-account credentials.
- Keep this deployment limited to development until the approval identity,
  permissions, and live AWS/Kubernetes behavior have been verified.
