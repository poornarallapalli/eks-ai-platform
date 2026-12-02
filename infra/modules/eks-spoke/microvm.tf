################################################################################
# microVM node pool: nodes that can run Kata Containers with Firecracker.
#
# Firecracker needs KVM. Inside EC2 that means either .metal instances or the newer
# NESTED VIRTUALIZATION on 8th-gen Intel types (C8i/M8i/R8i...), enabled at launch via
# CpuOptions.NestedVirtualization. EKS managed node groups ignore that launch-template
# setting and Karpenter can't set it yet, so this pool is a SELF-MANAGED Auto Scaling
# group with our own launch template, joined to EKS with an access entry.
#
# Every node, at boot:
#   1. refuses to continue unless /dev/kvm exists (nested virt really enabled)
#   2. builds the devmapper thin-pool Firecracker needs (images as block devices)
#   3. joins the cluster tainted + labelled so ONLY sandbox microVMs land here
################################################################################

locals {
  microvm_name = "${var.cluster_name}-microvm"
}

data "aws_ssm_parameter" "al2023_ami" {
  count = var.microvm_enabled ? 1 : 0
  name  = "/aws/service/eks/optimized-ami/${var.kubernetes_version}/amazon-linux-2023/x86_64/standard/recommended/image_id"
}

data "aws_iam_policy_document" "ec2_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "microvm_node" {
  count              = var.microvm_enabled ? 1 : 0
  name               = local.microvm_name
  assume_role_policy = data.aws_iam_policy_document.ec2_trust.json
  tags               = local.tags
}

resource "aws_iam_role_policy_attachment" "microvm_node" {
  for_each = var.microvm_enabled ? toset([
    "arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy",
    "arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy",
    "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly",
    "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore", # break-glass shell via SSM, no SSH
  ]) : toset([])
  role       = aws_iam_role.microvm_node[0].name
  policy_arn = each.value
}

resource "aws_iam_instance_profile" "microvm_node" {
  count = var.microvm_enabled ? 1 : 0
  name  = local.microvm_name
  role  = aws_iam_role.microvm_node[0].name
  tags  = local.tags
}

# Lets nodes with this role register with the cluster (replaces aws-auth)
resource "aws_eks_access_entry" "microvm_node" {
  count         = var.microvm_enabled ? 1 : 0
  cluster_name  = module.eks.cluster_name
  principal_arn = aws_iam_role.microvm_node[0].arn
  type          = "EC2_LINUX"
  tags          = local.tags
}

locals {
  microvm_nodeconfig = <<-EOT
    apiVersion: node.eks.aws/v1alpha1
    kind: NodeConfig
    spec:
      cluster:
        name: ${module.eks.cluster_name}
        apiServerEndpoint: ${module.eks.cluster_endpoint}
        certificateAuthority: ${module.eks.cluster_certificate_authority_data}
        cidr: ${module.eks.cluster_service_cidr}
      kubelet:
        config:
          podPidsLimit: 4096            # fork bombs stop at the pod boundary
          maxPods: 30
        flags:
          - --node-labels=workload=agent-sandbox,sandbox-runtime=kata,node.lab/pool=microvm
          - --register-with-taints=sandbox=microvm:NoSchedule
      containerd:
        config: |
          # Firecracker has no shared filesystem: images reach the guest as thin block devices
          [plugins.'io.containerd.snapshotter.v1.devmapper']
            pool_name = "devpool"
            root_path = "/var/lib/containerd/devmapper"
            base_image_size = "10GB"
            discard_blocks = true
  EOT

  microvm_boot_script = <<-EOT
    #!/bin/bash
    set -euo pipefail
    exec > >(tee -a /var/log/microvm-bootstrap.log) 2>&1

    # 1. KVM: nested virtualization must really be on, or this node is useless for microVMs
    modprobe kvm_intel 2>/dev/null || modprobe kvm_amd 2>/dev/null || true
    if [ ! -c /dev/kvm ]; then
      echo "FATAL: /dev/kvm missing - nested virtualization is not enabled on this instance"
      exit 1
    fi
    echo "KVM OK: $(ls -l /dev/kvm)"

    # 2. devmapper thin-pool for the Firecracker snapshotter (re-created identically on reboot)
    dnf install -y -q device-mapper lvm2 >/dev/null || true
    cat > /usr/local/sbin/devmapper-thinpool.sh <<'SCRIPT'
    #!/bin/bash
    set -euo pipefail
    DATA_DIR=/var/lib/containerd/devmapper
    POOL=devpool
    mkdir -p "$DATA_DIR"
    [ -f "$DATA_DIR/data" ] || truncate -s ${var.microvm_thinpool_gb}G "$DATA_DIR/data"
    [ -f "$DATA_DIR/meta" ] || truncate -s 4G "$DATA_DIR/meta"
    dmsetup status "$POOL" >/dev/null 2>&1 && exit 0
    DATA_DEV=$(losetup --find --show "$DATA_DIR/data")
    META_DEV=$(losetup --find --show "$DATA_DIR/meta")
    SECTORS=$(( $(blockdev --getsize64 "$DATA_DEV") / 512 ))
    dmsetup create "$POOL" --table "0 $SECTORS thin-pool $META_DEV $DATA_DEV 128 32768"
    echo "thin-pool $POOL ready"
    SCRIPT
    chmod 0755 /usr/local/sbin/devmapper-thinpool.sh
    cat > /etc/systemd/system/devmapper-thinpool.service <<'UNIT'
    [Unit]
    Description=devmapper thin-pool for containerd (Kata Firecracker)
    Before=containerd.service
    [Service]
    Type=oneshot
    RemainAfterExit=yes
    ExecStart=/usr/local/sbin/devmapper-thinpool.sh
    [Install]
    WantedBy=multi-user.target
    UNIT
    systemctl daemon-reload
    systemctl enable --now devmapper-thinpool.service
    # if containerd already started without the pool, restart it so devmapper loads
    if systemctl is-active -q containerd; then systemctl restart containerd; fi
    echo "microVM node bootstrap done"
  EOT
}

resource "aws_launch_template" "microvm" {
  count                  = var.microvm_enabled ? 1 : 0
  name                   = local.microvm_name
  image_id               = data.aws_ssm_parameter.al2023_ami[0].value
  instance_type          = var.microvm_instance_type
  vpc_security_group_ids = [module.eks.node_security_group_id]
  update_default_version = true

  iam_instance_profile {
    arn = aws_iam_instance_profile.microvm_node[0].arn
  }

  cpu_options {
    nested_virtualization = "enabled" # VT-x passed through by Nitro -> /dev/kvm in the instance
  }

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required" # IMDSv2 only
    http_put_response_hop_limit = 1          # containers/VMs can't reach IMDS (no node-role theft)
  }

  block_device_mappings {
    device_name = "/dev/xvda"
    ebs {
      volume_size           = var.microvm_root_volume_gb # OS + images + thin-pool backing files
      volume_type           = "gp3"
      encrypted             = true
      delete_on_termination = true
    }
  }

  # MIME multipart: part 1 = nodeadm NodeConfig (join + kubelet + containerd), part 2 = boot script
  user_data = base64encode(join("\n", [
    "MIME-Version: 1.0",
    "Content-Type: multipart/mixed; boundary=\"//\"",
    "",
    "--//",
    "Content-Type: application/node.eks.aws",
    "",
    local.microvm_nodeconfig,
    "--//",
    "Content-Type: text/x-shellscript; charset=\"us-ascii\"",
    "",
    local.microvm_boot_script,
    "--//--",
    "",
  ]))

  tag_specifications {
    resource_type = "instance"
    tags = merge(local.tags, {
      Name                                        = local.microvm_name
      "kubernetes.io/cluster/${var.cluster_name}" = "owned"
    })
  }
  tags = local.tags
}

resource "aws_autoscaling_group" "microvm" {
  count               = var.microvm_enabled ? 1 : 0
  name                = local.microvm_name
  vpc_zone_identifier = module.vpc.private_subnets
  min_size            = 0
  max_size            = var.microvm_max_size
  desired_capacity    = var.microvm_desired_size # 0 = pool off (no cost); scale by PR

  launch_template {
    id      = aws_launch_template.microvm[0].id
    version = aws_launch_template.microvm[0].latest_version
  }

  instance_refresh { # new AMI / boot script -> nodes replaced one at a time
    strategy = "Rolling"
    preferences {
      min_healthy_percentage = 50
    }
  }

  tag {
    key                 = "Name"
    value               = local.microvm_name
    propagate_at_launch = true
  }

  depends_on = [aws_eks_access_entry.microvm_node, aws_iam_role_policy_attachment.microvm_node]
}
