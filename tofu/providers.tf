provider "incus" {
  # The management guest has its per-install client certificate and the host
  # server certificate configured under /root/.config/incus. TLS client
  # authentication is used for every provider request.
  config_dir     = var.incus_config_dir
  default_remote = "atlas"
}
