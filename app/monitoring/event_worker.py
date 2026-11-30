import json
import logging
import sys
import time
import uuid

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from app.agents.graph import DevOpsAgent
from app.config import get_settings
from app.core.logging_config import setup_logging

logger = logging.getLogger(__name__)
EVENT_LEASE_SECONDS = 600
EVENT_RETENTION_SECONDS = 86_400


def _claim_event(table, event_id: str, now: int) -> str | None:
    claim_token = str(uuid.uuid4())
    item = {
        "event_id": event_id,
        "status": "processing",
        "claim_token": claim_token,
        "lease_expires_at": now + EVENT_LEASE_SECONDS,
        "expires_at": now + EVENT_RETENTION_SECONDS,
    }
    try:
        table.put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(event_id)",
        )
        return claim_token
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise

    previous = table.get_item(
        Key={"event_id": event_id},
        ConsistentRead=True,
    ).get("Item", {})
    if previous.get("status") == "completed":
        return None
    if previous.get("lease_expires_at", 0) > now:
        raise RuntimeError("The same alarm event is already being investigated.")

    try:
        table.update_item(
            Key={"event_id": event_id},
            UpdateExpression=(
                "SET #status = :processing, claim_token = :token, "
                "lease_expires_at = :lease, expires_at = :expires"
            ),
            ConditionExpression=(
                "#status <> :completed AND "
                "(attribute_not_exists(lease_expires_at) OR lease_expires_at <= :now)"
            ),
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":processing": "processing",
                ":completed": "completed",
                ":token": claim_token,
                ":lease": now + EVENT_LEASE_SECONDS,
                ":expires": now + EVENT_RETENTION_SECONDS,
                ":now": now,
            },
        )
        return claim_token
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise RuntimeError("The same alarm event is already being investigated.") from exc
        raise


def _release_event(table, event_id: str, claim_token: str) -> None:
    table.delete_item(
        Key={"event_id": event_id},
        ConditionExpression="claim_token = :token",
        ExpressionAttributeValues={":token": claim_token},
    )


def _complete_event(table, event_id: str, claim_token: str) -> None:
    table.update_item(
        Key={"event_id": event_id},
        UpdateExpression="SET #status = :completed, completed_at = :completed_at",
        ConditionExpression="claim_token = :token",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={
            ":completed": "completed",
            ":completed_at": int(time.time()),
            ":token": claim_token,
        },
    )


def process_alarm_event(
    event: dict,
    *,
    settings=None,
    agent=None,
    sns_client=None,
    dedup_table=None,
) -> bool:
    settings = settings or get_settings()
    event_id = event.get("id")
    detail = event.get("detail", {})
    alarm_name = detail.get("alarmName")
    state = detail.get("state", {})
    if (
        not event_id
        or event.get("source") != "aws.cloudwatch"
        or event.get("detail-type") != "CloudWatch Alarm State Change"
        or state.get("value") != "ALARM"
        or not alarm_name
    ):
        raise ValueError("The queue message is not a valid CloudWatch ALARM event.")

    if (
        not settings.devops_event_dedup_table
        or settings.devops_event_dedup_table.startswith("REPLACE_WITH_")
    ):
        raise RuntimeError("DEVOPS_EVENT_DEDUP_TABLE is not configured.")
    if (
        not settings.devops_alerts_sns_topic_arn
        or settings.devops_alerts_sns_topic_arn.startswith("REPLACE_WITH_")
    ):
        raise RuntimeError("DEVOPS_ALERTS_SNS_TOPIC_ARN is not configured.")

    dedup_table = dedup_table or boto3.resource(
        "dynamodb",
        region_name=settings.aws_region,
    ).Table(settings.devops_event_dedup_table)
    claim_token = _claim_event(dedup_table, event_id, int(time.time()))
    if claim_token is None:
        return False

    try:
        incident = (
            f"CloudWatch alarm {alarm_name} entered ALARM state. "
            f"Alarm description: {detail.get('configuration', {}).get('description') or 'not provided'}. "
            f"Investigate related AWS and Kubernetes infrastructure in the configured "
            f"{settings.devops_allowed_environment} environment."
        )
        agent = agent or DevOpsAgent(region=settings.aws_region, settings=settings)
        investigation = agent.run(
            incident,
            environment=settings.devops_allowed_environment,
            action="check_health",
            request_region=settings.aws_region,
        )
        alarm_inventory = investigation.get("output", {}).get(
            "cloudwatch_alarms",
            {},
        )
        if alarm_inventory.get("status") not in {"completed", "skipped"}:
            raise RuntimeError(
                "Could not verify whether the alarm belongs to the configured "
                "development resource scope."
            )
        matching_alarm = any(
            alarm.get("alarm_name") == alarm_name
            for alarm in alarm_inventory.get("alarms", [])
        )
        if not matching_alarm:
            _complete_event(dedup_table, event_id, claim_token)
            logger.info(
                "Skipped out-of-scope CloudWatch alarm event: %s",
                alarm_name,
            )
            return False

        sns_client = sns_client or boto3.client(
            "sns",
            region_name=settings.aws_region,
        )
        sns_client.publish(
            TopicArn=settings.devops_alerts_sns_topic_arn,
            Subject=f"DevOps investigation: {alarm_name}"[:100],
            Message=json.dumps(
                {
                    "event_id": event_id,
                    "alarm_name": alarm_name,
                    "alarm_state": state,
                    "investigation": investigation,
                },
                indent=2,
                default=str,
            ),
        )
        _complete_event(dedup_table, event_id, claim_token)
        return True
    except Exception:
        try:
            _release_event(dedup_table, event_id, claim_token)
        except BotoCoreError:
            logger.exception("Failed to release alarm event investigation lease")
        raise


def main() -> int:
    setup_logging()
    settings = get_settings()
    if (
        not settings.devops_event_queue_url
        or settings.devops_event_queue_url.startswith("REPLACE_WITH_")
        or not settings.devops_event_dedup_table
        or settings.devops_event_dedup_table.startswith("REPLACE_WITH_")
        or not settings.devops_alerts_sns_topic_arn
        or settings.devops_alerts_sns_topic_arn.startswith("REPLACE_WITH_")
    ):
        logger.error("DEVOPS_EVENT_QUEUE_URL is not configured.")
        return 1

    sqs = boto3.client("sqs", region_name=settings.aws_region)
    while True:
        response = sqs.receive_message(
            QueueUrl=settings.devops_event_queue_url,
            MaxNumberOfMessages=5,
            WaitTimeSeconds=20,
            VisibilityTimeout=EVENT_LEASE_SECONDS,
        )
        for message in response.get("Messages", []):
            try:
                event = json.loads(message["Body"])
                process_alarm_event(event, settings=settings)
                sqs.delete_message(
                    QueueUrl=settings.devops_event_queue_url,
                    ReceiptHandle=message["ReceiptHandle"],
                )
            except Exception:
                logger.exception(
                    "Alarm event processing failed; message will be retried."
                )


if __name__ == "__main__":
    sys.exit(main())
