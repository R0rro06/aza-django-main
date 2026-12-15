"""Backend de correo transaccional mediante la API de Resend."""
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend


class EmailDeliveryError(RuntimeError):
    """Error al entregar un mensaje mediante un proveedor de correo."""


class ResendEmailBackend(BaseEmailBackend):
    api_url = "https://api.resend.com/emails"

    def __init__(self, fail_silently=False, **kwargs):
        super().__init__(fail_silently=fail_silently)
        self.api_key = getattr(settings, "RESEND_API_KEY", "").strip()
        self.from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "").strip()

    def send_messages(self, email_messages):
        if not email_messages:
            return 0
        if not self.api_key or not self.from_email:
            raise EmailDeliveryError("Resend requiere RESEND_API_KEY y DEFAULT_FROM_EMAIL.")

        enviados = 0
        for mensaje in email_messages:
            if not mensaje.recipients():
                continue
            try:
                self._enviar_mensaje(mensaje)
            except EmailDeliveryError:
                if not self.fail_silently:
                    raise
                continue
            enviados += 1
        return enviados

    def _enviar_mensaje(self, mensaje):
        datos = {
            "from": mensaje.from_email or self.from_email,
            "to": mensaje.to,
            "subject": mensaje.subject,
        }
        if mensaje.content_subtype == "html":
            datos["html"] = mensaje.body
        else:
            datos["text"] = mensaje.body
        if mensaje.cc:
            datos["cc"] = mensaje.cc
        if mensaje.bcc:
            datos["bcc"] = mensaje.bcc
        if mensaje.reply_to:
            datos["reply_to"] = mensaje.reply_to
        for contenido, tipo in getattr(mensaje, "alternatives", []):
            if tipo == "text/html":
                datos["html"] = contenido
            elif tipo == "text/plain":
                datos["text"] = contenido

        solicitud = Request(
            self.api_url,
            data=json.dumps(datos).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urlopen(solicitud, timeout=10) as respuesta:
                if not 200 <= respuesta.status < 300:
                    raise EmailDeliveryError(f"Resend respondió con HTTP {respuesta.status}.")
                resultado = json.loads(respuesta.read(65536))
        except HTTPError as exc:
            raise EmailDeliveryError(f"Resend rechazó el mensaje (HTTP {exc.code}).") from exc
        except (URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EmailDeliveryError("No se pudo enviar el mensaje mediante Resend.") from exc

        if (
            not isinstance(resultado, dict)
            or not isinstance(resultado.get("id"), str)
            or not resultado["id"]
        ):
            raise EmailDeliveryError("Resend devolvió una respuesta inválida.")
