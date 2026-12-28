terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

variable "region" {
  type    = string
  default = "ap-south-1"
}

variable "account_id" {
  type = string
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]
}

data "aws_vpc" "default" {
  default = true
}

resource "aws_security_group" "worker" {
  name_prefix = "ml-cpu-"
  description = "Disposable inference worker without inbound access"
  vpc_id      = data.aws_vpc.default.id

  dynamic "egress" {
    for_each = [80, 443]
    content {
      protocol    = "tcp"
      from_port   = egress.value
      to_port     = egress.value
      cidr_blocks = ["0.0.0.0/0"]
    }
  }
  tags = { Project = "ml-inference-cpu" }
}

resource "aws_iam_role" "expiry" {
  name_prefix = "ml-cpu-expiry-"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = {
          "aws:SourceAccount" = var.account_id
          "aws:SourceArn"     = "arn:aws:scheduler:${var.region}:${var.account_id}:schedule-group/default"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "expiry" {
  role = aws_iam_role.expiry.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "ec2:TerminateInstances"
      Resource  = "arn:aws:ec2:${var.region}:${var.account_id}:instance/*"
      Condition = { StringEquals = { "ec2:ResourceTag/Project" = "ml-inference-cpu" } }
    }]
  })
}

output "worker" {
  value = {
    account_id = var.account_id
    region     = var.region
    group      = aws_security_group.worker.id
    role       = aws_iam_role.expiry.arn
  }
}
