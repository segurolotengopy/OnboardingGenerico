output "function_arns" {
  description = "Mapa de nombre logico a ARN de la funcion, tanto zip como contenedor."
  value = merge(
    { for k, v in aws_lambda_function.zip : k => v.arn },
    { for k, v in aws_lambda_function.identity_trigger : k => v.arn },
    { for k, v in aws_lambda_function.container : k => v.arn },
  )
}

output "function_names" {
  description = "Mapa de nombre logico a nombre completo de la funcion."
  value = merge(
    { for k, v in aws_lambda_function.zip : k => v.function_name },
    { for k, v in aws_lambda_function.identity_trigger : k => v.function_name },
    { for k, v in aws_lambda_function.container : k => v.function_name },
  )
}

output "function_invoke_arns" {
  description = "Mapa de nombre logico a invoke ARN. Es el valor que espera la integracion AWS_PROXY de API Gateway."
  value = merge(
    { for k, v in aws_lambda_function.zip : k => v.invoke_arn },
    { for k, v in aws_lambda_function.identity_trigger : k => v.invoke_arn },
    { for k, v in aws_lambda_function.container : k => v.invoke_arn },
  )
}

output "identity_trigger_function_arns" {
  description = "ARN de los disparadores de identidad. Salida aparte: `function_arns` depende del user pool y usarla desde el modulo de identidad crearia un ciclo."
  value       = { for k, v in aws_lambda_function.identity_trigger : k => v.arn }
}

output "execution_role_arns" {
  description = "Mapa de nombre logico a ARN del rol de ejecucion de la funcion."
  value       = { for k, v in aws_iam_role.execution : k => v.arn }
}

output "execution_role_names" {
  description = "Mapa de nombre logico a nombre del rol de ejecucion, para adjuntar politicas desde otros modulos."
  value       = { for k, v in aws_iam_role.execution : k => v.name }
}

output "ecr_repository_urls" {
  description = "Mapa de nombre logico a URL del repositorio de ECR. Es el destino del push del pipeline de construccion."
  value       = { for k, v in aws_ecr_repository.this : k => v.repository_url }
}

output "shared_layer_arn" {
  description = "ARN de la version de la capa compartida, o nulo si no se creo."
  value       = try(aws_lambda_layer_version.shared[0].arn, null)
}

output "log_group_names" {
  description = "Mapa de nombre logico a nombre del log group de la funcion."
  value       = { for k, v in aws_cloudwatch_log_group.functions : k => v.name }
}

output "signing_profile_name" {
  description = "Nombre del perfil de AWS Signer que firma los paquetes zip de Lambda. Es el valor para `start-signing-job`."
  value       = aws_signer_signing_profile.lambda.name
}

output "code_signing_config_arn" {
  description = "ARN de la configuracion de firma de codigo asociada a las funciones zip."
  value       = aws_lambda_code_signing_config.this.arn
}
