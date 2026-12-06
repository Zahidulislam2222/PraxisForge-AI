variable "region" {
  type        = string
  description = "Hub region holding the portfolio-hub resource group."
  validation {
    condition     = can(regex("^[a-z]{2}-[a-z]+-[0-9]$", var.region))
    error_message = "region must be an AWS region name such as us-east-1."
  }
}
variable "hub_tag" {
  type = string
  validation {
    condition     = var.hub_tag == "portfolio-hub"
    error_message = "Every member of the shared hub carries Hub=portfolio-hub (Rule 20)."
  }
}
variable "project" {
  type = string
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,30}$", var.project))
    error_message = "project must be a lowercase slug (it prefixes every resource name)."
  }
}
variable "runtime" {
  type = string
  validation {
    condition     = can(regex("^python3\\.[0-9]+$", var.runtime))
    error_message = "runtime must be a Python Lambda runtime: the handler is standard-library Python."
  }
}
variable "architecture" {
  type = string
  validation {
    condition     = contains(["arm64", "x86_64"], var.architecture)
    error_message = "architecture must be arm64 or x86_64."
  }
}
variable "memory_mb" {
  type = number
  validation {
    condition     = var.memory_mb >= 128 && var.memory_mb <= 256
    error_message = "memory_mb stays between 128 and 256 to remain far inside the Always Free compute allowance."
  }
}
variable "timeout_seconds" {
  type = number
  validation {
    condition     = var.timeout_seconds >= 1 && var.timeout_seconds <= 10
    error_message = "timeout_seconds stays between 1 and 10: the check is deterministic and fast."
  }
}
variable "log_retention_days" {
  type = number
  validation {
    condition     = contains([1, 3, 5, 7], var.log_retention_days)
    error_message = "log_retention_days must be a short CloudWatch retention value (1, 3, 5 or 7)."
  }
}
