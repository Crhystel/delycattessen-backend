# Cómo repetir las pruebas del backend

Todo se corre desde la carpeta del backend con el entorno virtual (`venv\Scripts\python.exe`). Los resultados salen de estos comandos; no hay pasos manuales ocultos.

## 1. Suite completa (unitarias, integración y seguridad)

```powershell
venv\Scripts\python.exe -m pytest
```

Usa PostgreSQL, corre en paralelo y genera `coverage.xml` con la cobertura de líneas (hoy 95 %; el CI exige al menos 90 %). Las claves de cifrado de prueba las pone `conftest.py`; no hace falta configurar nada.

Una sola prueba o archivo, sin paralelismo ni cobertura:

```powershell
venv\Scripts\python.exe -m pytest pos/tests/test_personal_photos.py -n0 --no-cov
```

## 2. Dónde está cada cosa

| Qué se prueba | Archivo |
|---|---|
| Aislamiento entre sedes y entre dominios (biometría y pagos), JWT manipulado (SCRUM-29, RNF-04) | `pos/tests/test_domain_isolation.py`, `pos/tests/test_jwt_tampering.py`, `catalog/tests/test_institution_separation.py`, `users/tests/test_institution_scope.py` |
| Cifrado de vectores faciales y de archivos personales, claves obligatorias, contraseñas con PBKDF2, sin datos de tarjeta | `core/tests/test_encryption.py` |
| Fotos de menores cifradas en disco y servidas solo por el endpoint autenticado | `pos/tests/test_personal_photos.py` |
| Revocación del consentimiento y purga de fin de ciclo | `pos/tests/test_biometric_revocation.py` |
| Migración de archivos en texto plano a cifrado | `pos/tests/test_encrypt_personal_images.py` |
| Ninguna ruta devuelve datos biométricos (barrido de todas las rutas sin parámetros) | `pos/tests/test_response_sweep.py` |
| Continuidad operativa: el POS cobra con las pasarelas caídas (SCRUM-30, RNF-05) | `pos/tests/test_operational_continuity.py` |
| Regresión de correcciones (límite diario por día local, permisos de ingredientes, API cerrada por defecto) | `pos/tests/test_regression_fixes.py` |
| Recargas, pasarelas y reintentos (RF-01) | `wallet/tests/` |

## 3. Prueba de carga y jornada simulada (SCRUM-26 y SCRUM-30)

Instrucciones completas, variables y capturas en [`pruebas-carga/README.md`](pruebas-carga/README.md). Resumen:

```powershell
k6 run -e LOAD_BASE_URL=http://localhost:8001 --out web-dashboard=export=pruebas-carga/resultados/reporte-exigente-1.html pruebas-carga/pos_compra.js
k6 run -e LOAD_BASE_URL=http://localhost:8001 -e LOAD_PROFILE=jornada --out web-dashboard=export=pruebas-carga/resultados/reporte-jornada.html pruebas-carga/pos_compra.js
```

## 4. Cifrado de los archivos personales existentes

Con las claves `BIOMETRIC_ENCRYPTION_KEY` y `PERSONAL_IMAGE_ENCRYPTION_KEY` definidas en el `.env` (distintas entre sí y de `SECRET_KEY`):

```powershell
venv\Scripts\python.exe manage.py encrypt_personal_images --dry-run
venv\Scripts\python.exe manage.py encrypt_personal_images
```

Es repetible: lo ya cifrado se salta. Los archivos que ninguna fila usa se cifran también; con `--delete-orphans` se borran. **Guarda una copia de `PERSONAL_IMAGE_ENCRYPTION_KEY` fuera del volumen de `media/`: sin ella las fotos no se pueden recuperar.**

Otros comandos de este bloque: `purge_biometrics --before AAAA-MM-DD [--institution ID] [--dry-run]` (fin de ciclo escolar) y `rotate_biometric_key [--bind-user]`.

## 5. Verificación de despliegue

```powershell
venv\Scripts\python.exe manage.py check --deploy --fail-level ERROR --tag security
```

Falla si falta alguna clave de cifrado, si coincide con `SECRET_KEY` o si las dos son iguales. El contenedor de la API ejecuta esta verificación al arrancar.

## 6. CI

`.github/workflows/ci.yml`: en cada pull request y push (lint, migraciones, tests con PostgreSQL y cobertura mínima de 90 %, auditoría de dependencias, imagen Docker) y cada noche a las 07:00 UTC (lint, tests y auditoría). El resumen de cobertura queda en el resumen de la corrida y `coverage.xml` se guarda como artefacto durante 3 días.
