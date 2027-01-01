# Modulo `aws/api`

## Que crea

- **API REST** `og-{env}-api` con endpoint regional.
- **Lambda Authorizer** de tipo `REQUEST` sobre la cabecera `Authorization`, con TTL de cache
  parametrizable.
- **Las rutas de `api/openapi.yaml`**, todas con `AWS_PROXY` hacia `api_sessions`: `POST /sessions`,
  `POST /sessions/{sessionId}/{artifacts,liveness,selfie,decision,uploads}`, `POST /reviews:next` y
  `POST /reviews:resolve`, con autorizador y clave de API; `GET /healthz` sin ninguno de los dos. La
  etapa se llama `v1`, asi que la ruta publica es `/v1/sessions`.
- **Etapa** con logs de acceso en formato JSON que incluyen `tenant_id`, y `method_settings` con
  throttling.
- **Un plan de uso y una clave de API por tenant**, con cuota y throttling por tier.
- **WAFv2 opcional** con las reglas administradas de AWS
  `AWSManagedRulesCommonRuleSet` y `AWSManagedRulesKnownBadInputsRuleSet`, y limite de tasa por IP.

## Como se usa

```hcl
module "api" {
  source = "../../modules/aws/api"
  env    = var.env

  authorizer_function_arn = module.compute.function_arns["authorizer"]
  api_function_arn        = module.compute.function_arns["api"]
  api_function_invoke_arn = module.compute.function_invoke_arns["api"]


  tenant_usage_plans = {
    "acme"   = { tier = "premium",  rate_limit = 100, burst_limit = 200, quota_limit = 500000 }
    "globex" = { tier = "standard", rate_limit = 20,  burst_limit = 40 }
  }

  enable_waf = true
}
```

## Advertencias

- 🔴 **El tenant jamas se toma del cuerpo de la peticion.** Sale del contexto del autorizador
  (`tenant_id`). La validacion del cuerpo la hace la aplicacion.
- **La cache del autorizador esta apagada** (TTL 0): la revocacion rige en la peticion siguiente, a
  cambio de una invocacion del autorizador por peticion.
- **Mantenga el autorizador delgado.** GCP API Gateway solo admite autenticacion declarativa (claves de
  API, JWT contra emisores configurados, cuentas de servicio); **no ejecuta codigo arbitrario por
  peticion**. Si la logica de autorizacion se cablea en este Lambda, no habra adaptador equivalente en
  GCP. La logica pertenece al nucleo; este autorizador solo la invoca.
- **`data_trace_enabled` y `sampled_requests_enabled` estan apagados a proposito**: volcarian cuerpos de
  peticion con PII a CloudWatch y a los registros de muestra del WAF.
- **Las imagenes no pasan por el gateway.** El cliente pide una URL prefirmada de S3 y sube
  directamente. Ademas de evitar el limite de payload, saca los binarios del camino critico.
- **Las claves de API no son autenticacion.** Sirven para medir y limitar por tenant; la identidad la
  aporta el token validado por el autorizador. No las trate como secreto de seguridad.
- **`aws_api_gateway_deployment` necesita el `triggers` con hash de la definicion.** Sin el, un cambio
  de integracion se aplica al recurso pero no llega a la etapa desplegada, y la API sigue sirviendo la
  version anterior sin ningun error visible.
- El limite de burst de una etapa y el de un plan de uso se aplican **ambos**: el mas restrictivo gana.
