output "shared_database_name" {
  description = "Nombre de la base de datos de Firestore compartida."
  value       = google_firestore_database.shared.name
}

output "shared_database_id" {
  description = "Identificador completo de la base de datos compartida."
  value       = google_firestore_database.shared.id
}

output "platform_database_name" {
  description = "Nombre de la base de datos de Firestore de plataforma, que la API y la purga solo leen."
  value       = google_firestore_database.platform.name
}

output "tenant_database_names" {
  description = "Mapa de tenant_id a nombre de su base de datos dedicada. Solo contiene tenants de tier premium."
  value       = { for k, v in google_firestore_database.tenant : k => v.name }
}
