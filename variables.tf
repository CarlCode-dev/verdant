variable "aws_region" {
  description = "AWS region to deploy into."
  type        = string
  default     = "us-east-1"
}

variable "admin_cidr" {
  description = "Your public IP as a /32 (e.g. 203.0.113.7/32). Only this range can reach SSH (22) and the k3s API (6443)."
  type        = string

  validation {
    condition     = can(cidrhost(var.admin_cidr, 0)) && var.admin_cidr != "0.0.0.0/0"
    error_message = "admin_cidr must be a valid CIDR (normally your IP/32) and must not be 0.0.0.0/0."
  }
}

variable "instance_type" {
  description = "EC2 instance type. t3.small (2 GB) is the smallest that fits k3s + app + monitoring."
  type        = string
  default     = "t3.small"
}

variable "key_name" {
  description = "Name of an existing EC2 key pair for SSH."
  type        = string
  default     = "verdant-key"
}

variable "root_volume_size" {
  description = "Root EBS volume size in GiB (gp3, encrypted). 20 GiB fits container images plus 2 days of metrics."
  type        = number
  default     = 20
}

variable "github_repository" {
  description = "owner/name of the GitHub repo. The node downloads manifests from it on boot, and CI deploys from it."
  type        = string
  default     = "CarlCode-dev/verdant"
}

variable "git_ref" {
  description = "Branch, tag or commit the node deploys on first boot."
  type        = string
  default     = "main"
}

variable "app_image_tag" {
  description = "Image tag to deploy on first boot. Empty = the commit SHA git_ref points to (the tag CI pushed for it)."
  type        = string
  default     = ""
}

variable "k3s_version" {
  description = "Pinned k3s release, so a rebuild gets the same Kubernetes version."
  type        = string
  default     = "v1.37.3+k3s1"
}

variable "enable_github_deploy_role" {
  description = "Create an IAM role GitHub Actions can assume through OIDC to deploy over SSM (no long-lived AWS keys)."
  type        = bool
  default     = true
}

variable "create_github_oidc_provider" {
  description = "Create the GitHub OIDC identity provider. Set false if the account already has one for token.actions.githubusercontent.com."
  type        = bool
  default     = true
}
