import hmac

from fastapi import APIRouter, HTTPException, status
from app.config import get_settings

router = APIRouter(tags=["health"])


@router.get("/health/live")
def liveness():
    return {"status": "ok"}


@router.get("/health/ready")
def readiness():
    settings = get_settings()

    def is_configured(value: str | None) -> bool:
        return bool(value) and not value.startswith("REPLACE_WITH_")

    agent_key = settings.devops_agent_api_key
    approver_key = settings.devops_approver_api_key
    required_configuration = {
        "devops_agent_api_key": is_configured(agent_key),
        "devops_approver_api_key": is_configured(approver_key),
        "approval_keys_are_distinct": bool(
            is_configured(agent_key)
            and is_configured(approver_key)
            and not hmac.compare_digest(agent_key, approver_key)
        ),
        "approval_table": is_configured(settings.devops_approval_table_name),
        "ec2_scope_tag": is_configured(
            settings.devops_target_tag_key
        )
        and is_configured(
            settings.devops_target_tag_value
        ),
        "kubernetes_namespace": is_configured(
            settings.devops_kubernetes_namespace
        ),
        "aws_region": is_configured(settings.aws_region),
    }
    ready = all(required_configuration.values())
    if not ready:
        missing_configuration = [
            name
            for name, configured in required_configuration.items()
            if not configured
        ]
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "status": "not_ready",
                "environment": settings.environment,
                "aws_region": settings.aws_region,
                "missing_configuration": missing_configuration,
            },
        )

    return {
        "status": "ready",
        "environment": settings.environment,
        "aws_region": settings.aws_region,
        "investigation_configuration": required_configuration,
    }
