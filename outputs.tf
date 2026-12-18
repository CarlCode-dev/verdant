output "public_ip" {
  value = aws_instance.verdant.public_ip
}

output "instance_id" {
  value = aws_instance.verdant.id
}

output "app_url" {
  description = "Public Incident API (NodePort 30080)."
  value       = "http://${aws_instance.verdant.public_ip}:30080"
}

output "bootstrap_log_command" {
  description = "Follow the first-boot install without SSH."
  value       = "aws ssm start-session --target ${aws_instance.verdant.id} --region ${var.aws_region}  # then: sudo tail -f /var/log/verdant-bootstrap.log"
}
