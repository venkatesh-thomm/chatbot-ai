import hmac
import logging
import time
import uuid
from datetime import datetime, timezone

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Header, HTTPException, status

from app.config import get_settings
from app.models.schemas import RemediationProposalRequest
from app.services.kubernetes_remediation import KubernetesRemediationTool

router = APIRouter(
    prefix="/api/agent/remediations",
    tags=["agent-remediation"],
)
logger = logging.getLogger(__name__)
APPROVAL_TTL_SECONDS = 900


def _require_key(
    supplied: str | None,
    expected: str | None,
    role: str,
    *,
    distinct_from: str | None = None,
) -> None:
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"{role} approval workflow is not configured.",
        )
    if distinct_from and hmac.compare_digest(expected, distinct_from):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The approver API key must differ from the agent API key.",
        )
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid or missing {role} API key.",
        )


def _approval_table(settings):
    if (
        not settings.devops_approval_table_name
        or settings.devops_approval_table_name.startswith("REPLACE_WITH_")
    ):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Remediation approval storage is not configured.",
        )
    return boto3.resource(
        "dynamodb",
        region_name=settings.aws_region,
    ).Table(settings.devops_approval_table_name)


def _load_approval(table, approval_id: str) -> dict:
    try:
        item = table.get_item(
            Key={"approval_id": approval_id},
            ConsistentRead=True,
        ).get("Item")
    except BotoCoreError as exc:
        logger.exception("Could not load remediation approval")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not read the remediation approval record.",
        ) from exc

    if not item:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Remediation approval was not found.",
        )
    return item


def _validate_approval_scope(approval: dict, settings) -> None:
    if (
        approval.get("environment") != settings.devops_allowed_environment
        or approval.get("namespace") != settings.devops_kubernetes_namespace
        or approval.get("action") != "restart_deployment"
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The stored remediation is outside the configured allowlist.",
        )


@router.post("")
def create_remediation_proposal(
    request: RemediationProposalRequest,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
):
    settings = get_settings()
    _require_key(x_api_key, settings.devops_agent_api_key, "agent")
    if request.environment != settings.devops_allowed_environment:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The requested environment is outside the configured agent scope.",
        )

    now = int(time.time())
    item = {
        "approval_id": str(uuid.uuid4()),
        "incident": request.incident,
        "environment": request.environment,
        "namespace": settings.devops_kubernetes_namespace,
        "action": request.action,
        "deployment_name": request.deployment_name,
        "status": "pending",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "expires_at": now + APPROVAL_TTL_SECONDS,
        "approval_required": True,
    }

    try:
        _approval_table(settings).put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(approval_id)",
        )
    except HTTPException:
        raise
    except ClientError as exc:
        logger.exception("Could not create remediation proposal")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not persist the remediation proposal.",
        ) from exc
    except BotoCoreError as exc:
        logger.exception("Could not create remediation proposal")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not persist the remediation proposal.",
        ) from exc

    return item


@router.get("/{approval_id}")
def get_remediation_proposal(
    approval_id: str,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
):
    settings = get_settings()
    _require_key(x_api_key, settings.devops_agent_api_key, "agent")
    return _load_approval(_approval_table(settings), approval_id)


@router.post("/{approval_id}/approve")
def approve_remediation(
    approval_id: str,
    x_approver_api_key: str | None = Header(
        default=None,
        alias="X-Approver-API-Key",
    ),
    x_approver_id: str = Header(
        min_length=1,
        max_length=120,
        alias="X-Approver-Id",
    ),
):
    settings = get_settings()
    _require_key(
        x_approver_api_key,
        settings.devops_approver_api_key,
        "approver",
        distinct_from=settings.devops_agent_api_key,
    )
    table = _approval_table(settings)
    approval = _load_approval(table, approval_id)
    _validate_approval_scope(approval, settings)
    now = int(time.time())
    try:
        response = table.update_item(
            Key={"approval_id": approval_id},
            UpdateExpression=(
                "SET #status = :approved, approved_at = :approved_at, "
                "approved_by = :approved_by"
            ),
            ConditionExpression="#status = :pending AND expires_at > :now",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":approved": "approved",
                ":pending": "pending",
                ":approved_at": datetime.now(timezone.utc).isoformat(),
                ":approved_by": x_approver_id,
                ":now": now,
            },
            ReturnValues="ALL_NEW",
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Approval is expired or is no longer pending.",
            ) from exc
        logger.exception("Could not approve remediation proposal")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not update the remediation approval.",
        ) from exc
    except BotoCoreError as exc:
        logger.exception("Could not approve remediation proposal")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not update the remediation approval.",
        ) from exc
    return response["Attributes"]


@router.post("/{approval_id}/execute")
def execute_approved_remediation(
    approval_id: str,
    x_approver_api_key: str | None = Header(
        default=None,
        alias="X-Approver-API-Key",
    ),
    x_approver_id: str = Header(
        min_length=1,
        max_length=120,
        alias="X-Approver-Id",
    ),
):
    settings = get_settings()
    _require_key(
        x_approver_api_key,
        settings.devops_approver_api_key,
        "approver",
        distinct_from=settings.devops_agent_api_key,
    )
    table = _approval_table(settings)
    approval = _load_approval(table, approval_id)
    _validate_approval_scope(approval, settings)

    now = int(time.time())
    try:
        table.update_item(
            Key={"approval_id": approval_id},
            UpdateExpression=(
                "SET #status = :executing, execution_started_at = :started_at, "
                "executed_by = :executed_by"
            ),
            ConditionExpression="#status = :approved AND expires_at > :now",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":executing": "executing",
                ":approved": "approved",
                ":started_at": datetime.now(timezone.utc).isoformat(),
                ":executed_by": x_approver_id,
                ":now": now,
            },
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Approval is expired or has already been consumed.",
            ) from exc
        logger.exception("Could not claim remediation approval")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not claim the remediation approval.",
        ) from exc
    except BotoCoreError as exc:
        logger.exception("Could not claim remediation approval")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not claim the remediation approval.",
        ) from exc

    try:
        execution = KubernetesRemediationTool().restart_deployment(
            name=approval["deployment_name"],
            namespace=approval["namespace"],
        )
    except Exception as exc:
        logger.exception("Approved Deployment restart failed")
        try:
            table.update_item(
                Key={"approval_id": approval_id},
                UpdateExpression="SET #status = :failed, failure_type = :failure",
                ConditionExpression="#status = :executing",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":failed": "execution_failed",
                    ":executing": "executing",
                    ":failure": type(exc).__name__,
                },
            )
        except Exception:
            logger.exception("Could not persist remediation failure state")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=(
                "Approved remediation failed; inspect the audit record and "
                "cluster state before retrying."
            ),
        ) from exc

    try:
        table.update_item(
            Key={"approval_id": approval_id},
            UpdateExpression=(
                "SET #status = :executed, execution_result = :result, "
                "executed_at = :executed_at"
            ),
            ConditionExpression="#status = :executing",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":executed": "executed",
                ":executing": "executing",
                ":result": execution,
                ":executed_at": datetime.now(timezone.utc).isoformat(),
            },
        )
    except Exception as exc:
        logger.exception(
            "Restart request may have succeeded but execution audit state "
            "could not be persisted"
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=(
                "The Deployment restart may have been submitted, but its "
                "audit state could not be saved. Check cluster state and the "
                "approval record before taking further action."
            ),
        ) from exc

    return {
        "approval_id": approval_id,
        "status": "executed",
        "execution_result": execution,
    }
