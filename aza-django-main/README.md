# Monitoreo de capturas de trefilado · Aceros AZA

Aplicación Django que muestra las mediciones originales de `METRICAS_CONSOLIDADAS`.
El archivo `METRICAS_CONSOLIDADAS.zip` contiene 859 capturas JSON registradas entre el
14 y el 21 de julio de 2026. De ellas, 128 incluyen un ángulo de salida y 731 no
incluyen esa medición. La aplicación conserva esta diferencia y no asigna estados
«aprobado» o «rechazado» a estos datos: los JSON no contienen límites de tolerancia,
receta ni lote.

## Puesta en marcha

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (!(Test-Path .env)) { Copy-Item .env.example .env }
```

Complete `DATABASE_URL` en `.env` con la cadena del Session pooler de Supabase.
El arranque normal requiere PostgreSQL y el esquema `aza`. Cuando la base ya está
inicializada, compruebe la conexión y ejecute el servidor de desarrollo.

```powershell
& .\.venv\Scripts\python.exe manage.py verificar_base_datos
& .\.venv\Scripts\python.exe manage.py runserver
```

Abra `http://127.0.0.1:8000/` en el navegador del mismo equipo.

## Cuentas de usuario

Credenciales para las cuentas configuradas en la aplicación:

| Usuario | Rol | Contraseña | Estado |
|---|---|---|---|
| `admin_prueba` | Administrador | `EBjU8K6VQ1TBJV-i` | Activo |
| `operador_prueba` | Operador | `bdR9XZ6aw4IOQEWX` | Activo |
| `richi` | Supervisor | `BAPBidQPqmaXiVDV` | Activo |
| `Rodrigo` | Supervisor | `rnzOeDZPRK6m-YAW` | Activo |
| `supervisor_prueba` | Supervisor | `B7ox-jDSM7sLmtq1` | Activo |

Estas cuentas son de uso autorizado para la operación y revisión del proyecto.
No reutilice estas contraseñas en otros sistemas y desactive las cuentas que ya no sean necesarias.
## Datos reales

- `/operador/panel/`: última captura analizada, imagen de diagnóstico importada, ángulo, gráfico de tendencia y contexto de batch/lote/receta. Se actualiza cuando ingresa una captura nueva y no controla la velocidad de producción.
- `/supervisor/dashboard/`: total de capturas, cobertura y rango de ángulos
  disponibles, capturas por día y confianza reportada por el análisis.
- `/supervisor/historial/`: filtros por fecha y presencia de ángulo; exportación
  CSV con todos los campos originales.
- `/captura/<id>/`: detalle de una captura, con imagen de diagnóstico cuando se ha importado.
- `/supervisor/operadores/`: habilitación rápida de cuentas de Operador por el Supervisor.
- `/acerca-de/`: versión y autoría configurables mediante `APP_VERSION` y `APP_AUTHOR`.
- `/administracion/control/`: resumen de capturas reales y alertas de seguridad.

La importación es repetible: `python manage.py importar_metricas` actualiza cada captura
por nombre de archivo y evita duplicados. Acepta una carpeta o ZIP con
`--source <ruta>`. Por defecto lee la carpeta extraída si existe y, en caso contrario,
`METRICAS_CONSOLIDADAS.zip`. Ambos archivos de origen se mantienen fuera del repositorio.
La importación a PostgreSQL de Supabase se hace una sola vez desde el equipo local.

Para importar las imágenes de análisis sin extraer los frames BMP, ejecute:

```powershell
python manage.py importar_diagnosticos --source <ruta-a-RESULTADOS_ANALISIS_SALIDA_ROLLO.zip>
```

Los 859 PNG de diagnóstico están incluidos en `media/diagnosticos/`. El arranque de Render ejecuta el importador después de las migraciones y asocia cada archivo a su captura por fecha, trigger y marca de tiempo, sin duplicar los archivos. Para hacerlo manualmente:

```powershell
python manage.py importar_diagnosticos --source media\diagnosticos
```

El repositorio incluye únicamente los PNG de diagnóstico y el fotograma BMP usado como respaldo para una captura cuyo PNG original está vacío; los demás archivos de `media/` siguen ignorados. Las imágenes se entregan solo mediante vistas con autenticación y autorización.

En [SQL Editor de Letterboxd](https://supabase.com/dashboard/project/hxgewarawsnhttcxpnhw/sql/new),
consulte las capturas con el nombre completo del esquema:

```sql
SELECT archivo_origen, fecha_hora, scene, exit_angle_deg
FROM aza.trefilado_metricacaptura
ORDER BY fecha_hora DESC
LIMIT 50;
```

Para contrastar los totales del panel y la base:

```sql
SELECT COUNT(*) AS total, COUNT(exit_angle_deg) AS con_angulo
FROM aza.trefilado_metricacaptura;
```

## Supabase y despliegue

El proyecto **Letterboxd** de Supabase tiene un esquema privado `aza` para esta
aplicación. Las tablas existentes de Letterboxd en `public` no se borran ni se usan.
El esquema `aza` no concede acceso a los roles `anon` y `authenticated` de la API.

Para conectar Django, abra [Connect de Letterboxd](https://supabase.com/dashboard/project/hxgewarawsnhttcxpnhw?showConnect=true&method=session), elija **Session pooler** y copie la
cadena PostgreSQL del puerto **5432**. En el archivo local `.env`, reemplace
`DATABASE_URL=` por esa cadena con la contraseña real en lugar de
`[YOUR-PASSWORD]`. Si la contraseña contiene caracteres reservados de URL,
codifíquelos. No comparta la contraseña en el chat ni suba `.env` al repositorio.
`DB_SCHEMA=aza` ya está preparado. `python manage.py verificar_base_datos` muestra
el motor, el esquema, la referencia del proyecto si reconoce el Session pooler y
los totales de capturas y usuarios. El comando devuelve un error si la conexión
activa no usa PostgreSQL con `aza`. Si muestra «Proyecto Supabase: no identificable»,
compare el proyecto configurado en cada equipo por un canal seguro.

La URL de ejemplo utiliza el rol `postgres`, que también tiene permisos sobre las
tablas de Letterboxd. Guarde esa URL maestra para tareas de administración y evite
distribuirla a otros equipos. Antes de desplegar AZA, configure un usuario de base de
datos limitado al esquema `aza` y actualice `DATABASE_URL` con ese usuario.

En un despliegue central, el servicio Django guarda las credenciales de conexión
y cada equipo abre la misma URL desde el navegador. Para publicar en Render, suba este proyecto a un repositorio Git conectado a su
cuenta y cree un Blueprint seleccionando ese repositorio. Render leera
`render.yaml`, instalara dependencias, recopilara los archivos estaticos y ejecutara
las migraciones antes de iniciar Gunicorn. El Blueprint genera `SECRET_KEY` y
configura `DEBUG=0` y `DB_SCHEMA=aza`.

Al crear el servicio, ingrese `DATABASE_URL` con la cadena Session pooler de
Supabase, el puerto 5432 y el usuario/clave de base de datos con permisos sobre
el esquema `aza`. Para habilitar la recuperacion por correo con Resend, verifique
un dominio y una direccion remitente en Resend, cree una clave API y configure
`RESEND_API_KEY` y `DEFAULT_FROM_EMAIL` como variables privadas en Render. El
envio usa la API HTTPS de Resend. Tambien se admite SMTP autenticado como
alternativa mediante `EMAIL_HOST`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD` y
`DEFAULT_FROM_EMAIL`; en Render Free, use STARTTLS en un puerto permitido como
2525 y ajuste `EMAIL_PORT`. Sin un proveedor configurado, la recuperacion por
correo queda deshabilitada.
Si utiliza el endpoint de captura, ingrese un secreto aleatorio en
`API_TOKEN_CAPTURA`; si se deja vacio, ese endpoint permanece deshabilitado.

Despues del primer despliegue, Render entrega la URL publica `onrender.com` con
HTTPS. Django detecta esa URL automaticamente. Los servicios Free pueden dormirse
tras inactividad y no conservan archivos locales entre despliegues; las evidencias
subidas requieren almacenamiento persistente en un plan compatible para conservarse.
La base PostgreSQL de Supabase permanece separada y mantiene los datos.

Si ejecuta Django en varias máquinas, configure cada instancia para conectarse a
la misma base PostgreSQL y al esquema `aza`. Verifique cada instancia con
`verificar_base_datos`. Para servir una sola URL con varias réplicas, use la misma
`SECRET_KEY` y la misma configuración de URL pública en todas ellas. Reserve
`DEBUG=1` para acceso local. Toda instancia con la base compartida que quede
accesible a terceros debe usar `DEBUG=0`.

Los archivos adjuntos de evidencia se guardan en `MEDIA_ROOT`, en el sistema de
archivos de la instancia que los recibe. PostgreSQL comparte las referencias a esos
archivos. Para conservar los adjuntos después de un reinicio o compartirlos entre
instancias, se necesita almacenamiento persistente y accesible desde todas ellas.
Los respaldos de PostgreSQL se gestionan en Supabase. El respaldo de archivos de
la aplicación solo está disponible en modo SQLite.

La API `/api/inspecciones/` y la gestión de recetas/lotes pertenecen al flujo de
captura por lote. Cada petición de inspección debe incluir `operador` con el nombre
de usuario de una cuenta activa con rol Operador, además del ángulo y lote:

```json
{"angulo": 12.5, "lote": "LOTE-001", "receta": 1, "operador": "operador_prueba"}
```

El endpoint valida que el operador exista y esté activo. El nombre indicado sirve
como atribución del registro; el token de API no autentica individualmente a esa
persona. Las inspecciones anteriores a este cambio quedan sin operador asociado.
En Histórico, el Supervisor puede descargar **Informe de gestión Excel**, con
resúmenes comparativos por receta y por lote/receta aplicada. Incluye material,
operadores, período (año/mes/día), total, aprobadas, rechazadas, porcentaje de
aprobación y promedio circular del ángulo. El rango de fechas seleccionado aplica
al informe; se excluyen las capturas sin ángulo o sin asociaciones de gestión. El
Administrador no tiene acceso a este informe. El CSV de métricas originales sigue
disponible por separado.

Los JSON consolidados no traen lote, operador ni receta. Las asociaciones usadas en
el informe se guardan opcionalmente en `MetricaCaptura`; las capturas sin vínculo no
se asignan automáticamente a un lote o receta. Al importar JSON, una captura se
asocia al lote y receta cuando existe exactamente un lote para su fecha; si hay
cero o varios lotes ese día, queda sin vínculo para evitar una atribución ambigua.

Los Administradores ingresan con usuario y contraseña; cambie cualquier contraseña temporal antes de usar el servicio.
`API_TOKEN_CAPTURA`. El proyecto Supabase contiene tablas previas en `public` sin
RLS; deben revisarse por separado antes de utilizar su Data API.

El login exige una verificación CAPTCHA desde la primera carga: muestra el CAPTCHA aritmético o, si se configuran ambas variables `CF_TURNSTILE_SITE_KEY` y `CF_TURNSTILE_SECRET_KEY`, el widget de [Cloudflare Turnstile](https://developers.cloudflare.com/turnstile/). Django valida el token contra Siteverify y comprueba el hostname y la acción `login` antes de autenticar. Configure las claves como variables privadas en Render y autorice en el panel de Cloudflare el dominio publicado; nunca suba la clave secreta al repositorio. Sin ambas claves se conserva el CAPTCHA aritmético. El login también mantiene límites de intentos por cuenta y dirección IP. El Administrador puede ajustar máximos y tiempos de bloqueo desde Parámetros generales. El Supervisor recibe alertas de intentos reiterados y puede habilitar a un Operador; cada habilitación queda auditada.



la base se conecta asi se tiene que ver

"
DATABASE_URL=<cadena Session pooler configurada de forma privada>
DB_SCHEMA=aza
"
