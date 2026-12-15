import csv
import getpass
import io
import json
import os
import runpy
import warnings
from base64 import b64encode
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from smtplib import SMTPException
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, call, patch

from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, OperationalError, connection
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.functional import SimpleLazyObject
from django.utils import timezone
from openpyxl import load_workbook

from aza_project import settings as proyecto_settings
from aza_project.test_runner import SQLiteTestRunner
from . import views
from .email_backends import EmailDeliveryError, ResendEmailBackend
from .models import Alerta, Auditoria, Inspeccion, IntentoLogin, Lote, MetricaCaptura, Receta, TokenRecuperacion, Usuario
from .services import TurnstileVerificationError, cambiar_clave, enviar_correo, validar_turnstile


def post_login_con_captcha(client, username, password):
    client.get(reverse("login"))
    datos = {
        "username": username,
        "password": password,
    }
    respuesta = client.session.get("login_captcha_answer")
    if respuesta is not None:
        datos["captcha_respuesta"] = respuesta
    return client.post(reverse("login"), datos)


class PlantillasBaseTests(TestCase):
    @override_settings(CF_TURNSTILE_ENABLED=False)
    def test_login_muestra_captcha_inmediatamente_y_recuperacion_renderiza(self):
        login = self.client.get(reverse("login"))
        recuperacion = self.client.get(reverse("recuperar"))

        self.assertEqual(login.status_code, 200)
        self.assertContains(login, "Verificación de seguridad")
        self.assertContains(login, 'name="captcha_respuesta"')
        self.assertEqual(recuperacion.status_code, 200)
        self.assertContains(recuperacion, "Recuperar contraseña")

    def test_acerca_de_se_renderiza_con_y_sin_sesion(self):
        anonimo = self.client.get(reverse("acerca_de"))
        self.assertContains(anonimo, "Acerca de esta aplicación")

        usuario = Usuario.objects.create_user(username="plantilla", password="ClaveSegura9")
        self.client.force_login(usuario)
        autenticado = self.client.get(reverse("acerca_de"))
        self.assertContains(autenticado, "Acerca de esta aplicación")


class SimuladorInspeccionesTests(TestCase):
    def setUp(self):
        self.receta = Receta.objects.create(
            nombre="Receta simulador",
            espesor=1.0,
            materialidad="Acero",
            limite_min=10,
            limite_max=20,
        )
        self.receta_inactiva = Receta.objects.create(
            nombre="Receta inactiva",
            espesor=1.0,
            materialidad="Acero",
            limite_min=10,
            limite_max=20,
            vigente=False,
        )

    def _ingresar(self, rol):
        usuario = Usuario.objects.create_user(
            username=f"simulador_{rol.lower()}",
            password="ClaveSegura9",
            rol=rol,
        )
        self.client.force_login(usuario)
        sesion = self.client.session
        sesion["auth_version"] = str(usuario.version_seguridad)
        sesion.save()

    def test_supervisor_y_administrador_pueden_simular_sin_persistir(self):
        for rol in (Usuario.Rol.SUPERVISOR, Usuario.Rol.ADMINISTRADOR):
            with self.subTest(rol=rol):
                self._ingresar(rol)
                respuesta = self.client.post(reverse("simulador_inspecciones"), {
                    "receta": self.receta.pk,
                    "angulo": "15",
                })

                self.assertEqual(respuesta.status_code, 200)
                self.assertContains(respuesta, "Aprobado")
                self.assertContains(respuesta, "no se modificaron datos reales")
                self.assertEqual(Inspeccion.objects.count(), 0)
                self.assertEqual(Alerta.objects.count(), 0)
                self.client.logout()

    def test_simulador_clasifica_rechazo_y_receta_no_vigente(self):
        self._ingresar(Usuario.Rol.SUPERVISOR)

        rechazado = self.client.post(reverse("simulador_inspecciones"), {
            "receta": self.receta.pk,
            "angulo": "25",
        })
        sin_receta_vigente = self.client.post(reverse("simulador_inspecciones"), {
            "receta": self.receta_inactiva.pk,
            "angulo": "15",
        })

        self.assertContains(rechazado, "Rechazado")
        self.assertContains(sin_receta_vigente, "Sin receta")
        self.assertEqual(Inspeccion.objects.count(), 0)
        self.assertEqual(Alerta.objects.count(), 0)

    def test_operador_no_puede_acceder_al_simulador(self):
        self._ingresar(Usuario.Rol.OPERADOR)

        respuesta = self.client.get(reverse("simulador_inspecciones"))

        self.assertEqual(respuesta.status_code, 302)
        self.assertEqual(respuesta["Location"], reverse("home"))


@override_settings(
    CF_TURNSTILE_ENABLED=True,
    CF_TURNSTILE_SITE_KEY="site-key-prueba",
    CF_TURNSTILE_SECRET_KEY="secret-key-prueba",
)
class TurnstileLoginTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.usuario = Usuario.objects.create_user(
            username="turnstile_user",
            password="ClaveSegura9",
            rol=Usuario.Rol.ADMINISTRADOR,
        )

    def test_widget_cloudflare_aparece_inmediatamente(self):
        inicial = self.client.get(reverse("login"))

        self.assertContains(inicial, 'class="cf-turnstile"')
        self.assertContains(inicial, 'data-sitekey="site-key-prueba"')
        self.assertContains(inicial, 'data-action="login"')
        self.assertNotContains(inicial, 'name="captcha_respuesta"')

    def test_token_valido_se_verifica_antes_de_autenticar(self):
        datos = {
            "username": self.usuario.username,
            "password": "ClaveSegura9",
            "cf-turnstile-response": "token-prueba",
        }

        with patch("trefilado.views.validar_turnstile", return_value=True) as verificar:
            respuesta = self.client.post(reverse("login"), datos)

        self.assertRedirects(respuesta, reverse("home"), fetch_redirect_response=False)
        verificar.assert_called_once_with("token-prueba", "127.0.0.1", "testserver")

    def test_token_ausente_rechaza_login_y_registra_fallo_captcha(self):
        respuesta = self.client.post(reverse("login"), {
            "username": self.usuario.username,
            "password": "ClaveSegura9",
        })

        self.assertContains(respuesta, "Cloudflare Turnstile no es válida")
        self.assertEqual(
            IntentoLogin.objects.filter(username=self.usuario.username, motivo="captcha").count(),
            1,
        )
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_error_de_cloudflare_falla_cerrado(self):
        datos = {
            "username": self.usuario.username,
            "password": "ClaveSegura9",
            "cf-turnstile-response": "token-prueba",
        }

        with self.assertLogs("trefilado.views", level="ERROR"):
            with patch(
                "trefilado.views.validar_turnstile",
                side_effect=TurnstileVerificationError("servicio no disponible"),
            ):
                respuesta = self.client.post(reverse("login"), datos)

        self.assertContains(respuesta, "No se pudo verificar el CAPTCHA")
        self.assertNotIn(SESSION_KEY, self.client.session)


class TurnstileServiceTests(SimpleTestCase):
    @override_settings(
        CF_TURNSTILE_ENABLED=True,
        CF_TURNSTILE_SITE_KEY="site-key-prueba",
        CF_TURNSTILE_SECRET_KEY="secret-key-prueba",
    )
    @patch("trefilado.services.urlopen")
    def test_verifica_token_hostname_y_accion_en_cloudflare(self, urlopen):
        urlopen.return_value = io.BytesIO(json.dumps({
            "success": True,
            "hostname": "portal.example.org",
            "action": "login",
        }).encode("utf-8"))

        resultado = validar_turnstile("token-prueba", "203.0.113.10", "portal.example.org")

        self.assertTrue(resultado)
        solicitud = urlopen.call_args.args[0]
        self.assertEqual(solicitud.full_url, "https://challenges.cloudflare.com/turnstile/v0/siteverify")
        self.assertEqual(solicitud.get_method(), "POST")
        self.assertIn(b"secret=secret-key-prueba", solicitud.data)
        self.assertIn(b"response=token-prueba", solicitud.data)
        self.assertIn(b"remoteip=203.0.113.10", solicitud.data)

    @override_settings(
        CF_TURNSTILE_ENABLED=True,
        CF_TURNSTILE_SITE_KEY="site-key-prueba",
        CF_TURNSTILE_SECRET_KEY="secret-key-prueba",
    )
    @patch("trefilado.services.urlopen")
    def test_rechaza_hostname_o_accion_distintos(self, urlopen):
        urlopen.return_value = io.BytesIO(json.dumps({
            "success": True,
            "hostname": "otro.example.org",
            "action": "login",
        }).encode("utf-8"))
        self.assertFalse(validar_turnstile("token-prueba", None, "portal.example.org"))

        urlopen.return_value = io.BytesIO(json.dumps({
            "success": True,
            "hostname": "portal.example.org",
            "action": "recuperacion",
        }).encode("utf-8"))
        self.assertFalse(validar_turnstile("token-prueba", None, "portal.example.org"))

    @override_settings(
        CF_TURNSTILE_ENABLED=True,
        CF_TURNSTILE_SITE_KEY="site-key-prueba",
        CF_TURNSTILE_SECRET_KEY="secret-key-prueba",
    )
    @patch("trefilado.services.urlopen", side_effect=OSError("conexión fallida"))
    def test_error_de_red_se_expone_como_error_de_verificacion(self, _urlopen):
        with self.assertRaises(TurnstileVerificationError):
            validar_turnstile("token-prueba", None, "portal.example.org")


class CorreccionInformeTests(TestCase):
    def test_cambiar_clave_acepta_usuario_lazy_de_django(self):
        usuario = Usuario.objects.create_user(username="clave_lazy", password="ClaveOriginal9")
        proxy_usuario = SimpleLazyObject(lambda: usuario)

        self.assertTrue(cambiar_clave(proxy_usuario, "ClaveNueva8"))
        usuario.refresh_from_db()
        self.assertTrue(usuario.check_password("ClaveNueva8"))

    def test_panel_operador_muestra_inspeccion_estado_y_alerta(self):
        operador = Usuario.objects.create_user(
            username="operador_panel", password="ClaveSegura9", rol=Usuario.Rol.OPERADOR,
        )
        receta = Receta.objects.create(
            nombre="Receta panel", espesor=1, materialidad="Acero", limite_min=10, limite_max=20,
        )
        lote = Lote.objects.create(
            identificador="LOTE-PANEL", receta=receta, turno=Lote.Turno.MANANA,
        )
        inspeccion = Inspeccion.objects.create(
            lote=lote, receta=receta, operador=operador, angulo=25,
            estado=Inspeccion.Estado.RECHAZADO, limite_min=10, limite_max=20,
            fecha_hora_dato=timezone.now(),
        )
        Alerta.objects.create(inspeccion=inspeccion)
        self.client.force_login(operador)
        sesion = self.client.session
        sesion["auth_version"] = str(operador.version_seguridad)
        sesion.save()

        respuesta = self.client.get(reverse("panel"))

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.context["ultima"], inspeccion)
        self.assertContains(respuesta, "LOTE-PANEL")
        self.assertContains(respuesta, "Rechazado")
        self.assertContains(respuesta, "Alerta pendiente")


def captura(angulo):
    return {
        "total_frames": 104,
        "scene": "oscura",
        "mean_background": 4.51,
        "first_exit_frame": 88,
        "exit_confidence": "ALTA",
        "circle_cx": 385.8,
        "circle_cy": 193.8,
        "circle_radius": 145.0,
        "circle_method": "promedio_temporal",
        "circle_support_frames": 3,
        "angle_frame": 88 if angulo is not None else None,
        "exit_angle_deg": angulo,
        "angle_confidence": "ALTA" if angulo is not None else "SIN_SENAL",
        "diagnostic_path": "/equipo-origen/resultado_analisis.png",
    }


class ImportacionMetricasTests(TestCase):
    def _guardar(self, carpeta, numero, datos):
        momento = datetime(2026, 7, 14, 13, 44) + timedelta(seconds=numero)
        nombre = f"{momento:%Y-%m-%d}_Trigger_{numero:04d}_{momento:%Y%m%d_%H%M%S}_metricas.json"
        (Path(carpeta) / nombre).write_text(json.dumps(datos), encoding="utf-8")
        return nombre

    def test_importacion_repetible_y_dashboard_sin_clasificacion_inventada(self):
        with TemporaryDirectory() as carpeta:
            nombre = self._guardar(carpeta, 1, captura(313.7))
            self._guardar(carpeta, 2, captura(None))
            call_command("importar_metricas", source=Path(carpeta), stdout=StringIO())
            self.assertEqual(MetricaCaptura.objects.count(), 2)

            actualizado = captura(320.0)
            self._guardar(carpeta, 1, actualizado)
            call_command("importar_metricas", source=Path(carpeta), stdout=StringIO())
            self.assertEqual(MetricaCaptura.objects.count(), 2)
            self.assertEqual(MetricaCaptura.objects.get(archivo_origen=nombre).exit_angle_deg, 320.0)

        supervisor = Usuario.objects.create_user(username="supervisor", password="Clave1234", rol=Usuario.Rol.SUPERVISOR)
        respuesta = post_login_con_captcha(self.client, supervisor.username, "Clave1234")
        self.assertRedirects(respuesta, reverse("home"), fetch_redirect_response=False)
        respuesta = self.client.get("/supervisor/dashboard/")
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual((respuesta.context["total"], respuesta.context["con_angulo"], respuesta.context["sin_angulo"]), (2, 1, 1))
        respuesta = self.client.get("/supervisor/historial/?angulo=sin")
        self.assertEqual(respuesta.context["pagina"].paginator.count, 1)

    def test_json_invalido_no_importa_ninguna_captura(self):
        with TemporaryDirectory() as carpeta:
            self._guardar(carpeta, 1, captura(313.7))
            invalido = captura(None)
            del invalido["total_frames"]
            self._guardar(carpeta, 2, invalido)
            with self.assertRaises(CommandError):
                call_command("importar_metricas", source=Path(carpeta), stdout=StringIO())
        self.assertEqual(MetricaCaptura.objects.count(), 0)

    def test_importa_png_de_carpeta_y_reintento_es_idempotente(self):
        contenido_png = b"\x89PNG\r\n\x1a\ncontenido"
        with TemporaryDirectory() as origen, TemporaryDirectory() as media:
            nombre_json = self._guardar(origen, 1, captura(313.7))
            call_command("importar_metricas", source=Path(origen), stdout=StringIO())
            nombre_png = nombre_json.replace("_Trigger_", "_trigger_").replace(
                "_metricas.json", ".png",
            )
            (Path(origen) / nombre_png).write_bytes(contenido_png)
            salida = StringIO()

            with override_settings(MEDIA_ROOT=Path(media)):
                call_command("importar_diagnosticos", source=Path(origen), stdout=salida)
                metrica = MetricaCaptura.objects.get(archivo_origen=nombre_json)
                nombre_guardado = metrica.imagen_diagnostico.name
                with metrica.imagen_diagnostico.open("rb") as imagen:
                    self.assertEqual(imagen.read(), contenido_png)
                self.assertIn("1 nuevos", salida.getvalue())

                salida = StringIO()
                call_command("importar_diagnosticos", source=Path(origen), stdout=salida)
                metrica.refresh_from_db()

        self.assertEqual(metrica.imagen_diagnostico.name, nombre_guardado)
        self.assertIn("ya existentes: 1", salida.getvalue())

    def test_directorio_png_omite_nombre_que_no_corresponde_a_una_captura(self):
        with TemporaryDirectory() as origen:
            (Path(origen) / "nombre-invalido.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            salida = StringIO()
            call_command("importar_diagnosticos", source=Path(origen), stdout=salida)

        self.assertIn("sin métrica: 1", salida.getvalue())
        self.assertEqual(MetricaCaptura.objects.count(), 0)

    def test_directorio_png_en_media_se_vincula_sin_copiarlo(self):
        with TemporaryDirectory() as datos, TemporaryDirectory() as media:
            nombre_json = self._guardar(datos, 1, captura(313.7))
            call_command("importar_metricas", source=Path(datos), stdout=StringIO())
            ruta_png = Path(media) / "diagnosticos" / nombre_json.replace(
                "_Trigger_", "_trigger_",
            ).replace("_metricas.json", ".png")
            ruta_png.parent.mkdir()
            contenido_png = b"\x89PNG\r\n\x1a\ncontenido"
            ruta_png.write_bytes(contenido_png)

            with override_settings(MEDIA_ROOT=Path(media)):
                call_command(
                    "importar_diagnosticos",
                    source=ruta_png.parent,
                    stdout=StringIO(),
                )
                metrica = MetricaCaptura.objects.get(archivo_origen=nombre_json)
                self.assertEqual(metrica.imagen_diagnostico.name, f"diagnosticos/{ruta_png.name}")
                self.assertEqual(list(ruta_png.parent.iterdir()), [ruta_png])
                with metrica.imagen_diagnostico.open("rb") as imagen:
                    self.assertEqual(imagen.read(), contenido_png)

    def test_fotograma_local_se_vincula_y_se_sirve_como_respaldo_bmp(self):
        with TemporaryDirectory() as datos, TemporaryDirectory() as media:
            datos_captura = captura(313.7)
            datos_captura["angle_frame"] = 1
            nombre_json = self._guardar(datos, 1, datos_captura)
            call_command("importar_metricas", source=Path(datos), stdout=StringIO())
            ruta_diagnosticos = Path(media) / "diagnosticos"
            ruta_diagnosticos.mkdir()
            nombre_png = nombre_json.replace("_Trigger_", "_trigger_").replace("_metricas.json", ".png")
            (ruta_diagnosticos / nombre_png).write_bytes(b"")

            ruta_fotogramas = Path(media) / "fotogramas"
            ruta_fotogramas.mkdir()
            nombre_bmp = nombre_png[:-4] + "_frame_001.bmp"
            contenido_bmp = b"BM" + (26).to_bytes(4, "little") + b"\0" * 20
            ruta_bmp = ruta_fotogramas / nombre_bmp
            ruta_bmp.write_bytes(contenido_bmp)

            with override_settings(MEDIA_ROOT=Path(media)):
                call_command(
                    "importar_diagnosticos",
                    source=ruta_diagnosticos,
                    stdout=StringIO(),
                )
                metrica = MetricaCaptura.objects.get(archivo_origen=nombre_json)
                self.assertEqual(metrica.imagen_muestra.name, f"fotogramas/{nombre_bmp}")

                operador = Usuario.objects.create_user(
                    username="operador_fotograma",
                    password="ClaveSegura9",
                    rol=Usuario.Rol.OPERADOR,
                )
                self.client.force_login(operador)
                sesion = self.client.session
                sesion["auth_version"] = str(operador.version_seguridad)
                sesion.save()
                respuesta = self.client.get(reverse("metrica_diagnostico", args=[metrica.pk]))

            self.assertEqual(respuesta.status_code, 200)
            self.assertEqual(respuesta["Content-Type"], "image/bmp")
            self.assertEqual(b"".join(respuesta.streaming_content), contenido_bmp)

    def test_importacion_mixta_conserva_identidad_y_agrupa_escrituras(self):
        with TemporaryDirectory() as carpeta:
            nombre = self._guardar(carpeta, 1, captura(313.7))
            call_command("importar_metricas", source=Path(carpeta), stdout=StringIO())
            original = MetricaCaptura.objects.get(archivo_origen=nombre)

            self._guardar(carpeta, 1, captura(None))
            for numero in range(2, 121):
                self._guardar(carpeta, numero, captura(320.0))
            salida = StringIO()
            with CaptureQueriesContext(connection) as consultas:
                call_command("importar_metricas", source=Path(carpeta), stdout=salida)

        self.assertIn("120 (119 nuevas, 1 actualizadas)", salida.getvalue())
        self.assertEqual(MetricaCaptura.objects.count(), 120)
        original.refresh_from_db()
        self.assertIsNone(original.exit_angle_deg)
        escrituras = sum(consulta["sql"].startswith("INSERT INTO") for consulta in consultas)
        self.assertLessEqual(escrituras, 4)

    def test_reimportacion_asocia_metricas_antiguas_a_lote_creado_despues(self):
        with TemporaryDirectory() as carpeta:
            nombre = self._guardar(carpeta, 1, captura(313.7))
            call_command("importar_metricas", source=Path(carpeta), stdout=StringIO())
            receta = Receta.objects.create(
                nombre="Receta lote posterior", espesor=1, materialidad="Acero", limite_min=90, limite_max=120,
            )
            Lote.objects.create(
                identificador="LOTE-POSTERIOR", receta=receta, fecha=datetime(2026, 7, 14).date(),
                turno=Lote.Turno.MANANA,
            )
            call_command("importar_metricas", source=Path(carpeta), stdout=StringIO())

        metrica = MetricaCaptura.objects.get(archivo_origen=nombre)
        self.assertEqual(metrica.lote.identificador, "LOTE-POSTERIOR")
        self.assertEqual(metrica.receta, receta)

    @patch("trefilado.management.commands.importar_metricas.TAMANO_LOTE", 2)
    def test_fallo_en_segundo_lote_revierte_las_escrituras_del_primero(self):
        with TemporaryDirectory() as carpeta:
            nombre = self._guardar(carpeta, 1, captura(313.7))
            call_command("importar_metricas", source=Path(carpeta), stdout=StringIO())
            self._guardar(carpeta, 1, captura(320.0))
            self._guardar(carpeta, 2, captura(None))
            ultimo = self._guardar(carpeta, 3, captura(318.0))
            guardar_lote = MetricaCaptura.objects.bulk_create

            def fallar_ultimo_lote(registros, **opciones):
                if registros[0].archivo_origen == ultimo:
                    raise IntegrityError("fallo simulado en el segundo lote")
                return guardar_lote(registros, **opciones)

            with patch.object(MetricaCaptura.objects, "bulk_create", side_effect=fallar_ultimo_lote):
                with self.assertRaises(IntegrityError):
                    call_command("importar_metricas", source=Path(carpeta), stdout=StringIO())

        self.assertEqual(MetricaCaptura.objects.count(), 1)
        self.assertEqual(MetricaCaptura.objects.get(archivo_origen=nombre).exit_angle_deg, 313.7)


@override_settings(API_TOKEN_CAPTURA="token-csv")
class ExportarInspeccionesTests(TestCase):
    def setUp(self):
        self.operador = Usuario.objects.create_user(
            username="operador_csv", password="ClaveSegura9", first_name="Ana", last_name="Operadora",
            rol=Usuario.Rol.OPERADOR,
        )
        self.supervisor = Usuario.objects.create_user(
            username="supervisor_csv", password="ClaveSegura9", rol=Usuario.Rol.SUPERVISOR,
        )
        self.receta = Receta.objects.create(
            nombre="Receta vigente", espesor=1.0, materialidad="Acero", limite_min=10, limite_max=20,
            vigente=True,
        )
        self.lote = Lote.objects.create(
            identificador="LOTE-CSV", receta=self.receta, turno=Lote.Turno.MANANA,
        )

    def _crear_inspeccion(self, estado, receta=None, operador=None, lote=None):
        return Inspeccion.objects.create(
            lote=lote or self.lote,
            receta=receta,
            operador=operador,
            angulo=15,
            estado=estado,
            fecha_hora_dato=timezone.now(),
        )

    def _crear_metrica(self, nombre, angulo):
        return MetricaCaptura.objects.create(
            archivo_origen=nombre,
            trigger=nombre,
            fecha_hora=timezone.now(),
            total_frames=100,
            scene="oscura",
            mean_background=0.2,
            exit_confidence="ALTA",
            circle_support_frames=10,
            angle_confidence="ALTA",
            exit_angle_deg=angulo,
            lote=self.lote,
            receta=self.receta,
            operador=self.operador,
        )

    def test_excel_informe_gestion_resume_receta_y_lote(self):
        self._crear_metrica("T001", 15)
        self._crear_metrica("T002", 25)
        self.client.force_login(self.supervisor)
        sesion = self.client.session
        sesion["auth_version"] = str(self.supervisor.version_seguridad)
        sesion.save()

        respuesta = self.client.get(reverse("historial"), {"export": "inspecciones"})

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(
            respuesta["Content-Disposition"],
            'attachment; filename="informe_gestion_lecturas.xlsx"',
        )
        libro = load_workbook(io.BytesIO(respuesta.content), data_only=True)
        hoja = libro["Informe de gestión"]
        self.assertEqual(hoja["A5"].value, "Recetas comparadas")
        self.assertEqual(hoja["A6"].value, "Receta")
        self.assertEqual(hoja["A7"].value, "Receta vigente")
        self.assertEqual([hoja["F7"].value, hoja["G7"].value, hoja["H7"].value], [2, 1, 1])
        self.assertEqual(hoja["I7"].value, 50.0)
        fila_lote = next(fila for fila in range(1, hoja.max_row + 1) if hoja.cell(fila, 1).value == "LOTE-CSV")
        self.assertEqual(hoja.cell(fila_lote, 2).value, "Receta vigente")
        self.assertEqual(hoja.cell(fila_lote, 4).value, "Ana Operadora (2)")
        self.assertEqual(hoja.cell(fila_lote, 6).value, 2)
        self.assertEqual(hoja.cell(fila_lote, 9).value, 50.0)

    def test_api_guarda_el_operador_activo_del_payload(self):
        respuesta = self.client.post(
            reverse("api_inspecciones"),
            data=json.dumps({
                "angulo": 15,
                "lote": self.lote.identificador,
                "receta": self.receta.pk,
                "operador": self.operador.username,
            }),
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer token-csv",
        )
        self.assertEqual(respuesta.status_code, 201)
        inspeccion = Inspeccion.objects.get(pk=respuesta.json()["id_inspeccion"])
        self.assertEqual(inspeccion.operador, self.operador)

    def test_api_rechaza_inspeccion_sin_operador_valido(self):
        respuesta = self.client.post(
            reverse("api_inspecciones"),
            data=json.dumps({"angulo": 15, "lote": self.lote.identificador, "receta": self.receta.pk}),
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer token-csv",
        )
        self.assertEqual(respuesta.status_code, 422)
        self.assertEqual(respuesta.json()["estado"], "rechazado")
        self.assertFalse(Inspeccion.objects.exists())

    def test_api_usa_receta_asociada_al_lote_si_no_se_envia(self):
        respuesta = self.client.post(
            reverse("api_inspecciones"),
            data=json.dumps({
                "angulo": 15, "lote": self.lote.identificador, "operador": self.operador.username,
            }),
            content_type="application/json", HTTP_AUTHORIZATION="Bearer token-csv",
        )
        self.assertEqual(respuesta.status_code, 201)
        inspeccion = Inspeccion.objects.get(pk=respuesta.json()["id_inspeccion"])
        self.assertEqual(inspeccion.receta, self.receta)

    def test_api_rechaza_receta_que_no_corresponde_al_lote(self):
        otra = Receta.objects.create(
            nombre="Otra receta", espesor=2, materialidad="Acero", limite_min=30, limite_max=40,
        )
        respuesta = self.client.post(
            reverse("api_inspecciones"),
            data=json.dumps({
                "angulo": 15, "lote": self.lote.identificador, "receta": otra.pk,
                "operador": self.operador.username,
            }),
            content_type="application/json", HTTP_AUTHORIZATION="Bearer token-csv",
        )
        self.assertEqual(respuesta.status_code, 422)
        self.assertEqual(respuesta.json()["motivo"], "La receta no corresponde al lote indicado")
        self.assertFalse(Inspeccion.objects.exists())

    def test_api_rechaza_angulos_no_finitos(self):
        respuesta = self.client.post(
            reverse("api_inspecciones"),
            data='{"angulo": NaN, "lote": "LOTE-CSV", "receta": 1, "operador": "operador_csv"}',
            content_type="application/json", HTTP_AUTHORIZATION="Bearer token-csv",
        )
        self.assertEqual(respuesta.status_code, 400)
        self.assertFalse(Inspeccion.objects.exists())

    def test_api_rechaza_booleanos_como_angulo(self):
        respuesta = self.client.post(
            reverse("api_inspecciones"),
            data=json.dumps({
                "angulo": True, "lote": self.lote.identificador,
                "receta": self.receta.pk, "operador": self.operador.username,
            }),
            content_type="application/json", HTTP_AUTHORIZATION="Bearer token-csv",
        )
        self.assertEqual(respuesta.status_code, 400)
        self.assertFalse(Inspeccion.objects.exists())


class EliminarRecetaTests(TestCase):
    def setUp(self):
        self.admin = Usuario.objects.create_user(
            username="admin_recetas", password="ClaveSegura9", rol=Usuario.Rol.ADMINISTRADOR,
        )
        self.client.force_login(self.admin)
        sesion = self.client.session
        sesion["auth_version"] = str(self.admin.version_seguridad)
        sesion.save()
        self.receta = Receta.objects.create(
            nombre="Receta para eliminar", espesor=1.0, materialidad="Acero",
            limite_min=10, limite_max=20,
        )

    def test_elimina_receta_sin_registros_y_audita_la_accion(self):
        respuesta = self.client.post(reverse("receta_eliminar", args=[self.receta.pk]))
        self.assertRedirects(respuesta, reverse("recetas"))
        self.assertFalse(Receta.objects.filter(pk=self.receta.pk).exists())
        self.assertTrue(Auditoria.objects.filter(accion="RECETA_ELIMINADA", usuario=self.admin).exists())

    def test_no_elimina_receta_asociada_a_lote(self):
        Lote.objects.create(
            identificador="LOTE-RECETA-PROTEGIDA", receta=self.receta, turno=Lote.Turno.MANANA,
        )
        respuesta = self.client.post(reverse("receta_eliminar", args=[self.receta.pk]))
        self.assertRedirects(respuesta, reverse("recetas"))
        self.assertTrue(Receta.objects.filter(pk=self.receta.pk).exists())
        self.assertFalse(Auditoria.objects.filter(accion="RECETA_ELIMINADA").exists())

    def test_no_elimina_receta_asociada_a_metrica_historica(self):
        MetricaCaptura.objects.create(
            archivo_origen="captura_receta_protegida.json", trigger="001",
            fecha_hora=timezone.now(), total_frames=1, scene="oscura", mean_background=0,
            exit_confidence="ALTA", circle_support_frames=1, angle_confidence="ALTA",
            receta=self.receta,
        )
        self.client.post(reverse("receta_eliminar", args=[self.receta.pk]))
        self.assertTrue(Receta.objects.filter(pk=self.receta.pk).exists())

    def test_eliminar_receta_requiere_post(self):
        respuesta = self.client.get(reverse("receta_eliminar", args=[self.receta.pk]))
        self.assertEqual(respuesta.status_code, 405)
        self.assertTrue(Receta.objects.filter(pk=self.receta.pk).exists())


class AdministradorInicialTests(TestCase):
    @patch("trefilado.management.commands.crear_admin.sys.stdin")
    @patch("trefilado.management.commands.crear_admin.getpass.getpass", side_effect=["ClaveSegura9", "ClaveSegura9"])
    @patch("builtins.input", side_effect=["azadmin", "Ana", "Díaz", "ana@example.org"])
    def test_crear_admin_pide_datos_y_no_guarda_clave_en_texto_plano(self, _input, _getpass, stdin):
        stdin.isatty.return_value = True
        call_command("crear_admin", stdout=StringIO())
        usuario = Usuario.objects.get(username="azadmin")
        self.assertEqual(usuario.rol, Usuario.Rol.ADMINISTRADOR)
        self.assertEqual((usuario.first_name, usuario.last_name, usuario.email), ("Ana", "Díaz", "ana@example.org"))
        self.assertTrue(usuario.check_password("ClaveSegura9"))
        self.assertNotEqual(usuario.password, "ClaveSegura9")

    @patch("trefilado.management.commands.crear_admin.sys.stdin")
    @patch("builtins.input", side_effect=["azadmin", "Ana", "Díaz", "ana@example.org"])
    def test_crear_admin_se_detiene_si_la_terminal_no_puede_ocultar_clave(self, _input, stdin):
        stdin.isatty.return_value = True

        def entrada_sin_ocultar(_mensaje):
            warnings.warn("La terminal no puede ocultar la entrada.", getpass.GetPassWarning)
            self.fail("El comando permitió la lectura de contraseña sin ocultar la entrada.")

        with patch("getpass.getpass", side_effect=entrada_sin_ocultar):
            with self.assertRaisesMessage(CommandError, "No fue posible ocultar la contraseña"):
                call_command("crear_admin", stdout=StringIO())
        self.assertFalse(Usuario.objects.exists())


class AccesoAdministradorTests(TestCase):
    def _crear_usuario(self, rol):
        return Usuario.objects.create_user(
            username="usuario_aza", password="ClaveSegura9", email="usuario@example.org", rol=rol,
        )

    def _login(self):
        return post_login_con_captcha(self.client, "usuario_aza", "ClaveSegura9")

    def test_administrador_ingresa_solo_con_usuario_y_contrasena(self):
        usuario = self._crear_usuario(Usuario.Rol.ADMINISTRADOR)
        respuesta = self._login()
        self.assertRedirects(respuesta, reverse("home"), fetch_redirect_response=False)
        self.assertEqual(self.client.session[SESSION_KEY], str(usuario.pk))
        self.assertEqual(self.client.get(reverse("control")).status_code, 200)

    def test_supervisor_promovido_puede_usar_acceso_administrativo_sin_otp(self):
        usuario = self._crear_usuario(Usuario.Rol.SUPERVISOR)
        self.assertRedirects(self._login(), reverse("home"), fetch_redirect_response=False)
        self.assertEqual(self.client.session[SESSION_KEY], str(usuario.pk))

        Usuario.objects.filter(pk=usuario.pk).update(rol=Usuario.Rol.ADMINISTRADOR)
        self.assertEqual(self.client.get(reverse("control")).status_code, 200)

    def test_ruta_otp_ya_no_existe(self):
        self.assertEqual(self.client.get("/login/otp/").status_code, 404)


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    MOSTRAR_CODIGOS_EN_PANTALLA=False,
    PUBLIC_BASE_URL="https://portal.example.org",
    RESEND_API_KEY="",
)
class RecuperacionClaveTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.usuario = Usuario.objects.create_user(
            username="usuario_aza", password="ClaveOriginal9", email="usuario@example.org",
        )

    def _solicitar_recuperacion(self):
        respuesta = self.client.post(reverse("recuperar"), {"identificador": self.usuario.email})
        self.assertRedirects(respuesta, reverse("recuperar"))

    def _obtener_enlace(self):
        self._solicitar_recuperacion()
        token = TokenRecuperacion.objects.get(usuario=self.usuario)
        ruta = reverse("recuperar_confirmar", args=[token.token])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.usuario.email])
        self.assertIn(f"https://portal.example.org{ruta}", mail.outbox[0].body)
        return token, ruta

    def _restablecer(self, ruta, clave):
        return self.client.post(ruta, {"password1": clave, "password2": clave})

    def test_cambiar_clave_invalida_enlace_pendiente(self):
        token, ruta = self._obtener_enlace()
        self.usuario.set_password("ClaveCambiada8")
        self.usuario.save(update_fields=["password"])

        self.assertRedirects(self._restablecer(ruta, "ClaveRestablecida7"), reverse("recuperar"))
        self.usuario.refresh_from_db()
        token.refresh_from_db()
        self.assertTrue(self.usuario.check_password("ClaveCambiada8"))
        self.assertFalse(token.usado)

    def test_enlace_solo_permite_restablecer_la_clave_una_vez(self):
        token, ruta = self._obtener_enlace()
        self.assertRedirects(self._restablecer(ruta, "ClaveRestablecida7"), reverse("login"))
        token.refresh_from_db()
        self.assertTrue(token.usado)

        self.assertRedirects(self._restablecer(ruta, "ClaveRepetida6"), reverse("recuperar"))
        self.usuario.refresh_from_db()
        self.assertTrue(self.usuario.check_password("ClaveRestablecida7"))

    @patch("trefilado.services.send_mail", side_effect=SMTPException("falló el proveedor"))
    def test_fallo_del_correo_elimina_el_token(self, correo):
        self._solicitar_recuperacion()
        correo.assert_called_once()
        self.assertFalse(TokenRecuperacion.objects.filter(usuario=self.usuario).exists())


@override_settings(
    EMAIL_BACKEND="trefilado.email_backends.ResendEmailBackend",
    EMAIL_CONFIGURADO=True,
    RESEND_API_KEY="re_prueba",
    DEFAULT_FROM_EMAIL="AZA <no-reply@example.org>",
)
class ResendEmailBackendTests(SimpleTestCase):
    @patch("trefilado.email_backends.urlopen")
    def test_envia_correo_a_resend_con_autorizacion_y_cuerpo(self, urlopen):
        respuesta = MagicMock()
        respuesta.status = 200
        respuesta.read.return_value = b'{"id":"email-prueba"}'
        respuesta.__enter__.return_value = respuesta
        urlopen.return_value = respuesta

        enviado = enviar_correo(
            "operador@example.org",
            "Recuperación de contraseña AZA",
            "Enlace de recuperación",
        )

        self.assertTrue(enviado)
        solicitud = urlopen.call_args.args[0]
        self.assertEqual(solicitud.full_url, "https://api.resend.com/emails")
        self.assertEqual(solicitud.get_method(), "POST")
        self.assertEqual(solicitud.get_header("Authorization"), "Bearer re_prueba")
        self.assertEqual(json.loads(solicitud.data), {
            "from": "AZA <no-reply@example.org>",
            "to": ["operador@example.org"],
            "subject": "Recuperación de contraseña AZA",
            "text": "Enlace de recuperación",
        })

    @patch("trefilado.email_backends.urlopen", side_effect=OSError("conexión fallida"))
    def test_error_de_resend_se_expone_como_error_de_entrega(self, _urlopen):
        correo = mail.EmailMessage("Asunto", "Texto", "no-reply@example.org", ["usuario@example.org"])

        with self.assertRaises(EmailDeliveryError):
            ResendEmailBackend().send_messages([correo])


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", MOSTRAR_CODIGOS_EN_PANTALLA=False)
class InvalidacionCredencialesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.usuario = Usuario.objects.create_user(
            username="admin_objetivo", password="ClaveOriginal9", email="objetivo@example.org", rol=Usuario.Rol.ADMINISTRADOR,
        )
        cls.administrador = Usuario.objects.create_user(
            username="admin_gestion", password="ClaveGestion8", email="gestion@example.org", rol=Usuario.Rol.ADMINISTRADOR,
        )

    def setUp(self):
        self.gestion = Client()
        respuesta = post_login_con_captcha(self.gestion, self.administrador.username, "ClaveGestion8")
        self.assertRedirects(respuesta, reverse("home"), fetch_redirect_response=False)

    def _iniciar_sesion_objetivo(self):
        respuesta = post_login_con_captcha(self.client, self.usuario.username, "ClaveOriginal9")
        self.assertRedirects(respuesta, reverse("home"), fetch_redirect_response=False)
        return self.client.session.session_key

    def _crear_credenciales_pendientes(self):
        sesion = self._iniciar_sesion_objetivo()
        respuesta = self.client.post(reverse("recuperar"), {"identificador": self.usuario.email})
        self.assertRedirects(respuesta, reverse("recuperar"))
        token = TokenRecuperacion.objects.get(usuario=self.usuario)
        ruta = reverse("recuperar_confirmar", args=[token.token])
        self.assertEqual(self.client.get(ruta).status_code, 200)
        return sesion, token, ruta

    def _comprobar_invalidacion(self, sesion, token, ruta, clave_vigente="ClaveOriginal9"):
        self.assertFalse(Session.objects.filter(session_key=sesion).exists())
        token.refresh_from_db()
        self.assertTrue(token.usado)
        respuesta = self.client.get(reverse("control"))
        self.assertEqual(respuesta.status_code, 302)
        self.assertTrue(respuesta.url.startswith(reverse("login")))
        self.assertNotIn(SESSION_KEY, self.client.session)
        respuesta = self.client.post(ruta, {"password1": "ClaveRestablecida7", "password2": "ClaveRestablecida7"})
        self.assertRedirects(respuesta, reverse("recuperar"))
        self.usuario.refresh_from_db()
        self.assertTrue(self.usuario.check_password(clave_vigente))

    def _editar_usuario(self, **cambios):
        datos = {"username": self.usuario.username, "email": self.usuario.email, "rol": self.usuario.rol}
        datos.update(cambios)
        respuesta = self.gestion.post(reverse("usuario_editar", args=[self.usuario.pk]), datos)
        self.assertRedirects(respuesta, reverse("usuarios"), fetch_redirect_response=False)
        self.usuario.refresh_from_db()

    def _editar_correo(self):
        self._editar_usuario(email="nuevo@example.org")
        self.assertEqual(self.usuario.email, "nuevo@example.org")

    def test_editar_correo_invalida_sesion_y_enlace_de_recuperacion(self):
        sesion, token, ruta = self._crear_credenciales_pendientes()
        self._editar_correo()
        self._comprobar_invalidacion(sesion, token, ruta)

    def test_editar_solo_clave_renueva_version_de_seguridad(self):
        sesion, token, ruta = self._crear_credenciales_pendientes()
        version_anterior = self.usuario.version_seguridad
        self._editar_usuario(password="ClaveEditada8")
        self.assertNotEqual(self.usuario.version_seguridad, version_anterior)
        self._comprobar_invalidacion(sesion, token, ruta, clave_vigente="ClaveEditada8")

    def test_instancia_obsoleta_no_cambia_clave_de_cuenta_activa(self):
        obsoleta = Usuario.objects.get(pk=self.usuario.pk)
        self._editar_correo()
        version_vigente = self.usuario.version_seguridad
        self.assertTrue(self.usuario.is_active)

        self.assertFalse(cambiar_clave(obsoleta, "ClaveObsoleta7"))
        self.usuario.refresh_from_db()
        self.assertEqual(self.usuario.version_seguridad, version_vigente)
        self.assertEqual(self.usuario.email, "nuevo@example.org")
        self.assertTrue(self.usuario.check_password("ClaveOriginal9"))

    def test_edicion_obsoleta_no_restaura_rol_correo_ni_estado(self):
        obsoleta = Usuario.objects.get(pk=self.usuario.pk)
        self._editar_usuario(rol=Usuario.Rol.SUPERVISOR, email="nuevo@example.org")
        estado = reverse("usuario_estado", args=[self.usuario.pk])
        self.assertRedirects(self.gestion.post(estado), reverse("usuarios"))
        self.usuario.refresh_from_db()
        version_vigente = self.usuario.version_seguridad

        datos_obsoletos = {"rol": obsoleta.rol, "email": obsoleta.email, "password": "ClaveObsoleta7"}
        with patch.object(views, "get_object_or_404", return_value=obsoleta):
            self._editar_usuario(**datos_obsoletos)

        self.assertContains(self.gestion.get(reverse("usuarios")), "La cuenta cambió durante la edición")
        self.assertEqual(self.usuario.version_seguridad, version_vigente)
        self.assertEqual(self.usuario.rol, Usuario.Rol.SUPERVISOR)
        self.assertEqual(self.usuario.email, "nuevo@example.org")
        self.assertFalse(self.usuario.is_active)
        self.assertTrue(self.usuario.check_password("ClaveOriginal9"))

    def test_desactivar_y_reactivar_invalida_sesion_y_enlace_previo(self):
        sesion, token, ruta = self._crear_credenciales_pendientes()
        estado = reverse("usuario_estado", args=[self.usuario.pk])
        self.assertRedirects(self.gestion.post(estado), reverse("usuarios"))
        self.usuario.refresh_from_db()
        self.assertFalse(self.usuario.is_active)
        self.assertFalse(Session.objects.filter(session_key=sesion).exists())
        token.refresh_from_db()
        self.assertTrue(token.usado)

        self.assertRedirects(self.gestion.post(estado), reverse("usuarios"))
        self.usuario.refresh_from_db()
        self.assertTrue(self.usuario.is_active)
        self._comprobar_invalidacion(sesion, token, ruta)


class ConfiguracionProduccionTests(SimpleTestCase):
    url_postgresql = "postgresql://usuario:prueba@pooler.example.invalid:5432/postgres"
    clave_produccion = b64encode(bytes(range(32))).decode("ascii")

    def _cargar_settings(self, entorno, comando="runserver"):
        with (
            patch.dict(os.environ, entorno, clear=True),
            patch("sys.argv", ["manage.py", comando]),
            patch("dotenv.load_dotenv"),
            patch("django.db.backends.signals.connection_created.connect"),
        ):
            return runpy.run_path(proyecto_settings.__file__)

    def test_arranque_sin_url_postgresql_falla(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "Configure DATABASE_URL"):
            self._cargar_settings({})

    def test_sqlite_local_explicito_sin_url(self):
        config = self._cargar_settings({"DEBUG": "1", "AZA_SQLITE_LOCAL": "1"})
        self.assertEqual(config["DATABASES"]["default"]["ENGINE"], "django.db.backends.sqlite3")
        self.assertEqual(config["DATABASES"]["default"]["NAME"], proyecto_settings.BASE_DIR / "db.sqlite3")
        self.assertTrue(config["SECRET_KEY"])

    def test_sqlite_local_y_url_postgresql_son_incompatibles(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "AZA_SQLITE_LOCAL=1 y DATABASE_URL no pueden configurarse a la vez"):
            self._cargar_settings({"DEBUG": "1", "AZA_SQLITE_LOCAL": "1", "DATABASE_URL": self.url_postgresql})

    def test_produccion_rechaza_sqlite_local(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "AZA_SQLITE_LOCAL solo se permite con DEBUG=1"):
            self._cargar_settings({"DEBUG": "0", "SECRET_KEY": self.clave_produccion, "AZA_SQLITE_LOCAL": "1"})

    def test_comando_test_ignora_url_y_usa_sqlite_en_memoria(self):
        entorno = {"DEBUG": "0", "AZA_SQLITE_LOCAL": "1", "DATABASE_URL": self.url_postgresql}
        config = self._cargar_settings(entorno, comando="test")
        self.assertEqual(config["DATABASES"]["default"], {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"})

    def test_url_postgresql_decodifica_clave_y_exige_ssl(self):
        db = proyecto_settings._postgres_database(
            "postgresql://usuario:Clave%40%23%25@pooler.example.invalid:5432/aza%2Ddatos?sslmode=disable",
            "aza",
        )
        self.assertEqual(db["ENGINE"], "django.db.backends.postgresql")
        self.assertEqual(db["NAME"], "aza-datos")
        self.assertEqual(db["PASSWORD"], "Clave@#%")
        self.assertEqual(db["PORT"], 5432)
        self.assertEqual(db["OPTIONS"]["sslmode"], "require")

    def test_rechaza_esquema_public_y_pooler_de_transacciones(self):
        url = "postgresql://usuario:prueba@pooler.example.invalid:{puerto}/postgres"
        with self.assertRaisesMessage(ImproperlyConfigured, "DB_SCHEMA=aza"):
            proyecto_settings._postgres_database(url.format(puerto=5432), "public")
        with self.assertRaisesMessage(ImproperlyConfigured, "Session pooler"):
            proyecto_settings._postgres_database(url.format(puerto=6543), "aza")

    def test_conexion_postgresql_fija_aza_y_se_cierra_si_no_esta_disponible(self):
        conexion = MagicMock(alias="default", vendor="postgresql")
        cursor = conexion.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = (None,)
        with self.assertRaisesMessage(ImproperlyConfigured, "El esquema aza no existe"):
            proyecto_settings._aislar_esquema_postgresql(None, conexion)
        self.assertEqual(cursor.execute.call_args_list, [
            call("SET search_path TO aza"),
            call("SELECT pg_catalog.current_schema()"),
        ])
        conexion.close.assert_called_once_with()

    def test_produccion_arranca_sin_proveedor_y_deshabilita_el_envio(self):
        config = self._cargar_settings({"DEBUG": "0", "SECRET_KEY": self.clave_produccion, "DATABASE_URL": self.url_postgresql})
        self.assertFalse(config["EMAIL_CONFIGURADO"])
        self.assertEqual(config["EMAIL_BACKEND"], "django.core.mail.backends.console.EmailBackend")

    def test_produccion_configura_resend_con_api_key_y_remitente(self):
        entorno = {
            "DEBUG": "0",
            "SECRET_KEY": self.clave_produccion,
            "DATABASE_URL": self.url_postgresql,
            "RESEND_API_KEY": "re_prueba",
            "DEFAULT_FROM_EMAIL": "no-reply@example.org",
        }

        configuracion = self._cargar_settings(entorno)

        self.assertTrue(configuracion["EMAIL_CONFIGURADO"])
        self.assertEqual(
            configuracion["EMAIL_BACKEND"],
            "trefilado.email_backends.ResendEmailBackend",
        )

    def test_produccion_rechaza_secret_key_ausente_o_trivial_sin_imprimirla(self):
        casos = {
            "ausente": None,
            "vacia": "",
            "desarrollo": "aza-clave-local-cambiar-en-produccion",
            "repetitiva": "z" * 64,
            "insegura": f"django-insecure-{self.clave_produccion}",
            "espacio": f"{self.clave_produccion} ",
        }
        for caso, clave in casos.items():
            entorno = {"DEBUG": "0", "DATABASE_URL": self.url_postgresql}
            if clave is not None:
                entorno["SECRET_KEY"] = clave
            with self.subTest(caso=caso):
                with self.assertRaisesMessage(ImproperlyConfigured, "Configure SECRET_KEY") as error:
                    self._cargar_settings(entorno)
                if clave:
                    self.assertNotIn(clave, str(error.exception))

    def test_produccion_usa_smtp_con_starttls(self):
        entorno = {
            "DEBUG": "0",
            "SECRET_KEY": self.clave_produccion,
            "DATABASE_URL": self.url_postgresql,
            "EMAIL_HOST": "smtp.example.invalid",
            "EMAIL_HOST_USER": "usuario",
            "EMAIL_HOST_PASSWORD": "prueba",
            "DEFAULT_FROM_EMAIL": "aza@example.org",
            "EMAIL_PORT": "2525",
        }
        configuracion = self._cargar_settings(entorno)
        self.assertEqual(configuracion["DATABASES"]["default"]["ENGINE"], "django.db.backends.postgresql")
        self.assertEqual(configuracion["SECRET_KEY"], self.clave_produccion)
        self.assertEqual(configuracion["EMAIL_BACKEND"], "django.core.mail.backends.smtp.EmailBackend")
        self.assertTrue(configuracion["EMAIL_CONFIGURADO"])
        self.assertEqual(configuracion["EMAIL_PORT"], 2525)
        self.assertTrue(configuracion["EMAIL_USE_TLS"])

    @override_settings(EMAIL_CONFIGURADO=False)
    @patch("trefilado.services.send_mail")
    def test_correo_no_se_considera_enviado_sin_proveedor(self, enviar):
        self.assertFalse(enviar_correo("admin@example.org", "OTP", "123456"))
        enviar.assert_not_called()

    def test_produccion_acepta_solo_hosts_configurados_y_prefiere_el_origen_canonico(self):
        entorno = {
            "DEBUG": "0",
            "SECRET_KEY": self.clave_produccion,
            "DATABASE_URL": self.url_postgresql,
            "EMAIL_HOST": "smtp.example.invalid",
            "EMAIL_HOST_USER": "usuario",
            "EMAIL_HOST_PASSWORD": "prueba",
            "DEFAULT_FROM_EMAIL": "aza@example.org",
            "ALLOWED_HOSTS": "interfaz.example.org",
            "RENDER_EXTERNAL_URL": "https://aza.example.org",
            "PUBLIC_BASE_URL": "https://portal.example.org/",
        }
        configuracion = self._cargar_settings(entorno)
        self.assertEqual(configuracion["ALLOWED_HOSTS"], ["interfaz.example.org", "aza.example.org", "portal.example.org"])
        self.assertEqual(configuracion["PUBLIC_BASE_URL"], "https://portal.example.org")

    def test_produccion_rechaza_origen_canonico_http(self):
        entorno = {"DEBUG": "0", "SECRET_KEY": self.clave_produccion, "PUBLIC_BASE_URL": "http://portal.example.org"}
        with self.assertRaisesMessage(ImproperlyConfigured, "En producción requiere HTTPS"):
            self._cargar_settings(entorno)


class SQLiteTestRunnerTests(SimpleTestCase):
    @patch("aza_project.test_runner.connections")
    @patch("django.test.runner.DiscoverRunner.run_tests")
    def test_call_command_rechaza_postgresql_antes_de_ejecutar_pruebas(self, ejecutar, conexiones):
        conexiones.settings = {"default": {"ENGINE": "django.db.backends.postgresql"}}
        with self.assertRaisesMessage(CommandError, "Las pruebas requieren SQLite"):
            call_command("test", verbosity=0)
        ejecutar.assert_not_called()

    @patch("aza_project.test_runner.connections")
    @patch("django.test.runner.DiscoverRunner.setup_databases")
    def test_preparacion_directa_rechaza_otro_alias_postgresql(self, preparar, conexiones):
        conexiones.settings = {
            "default": {"ENGINE": "django.db.backends.sqlite3"},
            "postgresql": {"ENGINE": "django.db.backends.postgresql"},
        }
        with self.assertRaisesMessage(CommandError, "Las pruebas requieren SQLite"):
            SQLiteTestRunner().setup_databases()
        preparar.assert_not_called()


class VerificarBaseDatosTests(SimpleTestCase):
    def test_rechaza_sqlite(self):
        salida = StringIO()
        with self.assertRaisesMessage(CommandError, "AZA requiere PostgreSQL"):
            call_command("verificar_base_datos", stdout=salida)
        self.assertEqual(salida.getvalue().splitlines(), ["Motor: sqlite", "Esquema: no aplica"])

    @patch("trefilado.management.commands.verificar_base_datos.connection", vendor="postgresql")
    def test_rechaza_fallback_a_public(self, conexion):
        conexion.cursor.return_value.__enter__.return_value.fetchone.return_value = ("aza", ["aza", "public"])
        with self.assertRaisesMessage(CommandError, "debe usar únicamente el esquema aza"):
            call_command("verificar_base_datos", stdout=StringIO())

    @patch("trefilado.management.commands.verificar_base_datos.connection", vendor="postgresql")
    def test_error_de_conexion_omite_detalles_del_driver(self, conexion):
        conexion.cursor.side_effect = OperationalError("detalle-sensible-de-prueba")
        with self.assertRaisesMessage(CommandError, "No se pudo verificar la conexión") as error:
            call_command("verificar_base_datos", stdout=StringIO())
        self.assertNotIn("detalle-sensible-de-prueba", str(error.exception))

    @patch("trefilado.management.commands.verificar_base_datos.connection", vendor="postgresql")
    def test_muestra_totales_del_esquema_aza(self, conexion):
        conexion.cursor.return_value.__enter__.return_value.fetchone.return_value = ("aza", ["aza"])
        conexion.settings_dict = {
            "HOST": "aws-1-us-east-2.pooler.supabase.com",
            "USER": "usuario.abcdefghijklmnopqrst",
            "PASSWORD": "detalle-sensible-de-prueba",
        }
        salida = StringIO()
        with (
            patch.object(MetricaCaptura.objects, "aggregate", return_value={"total": 5, "con_angulo": 2}),
            patch.object(Usuario.objects, "count", return_value=3),
        ):
            call_command("verificar_base_datos", stdout=salida)
        self.assertEqual(salida.getvalue().splitlines(), [
            "Motor: postgresql", "Esquema: aza", "Proyecto Supabase: abcdefghijklmnopqrst",
            "Capturas: 5 (2 con ángulo)", "Usuarios: 3",
        ])

    @patch("trefilado.management.commands.verificar_base_datos.connection", vendor="postgresql")
    def test_fuera_del_pooler_no_infiere_proyecto_del_usuario(self, conexion):
        conexion.cursor.return_value.__enter__.return_value.fetchone.return_value = ("aza", ["aza"])
        conexion.settings_dict = {"HOST": "postgres.example.invalid", "USER": "usuario.abcdefghijklmnopqrst"}
        salida = StringIO()
        with (
            patch.object(MetricaCaptura.objects, "aggregate", return_value={"total": 0, "con_angulo": 0}),
            patch.object(Usuario.objects, "count", return_value=0),
        ):
            call_command("verificar_base_datos", stdout=salida)
        self.assertIn("Proyecto Supabase: no identificable", salida.getvalue())
        self.assertNotIn("abcdefghijklmnopqrst", salida.getvalue())
