output "cluster_name" {
  value = module.eks.cluster_name
}

output "cluster_endpoint" {
  value = module.eks.cluster_endpoint
}

output "cluster_certificate_authority_data" {
  value = module.eks.cluster_certificate_authority_data
}

output "vpc_id" {
  value = module.vpc.vpc_id
}

output "artifacts_bucket" {
  value = aws_s3_bucket.artifacts.bucket
}

output "model_registry_bucket" {
  value = local.model_registry_bucket
}

output "gateway_db_endpoint" {
  value = aws_db_instance.gateway.address
}

output "gateway_db_master_secret_arn" {
  value = aws_db_instance.gateway.master_user_secret[0].secret_arn
}

output "microvm_asg_name" {
  value = var.microvm_enabled ? aws_autoscaling_group.microvm[0].name : null
}
