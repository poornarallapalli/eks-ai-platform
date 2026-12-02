################################################################################
# LLM gateway (LiteLLM) state store: Amazon RDS for PostgreSQL, per environment.
#
#  - No application password: LiteLLM authenticates with RDS IAM tokens via its
#    Pod Identity role (llm-gateway/litellm) -> nothing to rotate or leak.
#  - The master password is generated and rotated by RDS itself (Secrets Manager),
#    and is only read by the one-time DB bootstrap Job (creates the IAM-auth role).
#  - Private subnets only, reachable only from the cluster's nodes/pods, TLS enforced.
#
# Rate-limit counters live in Valkey in the cluster (ephemeral by design);
# keys, tenants, budgets and spend history live here.
################################################################################

locals {
  gateway_db_identifier = "${var.cluster_name}-litellm"
  gateway_db_user       = "litellm"
}

resource "aws_db_subnet_group" "gateway" {
  name       = local.gateway_db_identifier
  subnet_ids = module.vpc.private_subnets
  tags       = local.tags
}

resource "aws_security_group" "gateway_db" {
  name        = local.gateway_db_identifier
  description = "PostgreSQL for the LLM gateway: only from cluster nodes/pods"
  vpc_id      = module.vpc.vpc_id
  tags        = local.tags
}

resource "aws_vpc_security_group_ingress_rule" "gateway_db_from_nodes" {
  security_group_id            = aws_security_group.gateway_db.id
  referenced_security_group_id = module.eks.node_security_group_id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  description                  = "Pods on cluster nodes (VPC CNI: pods use the node security group)"
}

resource "aws_db_parameter_group" "gateway" {
  name   = local.gateway_db_identifier
  family = "postgres17"
  parameter {
    name  = "rds.force_ssl"
    value = "1" # reject unencrypted connections
  }
  tags = local.tags
}

resource "aws_db_instance" "gateway" {
  identifier     = local.gateway_db_identifier
  engine         = "postgres"
  engine_version = "17"
  instance_class = var.gateway_db_instance_class

  allocated_storage     = 20
  max_allocated_storage = 100
  storage_type          = "gp3"
  storage_encrypted     = true

  db_name                             = "postgres" # app database is created by the bootstrap Job
  username                            = "platform_admin"
  manage_master_user_password         = true # RDS generates + rotates it in Secrets Manager
  iam_database_authentication_enabled = true

  db_subnet_group_name   = aws_db_subnet_group.gateway.name
  vpc_security_group_ids = [aws_security_group.gateway_db.id]
  parameter_group_name   = aws_db_parameter_group.gateway.name
  publicly_accessible    = false
  multi_az               = var.gateway_db_multi_az

  backup_retention_period    = 7
  auto_minor_version_upgrade = true
  copy_tags_to_snapshot      = true
  deletion_protection        = var.gateway_db_deletion_protection
  skip_final_snapshot        = !var.gateway_db_deletion_protection
  final_snapshot_identifier  = var.gateway_db_deletion_protection ? "${local.gateway_db_identifier}-final" : null
  apply_immediately          = true

  tags = local.tags
}

# LiteLLM's identity: connect to the DB as the IAM-auth user "litellm". Nothing else.
resource "aws_iam_role" "litellm" {
  name               = "${var.cluster_name}-litellm"
  assume_role_policy = data.aws_iam_policy_document.pod_identity_trust.json
  tags               = local.tags
}

resource "aws_iam_role_policy" "litellm_db_connect" {
  name = "rds-iam-connect"
  role = aws_iam_role.litellm.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["rds-db:connect"]
      Resource = "arn:aws:rds-db:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:dbuser:${aws_db_instance.gateway.resource_id}/${local.gateway_db_user}"
    }]
  })
}

resource "aws_eks_pod_identity_association" "litellm" {
  cluster_name    = module.eks.cluster_name
  namespace       = "llm-gateway"
  service_account = "litellm"
  role_arn        = aws_iam_role.litellm.arn
}

# External Secrets may read THIS instance's RDS-managed master secret (for the bootstrap Job only).
resource "aws_iam_role_policy" "external_secrets_gateway_db_master" {
  name = "rds-master-secret-read"
  role = aws_iam_role.external_secrets.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
      Resource = aws_db_instance.gateway.master_user_secret[0].secret_arn
    }]
  })
}
