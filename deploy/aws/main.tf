# P3-08: private AWS Lambda receipt validator in the shared portfolio hub (Rule 20).
# Always Free use only: no API Gateway or function URL; invoked with `aws lambda invoke` by the
# owner's CLI identity. Logs kept 1 day. Synthetic fixtures only. State stays in ignored memory/.
# No reserved concurrency: this account's limit is 10, and AWS requires at least 10 unreserved, so
# reserving any would fail (checked 2026-12-05 with `aws lambda get-account-settings`). The
# function has no trigger, so only the owner's own invocations run it.
terraform {
  required_version = ">= 1.9"
  required_providers {
    aws     = { source = "hashicorp/aws", version = "~> 6.0" }
    archive = { source = "hashicorp/archive", version = "~> 2.7" }
  }
  backend "local" {
    path = "../../memory/aws-state/terraform.tfstate"
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = {
      Hub                 = var.hub_tag
      Project             = var.project
      application         = "${var.project}-receipt-validator"
      data_classification = "synthetic-public"
    }
  }
}

# The function ships exactly the core's own module (standard library only), so they cannot drift.
data "archive_file" "validator" {
  type        = "zip"
  source_file = "${path.module}/../../backend/praxis/receipt_check.py"
  output_path = "${path.module}/../../memory/aws-state/receipt-validator.zip"
}

data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "validator" {
  name               = "${var.project}-receipt-validator"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

resource "aws_cloudwatch_log_group" "validator" {
  name              = "/aws/lambda/${var.project}-receipt-validator"
  retention_in_days = var.log_retention_days
}

# Least privilege: write to this one log group only (Terraform creates the group itself).
data "aws_iam_policy_document" "logs" {
  statement {
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.validator.arn}:*"]
  }
}

resource "aws_iam_role_policy" "logs" {
  name   = "write-own-log-group"
  role   = aws_iam_role.validator.id
  policy = data.aws_iam_policy_document.logs.json
}

resource "aws_lambda_function" "validator" {
  function_name    = "${var.project}-receipt-validator"
  role             = aws_iam_role.validator.arn
  runtime          = var.runtime
  architectures    = [var.architecture]
  handler          = "receipt_check.handler"
  filename         = data.archive_file.validator.output_path
  source_code_hash = data.archive_file.validator.output_base64sha256
  memory_size      = var.memory_mb
  timeout          = var.timeout_seconds
  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.validator.name
  }
  depends_on = [aws_iam_role_policy.logs]
}

output "function_name" {
  value = aws_lambda_function.validator.function_name
}
output "package_sha256" {
  value = data.archive_file.validator.output_base64sha256
}
