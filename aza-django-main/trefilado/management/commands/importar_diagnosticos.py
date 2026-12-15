"""Importa solo el fotograma seleccionado y el PNG de diagnóstico de cada captura."""
import re
import struct
import zlib
from pathlib import Path

from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError

from trefilado.models import MetricaCaptura


PATRON_CAPTURA = re.compile(
    r"(?P<fecha>\d{4}-\d{2}-\d{2})/Trigger_(?P<trigger>\d+)_(?P<marca>\d{8}_\d{6})/"
    r"(?P<archivo>resultado_analisis\.png|img_(?P<frame>\d+)\.bmp)$",
    re.IGNORECASE,
)
PATRON_JSON = re.compile(
    r"(?P<fecha>\d{4}-\d{2}-\d{2})_Trigger_(?P<trigger>\d+)_(?P<marca>\d{8}_\d{6})_metricas\.json$",
    re.IGNORECASE,
)


def _tamano_zip64(extra, comprimido, original):
    if comprimido != 0xFFFFFFFF and original != 0xFFFFFFFF:
        return comprimido, original
    pos = 0
    while pos + 4 <= len(extra):
        etiqueta, largo = struct.unpack_from("<HH", extra, pos)
        datos = extra[pos + 4:pos + 4 + largo]
        if etiqueta == 0x0001:
            cursor = 0
            if original == 0xFFFFFFFF:
                original = struct.unpack_from("<Q", datos, cursor)[0]
                cursor += 8
            if comprimido == 0xFFFFFFFF:
                comprimido = struct.unpack_from("<Q", datos, cursor)[0]
            return comprimido, original
        pos += 4 + largo
    raise CommandError("El ZIP declara tamaños ZIP64 pero no contiene tamaños extendidos.")


def _leer_archivo_local(flujo):
    inicio = flujo.tell()
    cabecera = flujo.read(30)
    if not cabecera or len(cabecera) < 30 or cabecera[:4] != b"PK\x03\x04":
        return None
    _, flags, metodo, _, _, crc, comprimido, original, largo_nombre, largo_extra = struct.unpack(
        "<HHHHHIIIHH", cabecera[4:]
    )
    nombre = flujo.read(largo_nombre).decode("utf-8", "replace")
    extra = flujo.read(largo_extra)
    comprimido, original = _tamano_zip64(extra, comprimido, original)
    if flags & 0x08:
        raise CommandError(
            f"La entrada {nombre} usa un descriptor de datos ZIP streaming; vuelva a empaquetar el ZIP sin ese modo."
        )
    return inicio, nombre, metodo, crc, comprimido, original


def _descomprimir(metodo, datos):
    if metodo == 0:
        return datos
    if metodo == 8:
        return zlib.decompress(datos, -15)
    raise ValueError(f"Método de compresión ZIP no admitido: {metodo}")


def _campo_disponible(campo):
    return bool(campo.name) and campo.storage.exists(campo.name)


class Command(BaseCommand):
    help = "Vincula los fotogramas seleccionados y gráficos PNG con las capturas importadas."

    def add_arguments(self, parser):
        parser.add_argument("--source", type=Path, required=True, help="Ruta del archivo ZIP de resultados.")

    def handle(self, *args, **options):
        origen = options["source"]
        if not origen.is_file():
            raise CommandError(f"No se encontró el archivo: {origen}")

        metricas = {m.archivo_origen: m for m in MetricaCaptura.objects.all()}
        fotogramas_esperados = {}
        for metrica in metricas.values():
            datos = PATRON_JSON.fullmatch(metrica.archivo_origen)
            frame = metrica.angle_frame if metrica.angle_frame is not None else metrica.first_exit_frame
            if not datos or frame is None:
                continue
            clave = (
                f"{datos['fecha']}/Trigger_{datos['trigger']}_{datos['marca']}/img_{frame:03d}.bmp"
            ).casefold()
            fotogramas_esperados[clave] = metrica

        png_importados = 0
        png_sin_metrica = 0
        frames_importados = 0
        frames_vistos = set()
        imagenes_invalidas = 0

        with origen.open("rb") as flujo:
            while True:
                entrada = _leer_archivo_local(flujo)
                if entrada is None:
                    break
                _, nombre, metodo, crc_esperado, comprimido, original = entrada
                normalizado = nombre.replace("\\", "/")
                datos = PATRON_CAPTURA.search(normalizado)
                metrica = None
                tipo = None
                clave_frame = None
                if datos:
                    if datos["archivo"].lower() == "resultado_analisis.png":
                        tipo = "png"
                        nombre_json = (
                            f"{datos['fecha']}_Trigger_{datos['trigger']}_{datos['marca']}_metricas.json"
                        )
                        metrica = metricas.get(nombre_json)
                        if not metrica:
                            png_sin_metrica += 1
                    else:
                        tipo = "frame"
                        clave_frame = (
                            f"{datos['fecha']}/Trigger_{datos['trigger']}_{datos['marca']}/"
                            f"img_{int(datos['frame']):03d}.bmp"
                        ).casefold()
                        metrica = fotogramas_esperados.get(clave_frame)
                        if metrica:
                            frames_vistos.add(clave_frame)

                if tipo == "png" and metrica and _campo_disponible(metrica.imagen_diagnostico):
                    flujo.seek(comprimido, 1)
                    continue
                if tipo == "frame" and metrica and _campo_disponible(metrica.imagen_muestra):
                    flujo.seek(comprimido, 1)
                    continue
                if not metrica or tipo not in ("png", "frame"):
                    flujo.seek(comprimido, 1)
                    continue

                bloque = flujo.read(comprimido)
                try:
                    contenido = _descomprimir(metodo, bloque)
                    if len(contenido) != original or zlib.crc32(contenido) & 0xFFFFFFFF != crc_esperado:
                        raise ValueError("el tamaño o CRC no coincide")
                except (ValueError, zlib.error) as exc:
                    imagenes_invalidas += 1
                    self.stderr.write(f"Se omite {nombre}: {exc}")
                    continue

                if tipo == "png":
                    nombre_guardado = (
                        f"{datos['fecha']}_trigger_{datos['trigger']}_{datos['marca']}_diagnostico.png"
                    )
                    metrica.imagen_diagnostico.save(nombre_guardado, ContentFile(contenido), save=True)
                    png_importados += 1
                else:
                    nombre_guardado = (
                        f"{datos['fecha']}_trigger_{datos['trigger']}_{datos['marca']}_frame_"
                        f"{int(datos['frame']):03d}.bmp"
                    )
                    metrica.imagen_muestra.save(nombre_guardado, ContentFile(contenido), save=True)
                    frames_importados += 1

        frames_faltantes = len(fotogramas_esperados) - len(frames_vistos)
        self.stdout.write(self.style.SUCCESS(
            f"PNG de diagnóstico: {png_importados} nuevos; sin métrica: {png_sin_metrica}. "
            f"Fotogramas seleccionados: {frames_importados} nuevos; faltantes: {frames_faltantes}. "
            f"Imágenes inválidas: {imagenes_invalidas}."
        ))
