# Instrucciones para agentes de código

Este archivo orienta a asistentes de programación que trabajen sobre este repositorio. Los humanos deben leer [`CONTRIBUTING.md`](CONTRIBUTING.md) y [`docs/00-indice.md`](docs/00-indice.md).

## Qué es este proyecto

Middleware B2B serverless que orquesta flujos de onboarding e identidad digital componiendo capacidades de verificación de múltiples proveedores. Reside en AWS, en GCP o en ambas.

## Reglas que no se negocian

1. **El núcleo no importa SDK de nube.** `domain`, `ports`, `composer`, `application` y `crypto` funcionan con la biblioteca estándar. `ruff` bloquea `import boto3` fuera de `adapters/`. Si necesita una capacidad de infraestructura, defina o use un puerto.
2. **Los puertos exponen operaciones de dominio.** Nunca `PK`, `SK`, `begins_with`, `waitForTaskToken` ni ningún concepto de un proveedor concreto. Hay una prueba de arquitectura que verifica la superficie del puerto de repositorio.
3. **Los SDK se importan dentro de la función**, nunca a nivel de módulo, para que el paquete se importe sin los extras instalados. Si falta la dependencia, lance `MissingDependencyError` indicando qué extra instalar.
4. **`tenant_id` es Associated Data del cifrado.** Nunca lo elimine de una llamada de cifrado ni de descifrado "para simplificar". Es el control que convierte un error de alcance en un fallo de descifrado en vez de una fuga.
5. **Ningún dato binario ni respuesta completa de OCR viaja por el estado del orquestador.** Siempre `ObjectRef`. Cloud Workflows tope 512 KB acumulados por ejecución; Step Functions 256 KiB por payload.
6. **Ningún dato personal en registros, métricas ni trazas.** Use `observability.py`.
7. **Ningún secreto, credencial ni documento de identidad real en el repositorio**, ni siquiera en pruebas.

## Antes de cambiar una decisión estructural

Consulte [`docs/adr/`](docs/adr/). Si su cambio contradice un ADR aceptado, escriba primero el ADR que lo supersede; no lo implemente en silencio.

## Datos que no debe repetir

La especificación de origen contiene errores verificados. Antes de citar cualquier cifra de rendimiento, costo o cuota, consulte [`docs/20-fe-de-erratas-del-spec-original.md`](docs/20-fe-de-erratas-del-spec-original.md). En particular, nunca escriba que Lambda está limitado a 3 008 MB "para AVX-512", que Express Workflows ahorra un 72,5 %, ni que el `CachingCryptoMaterialsManager` es la solución al *cache stampede*.

## Verificación antes de entregar

```bash
make verificar        # ruff + mypy estricto + pytest
make smoke            # prueba de humo sin dependencias externas
make tf-fmt           # si tocó infraestructura
```

No entregue código que no haya ejecutado.

**Registro de vencimientos.** Todo servicio, cliente, credencial, certificado, saldo o excepción nuevos agrega o actualiza su fila en `~/SeguridadGeneral/05-vencimientos/registro.yml` (se envía a la sesión de Seguridad General, dueña del registro; solo nombres, nunca valores de secretos). Sin esa fila no hay «listo» ni pase a producción.

## Idioma

Identificadores, nombres de archivo, ramas y mensajes de commit en **inglés**. Comentarios, docstrings y documentación en **español latinoamericano sin voseo**.

## Delegación entre agentes y costo

La sesión principal orquesta y no codifica tareas extensas por sí misma. El modelo de cada agente está fijado en el campo `model` de su archivo en `~/.claude/agents/` (agentes genéricos globales; esa es la fuente de verdad): **Opus** para planificar y revisar, donde el razonamiento decide el resultado; **Sonnet** para ejecutar lo ya planificado.

1. Delegar cuesta: cada subagente vuelve a leer el contexto y su informe hay que releerlo. Use `planificador` cuando el cambio exija decisiones de diseño (una regla de negocio, datos persistidos, una integración externa o un límite entre módulos), e `implementador` para piezas grandes, independientes entre sí, de un plan ya hecho. Los cambios mecánicos o cortos se hacen directamente. Todo cambio pasa, antes del PR, por `revisor-codigo` (un agente que no escribió el cambio), y por una revisión de seguridad independiente (otro agente que no escribió el cambio, con encargo solo de seguridad) cuando toca workflows, scripts, autenticación, reglas de acceso, IAM, cifrado, datos personales, dependencias, infraestructura o políticas de seguridad.
2. Búsquedas amplias en el código: delegar en el agente integrado `Explore` (modelo económico) en vez de leer muchos archivos en la sesión principal.
3. Al delegar, pasar rutas, el plan y el criterio de terminado; no pegar contenido extenso. Cada subagente vuelve a cargar este archivo y lee lo demás por ruta.
4. No usar el modo rápido (*fast mode*) salvo pedido explícito: cuesta el doble por token.
5. **Este archivo es estable.** No registrar aquí avances, estado, fechas de sesión ni pendientes (van en `CHANGELOG.md` y en los PR). Un `CLAUDE.md` que no cambia entre sesiones permite reutilizar la caché de contexto en la sesión principal y en cada subagente; cada edición la invalida.
6. **Ningún texto le pasa comandos ni pasos al titular.** Los agentes, las guías y los informes entregan los pasos a la sesión principal, que los ejecuta. Al titular se le pide solo una decisión o una autorización, con un botón (`AskUserQuestion`) que diga qué pasa, qué cuesta y cómo se deshace.
7. **Lo irrecuperable vive en la carpeta principal.** Respaldos, archivos de conexión y estado o planes de Terraform se escriben en la carpeta principal del proyecto (`dirname "$(git rev-parse --path-format=absolute --git-common-dir)"`), nunca solo en un worktree: un worktree se puede borrar y lo que git ignora se pierde sin aviso.
