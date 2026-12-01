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
| 3. Approved remediation | Implemented for `restart_deployment` | Agent and approver keys must be different. The approver key is shared, and rollout completion is not checked automatically. |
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

The agent API key and approver API key must be different; readiness fails and
approval/execution requests are rejected if they match. The approver key is a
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

## Step-by-step development deployment

These deployment steps use Windows PowerShell, AWS CLI, Terraform, Docker, and
`kubectl`. Run them only against the intended development AWS account and EKS
cluster. The Terraform root config manages more than the agent (including
networking, EKS, ECR, and OpenSearch); review the plan and expected AWS costs
before applying it.

### 1. Check tools, AWS account, and Terraform variables

Install and configure AWS CLI, Terraform, Docker, and `kubectl`. Confirm the
AWS identity before creating resources:

```powershell
aws sts get-caller-identity
terraform version
kubectl version --client
docker version
```

In `infrastructure/terraform/terraform.tfvars`, verify the AWS region,
development environment, EKS cluster name, existing S3 bucket, and IAM user
settings. Set `eks_public_access_cidrs` to your current public IPv4 address
with `/32`; do not use `0.0.0.0/0`. The sample file is
`infrastructure/terraform/terraform.tfvars.example`.

Initialize and validate the Terraform configuration:

```powershell
terraform -chdir=infrastructure/terraform init
terraform -chdir=infrastructure/terraform fmt -check
terraform -chdir=infrastructure/terraform validate
```

### 2. Create or update the AWS/EKS infrastructure

If this Terraform state does not yet contain a reachable EKS cluster, first
create the EKS node group and its dependencies. This is a staged bootstrap
because the Terraform Helm/Kubernetes providers need a working cluster:

```powershell
terraform -chdir=infrastructure/terraform plan -target=aws_eks_node_group.main
```

Review the plan, especially resource replacement and cost, then apply the same
target:

```powershell
terraform -chdir=infrastructure/terraform apply -target=aws_eks_node_group.main
```

If the EKS cluster already exists and is reachable, skip this targeted
bootstrap. Configure `kubectl` for the cluster managed by this Terraform state:

```powershell
$Region = "us-east-1" # Change this if terraform.tfvars uses another region.
$ClusterName = terraform -chdir=infrastructure/terraform output -raw eks_cluster_name
aws eks update-kubeconfig --region $Region --name $ClusterName
kubectl get nodes
```

Now create/update the rest of the Terraform resources. The plan may include
the SNS topic, DynamoDB tables, EventBridge rule, SQS queues, IAM policies,
ECR, OpenSearch, and other existing project infrastructure. Review it before
applying:

```powershell
terraform -chdir=infrastructure/terraform plan
terraform -chdir=infrastructure/terraform apply
```

Do not continue until Terraform completes successfully and `kubectl get nodes`
shows ready development worker nodes.

### 3. Read the required Terraform outputs

Save these values for the manifest configuration in the next step:

```powershell
$Region = "us-east-1" # Keep this consistent with terraform.tfvars.
$EcrRepositoryUrl = terraform -chdir=infrastructure/terraform output -raw ecr_repository_url
$ApiRoleArn = terraform -chdir=infrastructure/terraform output -raw app_irsa_role_arn
$EventWorkerRoleArn = terraform -chdir=infrastructure/terraform output -raw devops_event_worker_irsa_role_arn
$ApprovalTable = terraform -chdir=infrastructure/terraform output -raw devops_agent_approval_table_name
$MonitorTable = terraform -chdir=infrastructure/terraform output -raw devops_monitor_state_table_name
$EventQueueUrl = terraform -chdir=infrastructure/terraform output -raw devops_alarm_event_queue_url
$EventDedupTable = terraform -chdir=infrastructure/terraform output -raw devops_alarm_event_dedup_table_name
$AlertsTopicArn = terraform -chdir=infrastructure/terraform output -raw devops_alerts_sns_topic_arn
$OpenSearchEndpoint = terraform -chdir=infrastructure/terraform output -raw opensearch_collection_endpoint
```

### 4. Build and push the application image

The API, CronJob, and event worker all use the same container image. ECR tags
are immutable in this Terraform setup, so use a new tag for each build:

```powershell
$ImageTag = "dev-" + (Get-Date -Format "yyyyMMdd-HHmmss")
$EcrRegistry = ($EcrRepositoryUrl -split "/")[0]
$ImageUri = "${EcrRepositoryUrl}:${ImageTag}"

aws ecr get-login-password --region $Region |
  docker login --username AWS --password-stdin $EcrRegistry
docker build -t $ImageUri .
docker push $ImageUri
```

Wait for the push to finish before deploying. Record `$ImageUri`; it is used by
the API, monitor CronJob, and event worker.

### 5. Generate separate API and approver keys

Generate two different secrets and keep them private:

```powershell
$env:DEVOPS_AGENT_API_KEY = python -c "import secrets; print(secrets.token_urlsafe(32))"
$env:DEVOPS_APPROVER_API_KEY = python -c "import secrets; print(secrets.token_urlsafe(32))"
if ($env:DEVOPS_AGENT_API_KEY -eq $env:DEVOPS_APPROVER_API_KEY) {
  throw "Agent and approver keys must differ."
}
```

The application also rejects equal keys and `/health/ready` remains unhealthy
if they match. `X-Approver-Id` is not authenticated identity; it is only
recorded as an audit label.

### 6. Fill in the Kubernetes manifests

Edit the following files with the Terraform outputs, image URI, and your
development tag values. Replace every `REPLACE_WITH_...` value:

| File | Values to set |
|---|---|
| `k8s/devops-agent-config.yaml` | Approval table, event queue URL, event-dedup table, and SNS topic ARN from Step 3. |
| `k8s/service-account.yaml` | Set the API and monitor role annotations to `$ApiRoleArn`; set the event-worker role annotation to `$EventWorkerRoleArn`. |
| `k8s/deployment.yaml` | Set the API image to `$ImageUri`; set `OPENSEARCH_ENDPOINT` to `$OpenSearchEndpoint`. |
| `k8s/devops-event-worker.yaml` | Set the worker image to `$ImageUri`, AWS region, and development EC2 tag key/value. |
| `k8s/devops-health-monitor-cronjob.yaml` | Set the CronJob image to `$ImageUri`, AWS region, development EC2 tag key/value, `$AlertsTopicArn`, and `$MonitorTable`. |

These manifests use the `default` namespace. If you change it, update the
namespace in each manifest, the RBAC bindings, Terraform OIDC trust subjects,
and application settings consistently.

Check that no placeholders remain:

```powershell
Select-String -Path k8s\devops-agent-config.yaml,k8s\service-account.yaml,k8s\deployment.yaml,k8s\devops-event-worker.yaml,k8s\devops-health-monitor-cronjob.yaml -Pattern "REPLACE_WITH_"
```

No matches should be returned. The existing API/monitor role ARNs must also be
checked in `k8s/service-account.yaml`—they may refer to another account.

### 7. Create the Kubernetes Secret and apply resources

Create the Secret without writing the secret values into YAML or source
control:

```powershell
kubectl create secret generic devops-agent-auth `
  --from-literal=api-key="$env:DEVOPS_AGENT_API_KEY" `
  --from-literal=approver-api-key="$env:DEVOPS_APPROVER_API_KEY" `
  --namespace default `
  --dry-run=client -o yaml | kubectl apply -f -
```

Apply the RBAC, ServiceAccounts, ConfigMap, workloads, and CronJob:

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

The API Service is `ClusterIP`, so it is reachable inside the cluster only.
For local verification, use a separate PowerShell window:

```powershell
kubectl port-forward service/enterprise-rag-api 8000:80 -n default
```

In another window, check readiness and submit a read-only investigation:

```powershell
curl.exe http://127.0.0.1:8000/health/ready
curl.exe -X POST http://127.0.0.1:8000/api/agent/run `
  -H "Content-Type: application/json" `
  -H "X-API-Key: $env:DEVOPS_AGENT_API_KEY" `
  -d '{ "prompt": "Check development AWS and Kubernetes health", "environment": "development", "region": "us-east-1" }'
```

`/health/ready` checks configuration, not AWS/Kubernetes connectivity. Check
pod logs and the investigation response for permission or evidence gaps.

### 8. Verify scheduled and alarm-triggered runs

Subscribe to `$AlertsTopicArn` and confirm the subscription. Inspect the
CronJob and its logs:

```powershell
kubectl get cronjob,jobs -n default
$JobName = "replace-with-the-job-name-shown-above"
kubectl logs "job/$JobName" -n default
kubectl logs deployment/devops-event-worker -n default
```

Trigger or wait for a **development-scoped** CloudWatch alarm to enter `ALARM`,
then verify the worker investigation and SNS report. Inspect the SQS dead-letter
queue for delivery or processing failures and define who will investigate and
redrive messages. Do not use a production alarm as a deployment test.

### 9. Exercise the approved restart only in development

After confirming the target Deployment is safe to restart, follow the
human-approved restart workflow above. Then check rollout completion manually:

```powershell
$DeploymentName = "my-api"
kubectl rollout status "deployment/$DeploymentName" -n default
```

The API and monitor use the API IAM role. The event worker has a separate IRSA
role. Kubernetes RBAC gives only the API permission to patch Deployments; the
monitor and event worker are read-only.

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
