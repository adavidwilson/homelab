output "lab_domain" {
  value = var.lab_domain
}

output "guest_ipv4" {
  value = {
    for name, guest in local.deploy_guests : name => guest.ipv4
  }
}

output "guest_roles" {
  value = {
    for name, guest in local.deploy_guests : name => guest.role
  }
}

output "management_guest" {
  value = "mgmt"
}
