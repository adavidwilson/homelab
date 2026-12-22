locals {
  deploy_guests = {
    for name, guest in var.guests : name => guest
    if guest.deploy
  }

  hermes_cloud_init = var.hermes_ssh_public_key == "" ? "" : <<-EOF
    #cloud-config
    users:
      - name: root
        ssh_authorized_keys:
          - ${var.hermes_ssh_public_key}
    disable_root: false
    ssh_pwauth: false
  EOF
}

resource "incus_network" "homelab" {
  name        = "homelab0"
  type        = "bridge"
  description = "Private homelab guest network"
  config = {
    "ipv4.address" = "10.10.0.1/24"
    "ipv4.nat"     = "true"
    "ipv6.address" = "none"
  }
  lifecycle {
    prevent_destroy = true
  }
}

resource "incus_profile" "homelab" {
  name        = "homelab"
  description = "Managed profile for homelab guests (isolation defaults)"
  config = {
    "security.nesting" = "false"
  }
  lifecycle {
    prevent_destroy = true
  }
}

resource "incus_instance" "guest" {
  for_each = local.deploy_guests

  name     = each.key
  image    = each.value.image
  type     = each.value.type
  profiles = ["default", incus_profile.homelab.name]

  config = merge(
    {
      "limits.cpu"         = each.value.cpu
      "limits.memory"      = each.value.memory
      "boot.autostart"     = "true"
      "user.homelab.role"  = each.value.role
      "user.homelab.owner" = "opentofu"
    },
    each.value.type == "virtual-machine" ? { "security.secureboot" = "false" } : {},
    each.value.role == "hermes" && local.hermes_cloud_init != "" ? { "cloud-init.user-data" = local.hermes_cloud_init } : {}
  )

  device {
    name = "eth0"
    type = "nic"
    properties = {
      network        = incus_network.homelab.name
      name           = "eth0"
      "ipv4.address" = each.value.ipv4
    }
  }

  device {
    name = "root"
    type = "disk"
    properties = {
      path = "/"
      pool = "local"
      size = each.value.disk
    }
  }

  dynamic "device" {
    for_each = each.value.devices
    content {
      name       = device.key
      type       = device.value["type"]
      properties = device.value["properties"]
    }
  }

  dynamic "device" {
    for_each = each.value.type == "virtual-machine" ? {
      cloudinit = {
        type = "disk"
        properties = {
          source = "cloud-init:config"
        }
      }
    } : {}
    content {
      name       = "cloud-init"
      type       = device.value["type"]
      properties = device.value["properties"]
    }
  }

  lifecycle {
    prevent_destroy = true
  }
}
