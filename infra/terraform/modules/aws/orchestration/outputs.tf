output "parent_state_machine_arn" {
  description = "ARN de la maquina de estado Standard que orquesta la saga de onboarding."
  value       = aws_sfn_state_machine.parent.arn
}

output "parent_state_machine_name" {
  description = "Nombre de la maquina de estado padre."
  value       = aws_sfn_state_machine.parent.name
}

output "ocr_express_state_machine_arn" {
  description = "ARN de la maquina de estado Express de extraccion documental."
  value       = aws_sfn_state_machine.ocr_express.arn
}

output "biometrics_express_state_machine_arn" {
  description = "ARN de la maquina de estado Express de biometria."
  value       = aws_sfn_state_machine.biometrics_express.arn
}

output "log_group_names" {
  description = "Nombres de los log groups de las tres maquinas de estado."
  value = {
    parent     = aws_cloudwatch_log_group.parent.name
    ocr        = aws_cloudwatch_log_group.ocr_express.name
    biometrics = aws_cloudwatch_log_group.biometrics_express.name
  }
}
