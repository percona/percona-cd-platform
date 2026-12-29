# Required inputs are at the top. Defaults below match the canonical
# ps3-shaped master: AL2023, java-17, jenkins 2.541.3, master on :8080
# only, 100GiB gp2 in the region's second AZ, SpotFleet with
# capacityOptimized, SQS termination wired in, external-dns owning DNS.
# Per-master quirks (psmdb subnets/naming, pmm Packer/ECR worker IAM,
# pxc plugin hook, etc.) are exposed as toggles rather than normalised
# during the CF -> TF flip; convergence is tracked separately.

# ----- Required -----

variable "hostname" {
  description = "Public FQDN, e.g. ps3.cd.percona.com. Drives JENKINS_HOST."
  type        = string
}

variable "short_name" {
  description = "Tag + IAM resource short name, e.g. jenkins-ps3."
  type        = string
}

variable "vpc_cidr" {
  description = "Master VPC CIDR. Must be unique vs the EKS VPC (10.220.0.0/16) and any already-peered master VPC."
  type        = string
}

variable "ami_id" {
  description = "Master EC2 AMI (caller resolves per-region)."
  type        = string
}

variable "spot_instance_types" {
  description = "Instance types for the SpotFleet Overrides. Only consulted when purchasing_option = \"spot\"; pass [] for on-demand masters."
  type        = list(string)
  default     = []
}

variable "master_profile" {
  description = "User-data profile selector. Only \"eks_observability\" is supported; the slot exists so future variants (in-cluster master, alternate observability path) can be gated cleanly."
  type        = string
  validation {
    condition     = contains(["eks_observability"], var.master_profile)
    error_message = "master_profile must be \"eks_observability\"."
  }
}

variable "master_key_name" {
  description = "Existing EC2 key pair for the master. An environment fact. Callers pass it explicitly (no default in a public module)."
  type        = string
}

# ----- Optional with sensible defaults -----

variable "az_index" {
  description = "AZ index for the master subnet + EBS. CF used 1 (B); keep at 1 unless pinned elsewhere."
  type        = number
  default     = 1
}

variable "ebs_size" {
  description = "JENKINS_HOME data volume size (GiB)."
  type        = number
  default     = 100
}

variable "ebs_type" {
  description = "EBS volume type. Defaults to gp3 (3000 IOPS / 125 MB/s baseline, online modify from gp2 supported)."
  type        = string
  default     = "gp3"
}

variable "spot_price" {
  description = "Max spot bid (USD/hr)."
  type        = string
  default     = "0.15"
}

variable "allocation_strategy" {
  description = "SpotFleet strategy. capacityOptimized everywhere except pmm (lowestPrice)."
  type        = string
  default     = "capacityOptimized"
}

variable "cache_bucket_name" {
  description = "Worker build cache S3 bucket. null disables the worker S3 IAM policy (pxb/rel/cloud)."
  type        = string
  default     = null
}

variable "extra_master_managed_policies" {
  description = "Extra AWS managed policy ARNs for the master role. SSM Managed Instance Core is baseline; this var is for additions."
  type        = list(string)
  default     = []
}

variable "extra_worker_managed_policies" {
  description = "Extra AWS managed policy ARNs for the worker role. The CFN-era live roles carried CloudWatchAgentServerPolicy (cloud, psmdb) and AmazonSSMManagedInstanceCore (pmm) attached out-of-band; the CFN template never listed them, so the cutover recreation dropped them."
  type        = list(string)
  default     = []
}

variable "worker_ami_builder" {
  description = "Grant the worker role the Packer amazon-ebs lifecycle (temp instance, keypair, image, snapshot, volume, region validation). pmm's nightly and release-candidate AMI jobs run Packer on workers with instance-profile credentials only; the grant lived on the CFN-era live role out-of-band."
  type        = bool
  default     = false
}

variable "worker_ecr_read" {
  description = "Grant the worker role private-ECR read plus public-ECR auth token (authenticated pulls lift rate limits). Restores the CFN-era out-of-band grants: pmm Dagger engine pulls, cloud OpenShift image access."
  type        = bool
  default     = false
}

variable "worker_bedrock_invoke" {
  description = "Grant the worker role Amazon Bedrock invoke on Anthropic models (foundation models and cross-region inference profiles), plus inference-profile reads for Claude Code. Every job on the master's EC2 workers inherits it, so pair it with a Bedrock spend alert."
  type        = bool
  default     = false
}

variable "worker_ci_insights_read" {
  description = "Grant the worker role read-only Auto Scaling group and scaling-activity describes, so CI report jobs can show fleet launches, spot interruptions and capacity failures. Every job on the master's EC2 workers inherits it."
  type        = bool
  default     = false
}

variable "extra_master_inline_policies" {
  description = "Extra inline policies for the master role. Each entry is { name, json }."
  type = list(object({
    name = string
    json = string
  }))
  default = []
}

variable "extra_http_ingress" {
  description = "Extra HTTP SG ingress. Each entry is { port, cidr }. ps3 uses [{8080, EKS-CIDR}]."
  type = list(object({
    port = number
    cidr = string
  }))
  default = []
}

variable "ssh_allowed_cidrs" {
  description = "Source CIDRs allowed on :22. No committed baseline: the fleet allowlist lives in SSM (/<cluster>/allowlist/master-ssh, ADR 0036) and every master-*.tf passes the resolved list. Empty means no :22 ingress."
  type        = list(string)
  default     = []
}

variable "create_eip" {
  description = "Create a stable EIP. Only pxc keeps true (test-chaos-vm inbound JNLP pins to its EIP); the rest of the fleet is EIP-less, with the subnet auto-assigning a dynamic public IPv4 and user-data skipping associate-address."
  type        = bool
  default     = false
}

variable "jenkins_package_version" {
  description = "Jenkins yum package version."
  type        = string
  default     = "2.541.3"
}

variable "java_package" {
  description = "Controller JVM yum package. Jenkins LTS 2.555.1 and later require Java 21 or 25 (java-21-amazon-corretto-headless); older cores run the default Java 17."
  type        = string
  default     = "java-17-amazon-corretto"
}

variable "java_releasever" {
  description = "Amazon Linux release whose repository the controller JVM is upgraded from, after the install from the image's own release. The default is the first release with the Corretto builds that fix CVE-2026-114938. Empty skips the upgrade."
  type        = string
  default     = "2023.12.20261117"
}

variable "jenkins_home_dirname" {
  description = "Directory name under /mnt used as JENKINS_HOME. Defaults to hostname. Set to the SOURCE master's hostname when booting from a snapshot-restored data volume, so the restored tree is adopted in place without a rename. The observability master label stays this module's hostname either way."
  type        = string
  default     = null
}

variable "base_packages" {
  description = "Baseline packages yum-installed on every master. Defaults restore diagnostic/operator tools standard AL2023 bundles but the minimal AMI omits (dig, vim, etc.). Set [] to install none."
  type        = list(string)
  default = [
    "bind-utils",
    "vim-enhanced",
    "htop",
    "tcpdump",
    "traceroute",
    "lsof",
    "unzip",
    "bzip2",
  ]
  validation {
    condition     = alltrue([for p in var.base_packages : can(regex("^[a-zA-Z0-9._+-]+$", p))])
    error_message = "Each base_packages entry must be a bare rpm name (yum token) with no spaces, empty strings, or shell metacharacters, since they interpolate into the boot script."
  }
}

variable "create_termination_queue" {
  description = "Create SQS + EventBridge spot-interruption queue. All masters keep the default; spot-era defence-in-depth retained while the fleet runs on-demand."
  type        = bool
  default     = true
}

variable "worker_role_legacy_naming" {
  description = "Use legacy JSlave* names. Only psmdb."
  type        = bool
  default     = false
}

variable "extra_subnet_a" {
  description = "Create an extra subnet in AZ index 0 for masters that need a third worker AZ."
  type        = bool
  default     = false
}

variable "secondary_vpc_cidr" {
  description = "Optional secondary VPC CIDR block association. Only pg: the CFN stack grew 10.145.0.0/21 when the original /24 worker subnets ran out of IPs (PKG-1246). null skips."
  type        = string
  default     = null
}

variable "extra_worker_subnets" {
  description = "Extra worker subnets outside the primary cidrsubnet() math, keyed by a stable name (pg: b2/c2, the /22 pair inside secondary_vpc_cidr where every classic EC2 worker and QA molecule VM launches). az_index indexes the region AZ list like var.az_index. Empty for every master except pg."
  type = map(object({
    az_index = number
    cidr     = string
  }))
  default = {}
}

variable "create_worker_user" {
  description = "Create an IAM User (CFN-era JWorkerUser). Vestigial and fail-closed unimplemented in main.tf; the pmm user was deleted keyless at cutover and job-level grants live on the worker role (worker_ami_builder / worker_ecr_read / extra_worker_managed_policies). No master sets it."
  type        = bool
  default     = false
}

variable "plugin_install_hook" {
  description = "Optional plugins.groovy URL fetched into init.groovy.d at boot. Unused by every master (psmdb ships plugins.groovy through init_groovy_files instead). null skips."
  type        = string
  default     = null
}

variable "init_groovy_hooks" {
  description = "init.groovy.d files fetched at boot, as a map of filename => pinned raw URL. Makes the master's wiring declarative and self-heals a fresh-volume rebuild (closes the bootstrap gap where only the carried-forward EBS held the files). `jenkins iac deploy` stays the no-restart hot-reload path for live edits between boots. Pin refs to commits/tags, never floating branches, so a boot cannot pull unreviewed HEAD. Empty skips. Kept for masters not yet moved to `init_groovy_files`."
  type        = map(string)
  default     = {}
}

variable "init_groovy_files" {
  description = "init.groovy.d files delivered via a module-created, per-master regional S3 bucket, as a map of filename => FILE CONTENT (the root passes file(...)). Supersedes init_groovy_hooks for masters where the repo is the source of truth: Terraform creates `<short_name>-init-config` (private, versioned), uploads each file as an s3 object keyed `init.groovy.d/<filename>`, grants the master role s3:GetObject + s3:ListBucket on it, and the boot path `aws s3 cp`s each file into /mnt/$JENKINS_HOST/init.groovy.d/. The upload runs with Terraform's AWS creds, not the master's. Co-located in the master's region so it transits the existing S3 gateway VPC endpoint (no NAT egress). A failed fetch warns but never blocks boot. `jenkins iac deploy` stays the no-restart hot-reload path for live edits between boots. Empty skips."
  type        = map(string)
  default     = {}
}

variable "init_groovy_template_files" {
  description = "init.groovy.d files rendered with templatefile() before upload, as a map of filename => .tftpl path. Template variables: subnet_by_az_name (AZ name => subnet id, from this module's subnets), vpc_id, and worker_instance_profile_arn (this module's worker instance profile, so no template carries an account-id literal). Lets netMap subnet IDs in cloud.groovy come from state instead of hand-edited literals, so a VPC or subnet replacement re-renders the S3 object in the same apply. Rendered entries merge OVER init_groovy_files on filename collision. Escape literal Groovy GStrings as $${...} in the template. Empty skips."
  type        = map(string)
  default     = {}
}

variable "engineer_roster" {
  description = "Fleet SSH engineer roster consumed on the master by the engineer-keys SSM association (docs/adr/0046). parameter_name and parameter_region locate the SSM String parameter holding {\"schema\":1,\"engineers\":[...]}. The association fetches the reviewed sync script from the init-config bucket, verifies its sha256, and runs it on sync_schedule, so a roster write reaches the running master without a rebuild. Terraform never reads the value. Null disables. On-demand masters with init.groovy.d S3 delivery only."
  type = object({
    parameter_name   = string
    parameter_region = string
    sync_schedule    = optional(string, "rate(30 minutes)")
  })
  default = null

  validation {
    condition     = var.engineer_roster == null || var.purchasing_option == "on-demand"
    error_message = "engineer_roster needs an on-demand master. The association targets one instance id, which a SpotFleet master does not have, so a spot master would silently get no engineer keys."
  }
}

variable "init_groovy_sync_schedule" {
  description = "SSM schedule expression (e.g. rate(30 minutes)). When set and init.groovy.d S3 delivery is active, an SSM State Manager association periodically syncs the init-config bucket into /mnt/<hostname>/init.groovy.d on the master, so post-boot S3 changes (e.g. a re-rendered netMap) reach the EBS copy without an instance replacement and a JVM restart always loads current canonical. Additive sync, no deletes. Null disables."
  type        = string
  default     = null
}

variable "tags" {
  description = "Per-master tag overrides. The module-set keys (Name, iit-billing-tag, team) win over this map."
  type        = map(string)
  default     = {}
}

variable "team" {
  description = "Owning product team, recorded in the `team` tag on every resource this module creates and every instance/volume it spawns at runtime. Per-master values are validated by scripts/check_conventions.py against its instance map; cloud tags team=cloud-cd to stay outside the cloud team's orphan-cleanup lambdas (docs/runbooks/cleanup-reapers.md)."
  type        = string
  default     = "platform"
}

variable "purchasing_option" {
  description = "Master purchasing model. \"spot\" uses the SpotFleet path (default; preserves ps3 behaviour). \"on-demand\" provisions a single aws_instance and skips the SpotFleet path, for masters where reclaim-immunity justifies the cost premium (ps80 first)."
  type        = string
  default     = "spot"
  validation {
    condition     = contains(["spot", "on-demand"], var.purchasing_option)
    error_message = "purchasing_option must be \"spot\" or \"on-demand\"."
  }
}

variable "on_demand_instance_type" {
  description = "Instance type for the on-demand master. Only consulted when purchasing_option = \"on-demand\". Default sized for the observed master CPU footprint (p95 < 2% on 4 vCPU)."
  type        = string
  default     = "c7i-flex.large"
}

variable "jvm_memory_opts" {
  description = "Memory, stack, and GC arguments for the Jenkins JVM, spliced into JAVA_OPTS in the eks_observability systemd override. The base flags and the load-bearing durabletask/hetzner.rehydrate flags are fixed in the template around it and are not overridable here. The heap is a share of host memory. The default of 50 percent fits an 8 GiB master, where the rest covers off-heap memory, Alloy and the OS and there is no swap. A 16 GiB master has room for 60."
  type        = string
  default     = "-XX:MaxRAMPercentage=50 -XX:InitialRAMPercentage=20 -Xss4m -XX:+UseG1GC"

  validation {
    condition     = can(regex("-Xmx", var.jvm_memory_opts)) != can(regex("-XX:MaxRAMPercentage=", var.jvm_memory_opts))
    error_message = "jvm_memory_opts must set exactly one heap ceiling, either -Xmx or -XX:MaxRAMPercentage."
  }
  validation {
    condition     = !can(regex("hetzner\\.rehydrate|durabletask", var.jvm_memory_opts))
    error_message = "jvm_memory_opts is the memory/GC knob only. The durabletask and hetzner.rehydrate flags are fleet-invariant and fixed in the template. Do not set them here."
  }
}

variable "jvm_extra_opts" {
  description = "Extra -D system properties for the Jenkins JVM, spliced into JAVA_OPTS after jvm_memory_opts in the eks_observability systemd override. For plugin and core settings that must survive a rebuild, e.g. the JUnit history lookup depth on psmdb. Memory flags stay in jvm_memory_opts and the durabletask/hetzner.rehydrate flags stay fixed in the template."
  type        = string
  default     = ""

  validation {
    condition     = !can(regex("-Xm[sx]|-Xss|RAMPercentage", var.jvm_extra_opts))
    error_message = "jvm_extra_opts takes -D properties only. Heap and stack sizes belong in jvm_memory_opts."
  }
  validation {
    condition     = !can(regex("hetzner\\.rehydrate|durabletask", var.jvm_extra_opts))
    error_message = "The durabletask and hetzner.rehydrate flags are fleet-invariant and fixed in the template. Do not set them here."
  }
}

variable "hetzner_plugin" {
  description = "Whether the master runs the Hetzner Cloud plugin. false renders HETZNER_PLUGIN=false into the user-data call of install-master-observability.sh, so the master-side Alloy does not scrape /hetzner-prometheus, which answers 403 without the plugin. true leaves the user-data unchanged."
  type        = bool
  default     = true
}

variable "launch_template_name" {
  description = "Override the master launch template name. null derives `<SHORT>MasterTemplate` (preserves ps3). Set a distinct value where a same-named CFN launch template must coexist during a CFN->TF cutover (ps80's CFN JMasterTemplate is literally `PS80MasterTemplate`)."
  type        = string
  default     = null
}

variable "root_volume_size" {
  description = "Root EBS volume size in GiB. The al2023-minimal AMI defaults to 2 GiB, which fills during bootstrap (OS + java + jenkins + dnf cache) and breaks the observability install. JENKINS_HOME lives on the separate data volume, so this covers OS + packages + logs only."
  type        = number
  default     = 50
}
