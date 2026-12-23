# ADR-0018 — Firma de código en las funciones Lambda zip, con excepción escrita para las imágenes de contenedor

| Campo | Valor |
|---|---|
| Estado | Aceptada |
| Fecha | 2026-12-22 |
| Decisores | Titular del proyecto (decisión del 2026-12-22, por botón), con Arquitectura de plataforma |
| Documentos relacionados | [16 — Guía de despliegue en AWS](../16-guia-de-despliegue-aws.md) · `infra/terraform/modules/aws/compute/` · issue #14 |

## Contexto

Checkov marcaba `CKV_AWS_272` (firma de código de Lambda) en las dos familias de funciones del módulo `aws/compute`: las empaquetadas como zip y las de imagen de contenedor. El hallazgo era real y quedó abierto en el issue #14.

Hechos tomados de la documentación oficial (consultada el 2026-12-22):

- La configuración de firma de código de Lambda verifica que todo despliegue nuevo esté firmado por un perfil de confianza de AWS Signer. La validación ocurre al desplegar, así que no afecta la ejecución ([guía de Lambda](https://docs.aws.amazon.com/lambda/latest/dg/configuration-codesigning.html)).
- La política `untrusted_artifact_on_deployment` admite `Warn` (valor por defecto de Lambda: permite y deja registro) y `Enforce` (rechaza el despliegue).
- Aplica a funciones en paquete `.zip`. Con imagen de contenedor, asociar una configuración de firma es un error de la API. Cuando una función con configuración de firma usa capas, todas deben estar firmadas por un perfil permitido.
- La configuración solo bloquea despliegues nuevos: si se añade a una función con código sin firma, ese código sigue ejecutándose hasta el siguiente despliegue.
- No hay cargo adicional por AWS Signer ni por la firma de código de Lambda (misma guía).
- El trabajo de firma exige que el depósito de origen tenga versionado habilitado y referencia la versión del objeto ([`StartSigningJob`](https://docs.aws.amazon.com/signer/latest/api/API_StartSigningJob.html)).

## Fuerzas en tensión

| Fuerza | Implicación |
|---|---|
| Integridad de lo que se ejecuta con datos de identidad | Un zip alterado en el depósito de artefactos no debe poder desplegarse |
| Hoy ningún flujo publica a AWS | La firma no puede automatizarse todavía; el procedimiento inicial es manual |
| Las imágenes de contenedor no admiten firma de Lambda | Hace falta una excepción escrita y una compensación |

## Opciones consideradas

### Opción A — Suprimir `CKV_AWS_272` en todas las funciones

**A favor:** no cambia nada.
**En contra:** deja sin control un riesgo real y silencia un hallazgo que el proyecto había decidido no ocultar.

### Opción B — Firmar los paquetes zip con AWS Signer y exceptuar solo las imágenes

**A favor**
- Con `Enforce`, un zip sin firma válida no se despliega.
- Sin costo adicional.
- La única supresión que queda es la que la plataforma impone.

**En contra**
- Cada versión del zip exige un paso de firma antes de apuntar `s3_key`.
- El depósito de artefactos debe tener versionado.

### Opción C — Mover todo a imágenes de contenedor

**En contra:** las imágenes tampoco admiten esta firma, y el cambio es mucho mayor que el problema.

## Decisión

**Se adopta la opción B.**

1. El módulo `aws/compute` crea un perfil de AWS Signer (plataforma `AWSLambda-SHA384-ECDSA`, prefijo de nombre `og_<entorno>_lambda_`) y una configuración de firma de código que solo admite ese perfil. Todas las funciones zip la usan.
2. La variable `code_signing_policy` vale `Enforce` por defecto y en los tres entornos (`dev`, `stg`, `prd`). `Warn` queda disponible para una migración controlada, no como régimen estable.
3. El objeto de `s3_key` (y el de la capa compartida) debe ser el artefacto firmado.
4. **Excepción.** Las funciones de imagen de contenedor llevan `# checkov:skip=CKV_AWS_272` con referencia a este ADR. Es la única supresión de este hallazgo.
5. **Compensación para las imágenes.** Los repositorios de ECR ya tienen etiquetas inmutables y escaneo al publicar (`modules/aws/compute/main.tf`). El flujo de imágenes (`.github/workflows/imagenes.yml`) emite procedencia y SBOM, pero publica en `ghcr.io`, no en ECR: esa evidencia aplica hoy a las imágenes de GHCR y nada las copia todavía a ECR. Al definir ese paso se debe conservar la procedencia y el SBOM. La firma de imágenes con Notation en ECR queda como trabajo futuro, sin fecha comprometida.
6. **Publicación.** Mientras no exista un flujo que publique a AWS, la firma se hace a mano (guía 16, §4.5.1). El flujo automático se diseña con el primer despliegue, porque exige un rol OIDC y una cuenta.

## Consecuencias

### Positivas
- Un zip manipulado o subido sin pasar por el perfil no se despliega.
- El hallazgo `CKV_AWS_272` desaparece de las funciones zip y queda justificado en las de imagen.

### Negativas
- Un paso manual más por cada versión mientras no haya flujo automático.
- Un perfil de Signer cancelado no puede reutilizar su nombre, por lo que el nombre lleva sufijo generado.
- Las imágenes de contenedor siguen sin verificación de firma al desplegar.

### Lo que esta decisión NO afirma
- No afirma que el comportamiento de capas, `Enforce` o el trabajo de firma se haya probado con una cuenta real: solo se validó la configuración de Terraform.
- No protege el código ya desplegado sin firma antes de activar la configuración.

## Criterios de revisión
- Existe un flujo que publica a AWS: automatizar la firma.
- Se adopta Notation u otra firma de imágenes en ECR: revisar la excepción.
- AWS admite firma de código en imágenes de contenedor: retirar la excepción.
