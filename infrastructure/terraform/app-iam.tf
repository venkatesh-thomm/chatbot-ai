
data "aws_iam_policy_document" "app_irsa_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.eks.arn]
    }

    condition {
      test     = "StringEquals"
      variable = "${replace(aws_iam_openid_connect_provider.eks.url, "https://", "")}:aud"
      values   = ["sts.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "${replace(aws_iam_openid_connect_provider.eks.url, "https://", "")}:sub"
      values = [
        "system:serviceaccount:default:enterprise-rag-api",
        "system:serviceaccount:default:devops-monitor"
      ]
    }
  }
}

resource "aws_iam_role" "app" {
  name               = "${var.project_name}-${var.environment}-api-role"
  assume_role_policy = data.aws_iam_policy_document.app_irsa_trust.json
}

data "aws_iam_policy_document" "event_worker_irsa_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.eks.arn]
    }

    condition {
      test     = "StringEquals"
      variable = "${replace(aws_iam_openid_connect_provider.eks.url, "https://", "")}:aud"
      values   = ["sts.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "${replace(aws_iam_openid_connect_provider.eks.url, "https://", "")}:sub"
      values   = ["system:serviceaccount:default:devops-event-worker"]
    }
  }
}

resource "aws_iam_role" "event_worker" {
  name               = "${var.project_name}-${var.environment}-event-worker-role"
  assume_role_policy = data.aws_iam_policy_document.event_worker_irsa_trust.json
}

data "aws_iam_policy_document" "app_permissions" {

  statement {
    sid       = "PublishDevOpsHealthAlerts"
    effect    = "Allow"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.devops_agent_alerts.arn]
  }

  statement {
    sid    = "PersistDevOpsMonitorState"
    effect = "Allow"

    actions = [
      "dynamodb:GetItem",
      "dynamodb:PutItem"
    ]

    resources = [aws_dynamodb_table.devops_monitor_state.arn]
  }

  statement {
    sid    = "PersistDevOpsApprovalWorkflow"
    effect = "Allow"

    actions = [
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:UpdateItem"
    ]

    resources = [aws_dynamodb_table.devops_agent_approvals.arn]
  }

  statement {
    sid    = "ReadEC2Health"
    effect = "Allow"

    actions = [
      "ec2:DescribeInstances",
      "ec2:DescribeInstanceStatus"
    ]

    resources = ["*"]
  }

  statement {
    sid    = "ReadCloudWatchMetrics"
    effect = "Allow"

    actions = [
      "cloudwatch:GetMetricStatistics",
      "cloudwatch:GetMetricData",
      "cloudwatch:DescribeAlarms"
    ]

    resources = ["*"]
  }

  statement {
    sid    = "ReadApplicationLoadBalancerHealth"
    effect = "Allow"

    actions = [
      "elasticloadbalancing:DescribeLoadBalancers",
      "elasticloadbalancing:DescribeListeners",
      "elasticloadbalancing:DescribeTargetGroups",
      "elasticloadbalancing:DescribeTargetHealth",
      "elasticloadbalancing:DescribeTags"
    ]

    resources = ["*"]
  }

  statement {
    sid       = "ListRepositoryDocuments"
    effect    = "Allow"
    actions   = ["s3:ListBucket"]
    resources = ["arn:aws:s3:::${var.s3_documents_bucket}"]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["documents/github/*"]
    }
  }

  statement {
    sid    = "AccessRepositoryDocuments"
    effect = "Allow"

    actions = [
      "s3:GetObject",
      "s3:PutObject"
    ]

    resources = [
      "arn:aws:s3:::${var.s3_documents_bucket}/documents/github/*"
    ]
  }

  statement {
    sid     = "InvokeTitanEmbeddings"
    effect  = "Allow"
    actions = ["bedrock:InvokeModel"]

    resources = [
      "arn:aws:bedrock:${var.aws_region}::foundation-model/${var.bedrock_embedding_model_id}"
    ]
  }

  statement {
    sid       = "OpenSearchServerlessAPI"
    effect    = "Allow"
    actions   = ["aoss:APIAccessAll"]
    resources = [aws_opensearchserverless_collection.main.arn]
  }
}

resource "aws_sns_topic" "devops_agent_alerts" {
  name = "${var.project_name}-${var.environment}-devops-alerts"
}

resource "aws_dynamodb_table" "devops_monitor_state" {
  name         = "${var.project_name}-${var.environment}-devops-monitor-state"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "monitor_id"

  attribute {
    name = "monitor_id"
    type = "S"
  }
}

resource "aws_dynamodb_table" "devops_agent_approvals" {
  name         = "${var.project_name}-${var.environment}-devops-approvals"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "approval_id"

  attribute {
    name = "approval_id"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
}

resource "aws_dynamodb_table" "devops_alarm_event_dedup" {
  name         = "${var.project_name}-${var.environment}-devops-alarm-events"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "event_id"

  attribute {
    name = "event_id"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
}

resource "aws_sqs_queue" "devops_alarm_events_dlq" {
  name                      = "${var.project_name}-${var.environment}-devops-alarm-events-dlq"
  message_retention_seconds = 1209600
}

resource "aws_sqs_queue" "devops_alarm_events" {
  name                       = "${var.project_name}-${var.environment}-devops-alarm-events"
  visibility_timeout_seconds = 600
  message_retention_seconds  = 1209600

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.devops_alarm_events_dlq.arn
    maxReceiveCount     = 3
  })
}

resource "aws_cloudwatch_event_rule" "devops_alarm_state_change" {
  name        = "${var.project_name}-${var.environment}-devops-alarm-state-change"
  description = "Investigate CloudWatch alarms entering ALARM state"

  event_pattern = jsonencode({
    source        = ["aws.cloudwatch"]
    "detail-type" = ["CloudWatch Alarm State Change"]
    detail = {
      state = {
        value = ["ALARM"]
      }
    }
  })
}

resource "aws_cloudwatch_event_target" "devops_alarm_events" {
  rule      = aws_cloudwatch_event_rule.devops_alarm_state_change.name
  target_id = "devops-alarm-investigation-queue"
  arn       = aws_sqs_queue.devops_alarm_events.arn

  dead_letter_config {
    arn = aws_sqs_queue.devops_alarm_events_dlq.arn
  }

  retry_policy {
    maximum_event_age_in_seconds = 3600
    maximum_retry_attempts       = 24
  }
}

resource "aws_sqs_queue_policy" "devops_alarm_events" {
  queue_url = aws_sqs_queue.devops_alarm_events.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Principal = {
        Service = "events.amazonaws.com"
      }
      Action   = "sqs:SendMessage"
      Resource = aws_sqs_queue.devops_alarm_events.arn
      Condition = {
        ArnEquals = {
          "aws:SourceArn" = aws_cloudwatch_event_rule.devops_alarm_state_change.arn
        }
      }
    }]
  })
}

resource "aws_sqs_queue_policy" "devops_alarm_events_dlq" {
  queue_url = aws_sqs_queue.devops_alarm_events_dlq.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Principal = {
        Service = "events.amazonaws.com"
      }
      Action   = "sqs:SendMessage"
      Resource = aws_sqs_queue.devops_alarm_events_dlq.arn
      Condition = {
        ArnEquals = {
          "aws:SourceArn" = aws_cloudwatch_event_rule.devops_alarm_state_change.arn
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "app" {
  name   = "${var.project_name}-${var.environment}-api-permissions"
  role   = aws_iam_role.app.id
  policy = data.aws_iam_policy_document.app_permissions.json
}

data "aws_iam_policy_document" "event_worker_permissions" {
  statement {
    sid       = "PublishAlarmInvestigationReports"
    effect    = "Allow"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.devops_agent_alerts.arn]
  }

  statement {
    sid    = "ConsumeAlarmEvents"
    effect = "Allow"

    actions = [
      "sqs:ReceiveMessage",
      "sqs:DeleteMessage",
      "sqs:ChangeMessageVisibility",
      "sqs:GetQueueAttributes"
    ]

    resources = [aws_sqs_queue.devops_alarm_events.arn]
  }

  statement {
    sid    = "DeduplicateAlarmEvents"
    effect = "Allow"

    actions = [
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
      "dynamodb:DeleteItem"
    ]

    resources = [aws_dynamodb_table.devops_alarm_event_dedup.arn]
  }

  statement {
    sid    = "ReadIncidentInfrastructure"
    effect = "Allow"

    actions = [
      "ec2:DescribeInstances",
      "ec2:DescribeInstanceStatus",
      "cloudwatch:GetMetricStatistics",
      "cloudwatch:GetMetricData",
      "cloudwatch:DescribeAlarms",
      "elasticloadbalancing:DescribeLoadBalancers",
      "elasticloadbalancing:DescribeListeners",
      "elasticloadbalancing:DescribeTargetGroups",
      "elasticloadbalancing:DescribeTargetHealth",
      "elasticloadbalancing:DescribeTags"
    ]

    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "event_worker" {
  name   = "${var.project_name}-${var.environment}-event-worker-permissions"
  role   = aws_iam_role.event_worker.id
  policy = data.aws_iam_policy_document.event_worker_permissions.json
}

output "app_irsa_role_arn" {
  value = aws_iam_role.app.arn
}

output "devops_alerts_sns_topic_arn" {
  description = "SNS topic ARN for DevOps monitor notifications"
  value       = aws_sns_topic.devops_agent_alerts.arn
}

output "devops_monitor_state_table_name" {
  description = "DynamoDB table used to suppress repeated DevOps monitor alerts"
  value       = aws_dynamodb_table.devops_monitor_state.name
}

output "devops_agent_approval_table_name" {
  description = "DynamoDB table used for time-limited, human-approved remediation requests"
  value       = aws_dynamodb_table.devops_agent_approvals.name
}

output "devops_alarm_event_queue_url" {
  description = "SQS queue URL consumed by the DevOps alarm investigation worker"
  value       = aws_sqs_queue.devops_alarm_events.url
}

output "devops_alarm_event_dedup_table_name" {
  description = "DynamoDB table used to deduplicate alarm investigations"
  value       = aws_dynamodb_table.devops_alarm_event_dedup.name
}

output "devops_alarm_event_dlq_url" {
  description = "Dead-letter queue URL for alarm event delivery and processing failures"
  value       = aws_sqs_queue.devops_alarm_events_dlq.url
}

output "devops_event_worker_irsa_role_arn" {
  description = "IAM role ARN to annotate the Kubernetes alarm investigation worker ServiceAccount"
  value       = aws_iam_role.event_worker.arn
}
