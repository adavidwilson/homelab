variable "lab_domain" {
  description = "Delegated DNS zone for homelab services."
  type        = string
}

variable "test_profile" {
  description = "When true, only deploy the core acceptance-test guests."
  type        = bool
  default     = false
}

variable "guests" {
  description = "Guest catalog rendered from config/homelab.yaml."
  type = map(object({
    image   = string
    type    = string
    ipv4    = string
    cpu     = string
    memory  = string
    disk    = string
    role    = string
    deploy  = bool
    devices = any
  }))
}

variable "hermes_ssh_public_key" {
  description = "Per-install public key authorized for root SSH on the Hermes VM."
  type        = string
  default     = ""
}

variable "incus_config_dir" {
  description = "Directory containing the Incus client config/certificates used by the provider."
  type        = string
  default     = "/root/.config/incus"
}
