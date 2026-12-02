variable "cluster_name" {
  description = "EKS cluster name. Also the Karpenter node role name and discovery tag value."
  type        = string
}

variable "env" {
  description = "Environment name (dev, staging, prod). Tagged on everything."
  type        = string
}

variable "vpc_cidr" {
  description = "Must be unique per environment so VPCs can be connected later without overlap"
  type        = string
}

variable "kubernetes_version" {
  type    = string
  default = "1.35"
}

variable "karpenter_version" {
  description = "Karpenter Helm chart version (no leading v)"
  type        = string
  default     = "1.15.2"
}

variable "system_instance_types" {
  type    = list(string)
  default = ["m6i.large"]
}

variable "system_node_count" {
  type    = number
  default = 2
}

variable "tags" {
  type    = map(string)
  default = {}
}

variable "secrets_prefix" {
  description = "Secrets Manager name prefix this cluster's External Secrets may read (e.g. llm-lab/hf-token)"
  type        = string
  default     = "llm-lab/"
}

variable "model_registry_bucket" {
  description = "Shared model registry bucket (infra/shared). Empty = llm-lab-model-registry-<account id>"
  type        = string
  default     = ""
}

variable "model_ingest_enabled" {
  description = "Create the llm/model-ingest role (publish to the model registry). Only the environment that ingests models (dev)."
  type        = bool
  default     = false
}

variable "gateway_db_instance_class" {
  description = "RDS instance class for the LLM gateway database"
  type        = string
  default     = "db.t4g.micro"
}

variable "gateway_db_multi_az" {
  description = "Standby in a second AZ (production: true)"
  type        = bool
  default     = false
}

variable "gateway_db_deletion_protection" {
  description = "Protect the gateway DB from deletion and take a final snapshot (production: true)"
  type        = bool
  default     = false
}

variable "microvm_enabled" {
  description = "Create the microVM node pool (Kata + Firecracker via nested virtualization)"
  type        = bool
  default     = false
}

variable "microvm_instance_type" {
  description = "Must support nested virtualization (8th-gen Intel: c8i/m8i/r8i and flex variants)"
  type        = string
  default     = "m8i.xlarge" # 4 vCPU / 16 GiB -> ~6 small microVM sandboxes
}

variable "microvm_desired_size" {
  description = "Nodes in the microVM pool. 0 = off (no cost)"
  type        = number
  default     = 1
}

variable "microvm_max_size" {
  type    = number
  default = 3
}

variable "microvm_root_volume_gb" {
  type    = number
  default = 150
}

variable "microvm_thinpool_gb" {
  description = "Sparse backing file for the devmapper thin-pool (container images as block devices)"
  type        = number
  default     = 80
}
