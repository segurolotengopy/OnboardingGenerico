# Utilidades

| Script | Qué hace | Cuándo se usa |
|---|---|---|
| `check_docs_links.py` | Verifica que ningún enlace relativo de la documentación esté roto | Integración continua, y antes de una entrega documental |
| `validate_flow_spec.py` | Valida una especificación de flujo contra su esquema JSON y contra el Registro de Capacidades | Antes de publicar una versión nueva de un flujo |
| `provision.py` | Alta de un inquilino (`onboard`), publicación de especificaciones globales (`publish-global`) y verificación del registro de cambios (`verify-chain`). Simula por defecto ([ADR-0020](../docs/adr/0020-alta-de-inquilinos-como-operacion-del-paquete.md)) | Al incorporar un cliente B2B o publicar un flujo para todos |
| `bootstrap_tenant.py` | **Obsoleto**: use `provision.py`. Se conserva hasta que el titular autorice eliminarlo | No usar |
| `verify_mrz.py` | Valida una MRZ y muestra el detalle de cada dígito de control | Diagnóstico de rechazos documentales |

Funcionan con la biblioteca estándar de Python y no requieren credenciales de nube, salvo `provision.py` contra AWS, que necesita el extra `aws` y las credenciales del rol operador.
