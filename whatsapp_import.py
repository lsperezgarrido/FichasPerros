"""Importación segura de fotografías desde exportaciones ZIP de WhatsApp."""

from __future__ import annotations

import hashlib
import io
import sqlite3
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from PIL import Image, ImageOps, UnidentifiedImageError

import database

EXTENSIONES_IMAGEN = {".jpg", ".jpeg", ".png", ".webp"}
FORMATOS_IMAGEN = {"JPEG", "PNG", "WEBP"}

MAX_BYTES_ZIP = 1 * 1024 * 1024 * 1024
MAX_BYTES_ZIP_DESCOMPRIMIDO = 2560 * 1024 * 1024
MAX_ENTRADAS_ZIP = 10000
MAX_ENTRADAS_TOTALES_ZIP = 100000
MAX_BYTES_IMAGEN = 20 * 1024 * 1024
MAX_PIXELES_IMAGEN = 50_000_000
# Copia que se guarda de cada foto: JPEG con el lado mayor limitado a este
# tamaño (de sobra para la foto de la ficha en A4). El hash SHA-256 y el
# CRC/tamaño conservados en BD son los del archivo fuente, no de la copia.
MAX_LADO_COPIA = 1600
CALIDAD_COPIA_JPEG = 85


class ImportacionInvalida(ValueError):
    """El ZIP no es válido o contiene elementos potencialmente peligrosos."""


class ImportacionCancelada(Exception):
    """La importación se canceló a petición del usuario.

    ``resultado`` conserva los contadores y los IDs ya confirmados en la
    base de datos (los lotes ya grabados no se pierden al cancelar).
    """

    def __init__(self, resultado: "ResultadoImportacion"):
        super().__init__("Importación cancelada.")
        self.resultado = resultado


@dataclass
class ResultadoImportacion:
    """Resumen de una importación."""

    encontradas: int = 0
    nuevas: int = 0
    duplicadas: int = 0
    descartadas: int = 0
    errores: int = 0
    ids_nuevas: list[int] = field(default_factory=list)


def analizar_manifiesto(entradas) -> dict:
    """Clasifica las entradas de un ZIP ya conocidas frente a nuevas.

    El navegador puede leer el índice central del ZIP sin subirlo y enviar
    solo este manifiesto (nombre, tamaño y CRC por foto). Se considera
    conocida una foto cuando coinciden tamaño y CRC con una ya importada,
    o nombre y tamaño con una fila antigua aún sin CRC. La
    igualdad definitiva por hash SHA-256 la sigue haciendo el servidor al
    importar el delta.

    Devuelve los índices (en el orden de ``entradas``) que hay que subir.
    """
    if not isinstance(entradas, list):
        raise ImportacionInvalida("El manifiesto no es válido.")
    if len(entradas) > MAX_ENTRADAS_TOTALES_ZIP:
        raise ImportacionInvalida("El ZIP contiene demasiados archivos.")

    conexion = database.get_connection()
    try:
        filas = conexion.execute(
            "SELECT nombre_archivo, tamano_origen, crc_origen FROM fotos"
        ).fetchall()
    finally:
        conexion.close()
    # Coincidir en CRC y tamaño identifica el contenido aunque el archivo
    # venga con otro nombre en una exportación posterior.
    conocidas_exactas = {
        (fila["tamano_origen"], fila["crc_origen"])
        for fila in filas
        if fila["crc_origen"] is not None and fila["tamano_origen"] is not None
    }
    conocidas_probables = {
        (fila["nombre_archivo"], fila["tamano_origen"])
        for fila in filas
        if fila["crc_origen"] is None and fila["tamano_origen"] is not None
    }

    indices_nuevas: list[int] = []
    vistas_nuevas: set[tuple] = set()
    conocidas = 0
    bytes_nuevos = 0
    bytes_imagenes = 0
    for indice, entrada in enumerate(entradas):
        if not isinstance(entrada, dict):
            raise ImportacionInvalida("El manifiesto no es válido.")
        nombre = entrada.get("nombre")
        tamano = entrada.get("tamano")
        crc = entrada.get("crc")
        if (
            not isinstance(nombre, str)
            or not nombre
            or not isinstance(tamano, int)
            or isinstance(tamano, bool)
            or tamano < 0
            or not isinstance(crc, int)
            or isinstance(crc, bool)
            or not 0 <= crc <= 0xFFFFFFFF
        ):
            raise ImportacionInvalida("El manifiesto no es válido.")
        nombre_base = PurePosixPath(nombre.replace("\\", "/")).name
        if not nombre_base:
            raise ImportacionInvalida("El manifiesto no es válido.")
        clave = (tamano, crc)
        bytes_imagenes += tamano
        if clave in conocidas_exactas or (nombre_base, tamano) in conocidas_probables:
            conocidas += 1
            continue
        if clave in vistas_nuevas:
            # Repetida dentro del mismo ZIP: con subir la primera basta.
            conocidas += 1
            continue
        vistas_nuevas.add(clave)
        indices_nuevas.append(indice)
        bytes_nuevos += tamano

    return {
        "total_entradas": len(entradas),
        "conocidas": conocidas,
        "nuevas": len(indices_nuevas),
        "bytes_imagenes": bytes_imagenes,
        "bytes_nuevos": bytes_nuevos,
        "indices_nuevas": indices_nuevas,
    }


def importar_zip_whatsapp(
    origen: str | Path | BinaryIO,
    *,
    progreso=None,
    cancelar=None,
    tamano_lote: int = 100,
) -> ResultadoImportacion:
    """Importa las fotografías nuevas de un ZIP de WhatsApp.

    ``origen`` puede ser una ruta o un archivo binario abierto. Los archivos
    solo se leen del ZIP; nunca se extraen ni se ejecutan sus contenidos.

    ``progreso`` (si se pasa) recibe el ``ResultadoImportacion`` en curso
    tras cada fotografía. ``cancelar`` es un callable sin argumentos que,
    si devuelve ``True``, detiene la importación con
    ``ImportacionCancelada`` conservando lo ya grabado por lotes.
    """
    tamano = _tamano_origen(origen)
    if tamano is not None and tamano > MAX_BYTES_ZIP:
        raise ImportacionInvalida("El archivo ZIP supera el tamaño máximo permitido.")

    try:
        with zipfile.ZipFile(origen) as archivo_zip:
            return _importar_desde_zip(
                archivo_zip,
                progreso=progreso,
                cancelar=cancelar,
                tamano_lote=tamano_lote,
            )
    except zipfile.BadZipFile as exc:
        raise ImportacionInvalida("El archivo no es un ZIP válido.") from exc


def _tamano_origen(origen: str | Path | BinaryIO) -> int | None:
    if isinstance(origen, (str, Path)):
        return Path(origen).stat().st_size
    try:
        posicion = origen.tell()
        origen.seek(0, 2)
        tamano = origen.tell()
        origen.seek(posicion)
        return tamano
    except (AttributeError, OSError):
        return None


def _importar_desde_zip(
    archivo_zip: zipfile.ZipFile,
    *,
    progreso=None,
    cancelar=None,
    tamano_lote: int = 100,
) -> ResultadoImportacion:
    candidatas = _validar_estructura_zip(archivo_zip)
    resultado = ResultadoImportacion()
    fotos_dir = database.DATA_DIR / "fotos"
    fotos_dir.mkdir(parents=True, exist_ok=True)

    conexion = database.get_connection()
    archivos_pendientes: list[Path] = []
    try:
        filas = conexion.execute(
            "SELECT id, nombre_archivo, hash_sha256, tamano_origen, crc_origen "
            "FROM fotos"
        ).fetchall()
        ids_por_hash = {fila["hash_sha256"]: fila["id"] for fila in filas}
        # Foto ya importada reconocible sin leerla: tamaño y CRC del índice
        # del ZIP coinciden con los del archivo fuente guardado.
        conocidas = {
            (fila["crc_origen"], fila["tamano_origen"])
            for fila in filas
            if fila["crc_origen"] is not None and fila["tamano_origen"] is not None
        }
        hashes_vistos: set[str] = set()
        hashes_descartados: set[str] = set()
        registros_pendientes: list[tuple] = []
        resultado.encontradas = len(candidatas)

        def vaciar_lote() -> None:
            """Graba las fotos pendientes del lote actual y suelta sus archivos."""
            if not registros_pendientes:
                return
            with conexion:
                for registro in registros_pendientes:
                    cursor = conexion.execute(
                        "INSERT INTO fotos "
                        "(nombre_archivo, ruta, hash_sha256, tamano_origen, crc_origen) "
                        "VALUES (?, ?, ?, ?, ?)",
                        registro,
                    )
                    resultado.ids_nuevas.append(cursor.lastrowid)
            registros_pendientes.clear()
            archivos_pendientes.clear()

        def procesar(info: zipfile.ZipInfo) -> None:
            if info.file_size > MAX_BYTES_IMAGEN:
                resultado.descartadas += 1
                return
            nombre_original = PurePosixPath(info.filename).name
            if (info.CRC, info.file_size) in conocidas:
                resultado.duplicadas += 1
                return
            try:
                datos = _leer_miembro(archivo_zip, info)
            except Exception:
                resultado.errores += 1
                return
            if datos is None:
                resultado.descartadas += 1
                return

            # El hash manda: una foto ya conocida se descarta como duplicada
            # sin gastar una decodificación Pillow en ella.
            hash_sha256 = hashlib.sha256(datos).hexdigest()
            if hash_sha256 in ids_por_hash or hash_sha256 in hashes_vistos:
                resultado.duplicadas += 1
                # Se aprenden tamaño/CRC de esta entrada para filas antiguas
                # que aún no los tuvieran.
                conexion.execute(
                    "UPDATE fotos SET tamano_origen = COALESCE(tamano_origen, ?), "
                    "crc_origen = COALESCE(crc_origen, ?) WHERE id = ?",
                    (len(datos), info.CRC, ids_por_hash.get(hash_sha256)),
                )
                return
            if hash_sha256 in hashes_descartados:
                resultado.descartadas += 1
                return

            formato = validar_imagen(datos)
            if formato is None:
                resultado.descartadas += 1
                hashes_descartados.add(hash_sha256)
                return

            try:
                nombre_interno, ruta_fisica = guardar_imagen(
                    datos, formato, fotos_dir
                )
            except Exception:
                resultado.errores += 1
                return
            archivos_pendientes.append(ruta_fisica)
            registros_pendientes.append(
                (
                    nombre_original,
                    f"fotos/{nombre_interno}",
                    hash_sha256,
                    len(datos),
                    info.CRC,
                )
            )
            hashes_vistos.add(hash_sha256)
            resultado.nuevas += 1

        for info in candidatas:
            if cancelar is not None and cancelar():
                raise ImportacionCancelada(resultado)
            procesar(info)
            if len(registros_pendientes) >= tamano_lote:
                vaciar_lote()
            if progreso is not None:
                progreso(resultado)
        vaciar_lote()
        return resultado
    except Exception:
        # Solo se borran los archivos del lote sin grabar; los de lotes ya
        # confirmados quedan en disco junto a sus filas.
        for ruta in archivos_pendientes:
            ruta.unlink(missing_ok=True)
        raise
    finally:
        conexion.close()


def _validar_estructura_zip(archivo_zip: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    """Valida el ZIP y devuelve sus entradas de imagen candidatas.

    Los límites de entradas y de tamaño descomprimido se aplican solo a las
    imágenes: los vídeos, audios y demás archivos de la exportación se
    ignoran, pero sus nombres sí se comprueban y hay un tope absoluto de
    entradas totales como guardarraíl del índice.
    """
    infos = archivo_zip.infolist()
    if len(infos) > MAX_ENTRADAS_TOTALES_ZIP:
        raise ImportacionInvalida("El ZIP contiene demasiados archivos.")

    candidatas: list[zipfile.ZipInfo] = []
    total_descomprimido = 0
    for info in infos:
        if not _nombre_seguro(info.filename):
            raise ImportacionInvalida(
                "El ZIP contiene una ruta de archivo no permitida."
            )
        if info.is_dir():
            continue
        if PurePosixPath(info.filename).suffix.lower() not in EXTENSIONES_IMAGEN:
            continue
        candidatas.append(info)
        if len(candidatas) > MAX_ENTRADAS_ZIP:
            raise ImportacionInvalida("El ZIP contiene demasiados archivos.")
        total_descomprimido += info.file_size
        if total_descomprimido > MAX_BYTES_ZIP_DESCOMPRIMIDO:
            raise ImportacionInvalida(
                "El contenido descomprimido del ZIP es demasiado grande."
            )
    return candidatas


def _nombre_seguro(nombre: str) -> bool:
    """Comprueba que el nombre no pueda escapar del directorio de trabajo."""
    if not nombre or "\x00" in nombre or "\\" in nombre:
        return False
    ruta = PurePosixPath(nombre)
    if ruta.is_absolute():
        return False
    if any(parte in {"", ".", ".."} for parte in ruta.parts):
        return False
    if ":" in ruta.parts[0]:
        return False
    return True


def _leer_miembro(archivo_zip: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes | None:
    with archivo_zip.open(info) as archivo:
        datos = archivo.read(MAX_BYTES_IMAGEN + 1)
    if len(datos) > MAX_BYTES_IMAGEN:
        return None
    return datos


def validar_imagen(datos: bytes) -> str | None:
    """Devuelve el formato real de la imagen o ``None`` si no es válida."""
    try:
        with Image.open(io.BytesIO(datos)) as imagen:
            if imagen.format not in FORMATOS_IMAGEN:
                return None
            if imagen.width * imagen.height > MAX_PIXELES_IMAGEN:
                return None
            imagen.load()
            return imagen.format
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


def guardar_imagen(datos: bytes, formato: str, fotos_dir: Path) -> tuple[str, Path]:
    """Guarda una copia JPEG reducida de la imagen, con nombre interno único.

    La copia lleva la orientación EXIF aplicada, el lado mayor limitado a
    ``MAX_LADO_COPIA`` y fondo blanco si la fuente tenía transparencia. Es
    la única copia que se conserva: el hash, tamaño y CRC del archivo
    fuente se guardan en la base de datos para seguir deduplicando.
    """
    while True:
        nombre = f"{uuid.uuid4().hex}.jpg"
        ruta = fotos_dir / nombre
        try:
            with ruta.open("xb") as archivo, Image.open(io.BytesIO(datos)) as imagen:
                imagen = ImageOps.exif_transpose(imagen)
                imagen.thumbnail(
                    (MAX_LADO_COPIA, MAX_LADO_COPIA), Image.Resampling.LANCZOS
                )
                if imagen.mode in {"RGBA", "LA"} or (
                    imagen.mode == "P" and "transparency" in imagen.info
                ):
                    imagen = imagen.convert("RGBA")
                    fondo = Image.new("RGB", imagen.size, "white")
                    fondo.paste(imagen, mask=imagen.getchannel("A"))
                    imagen = fondo
                elif imagen.mode != "RGB":
                    imagen = imagen.convert("RGB")
                imagen.save(
                    archivo, "JPEG", quality=CALIDAD_COPIA_JPEG, optimize=True
                )
        except FileExistsError:
            continue
        except Exception:
            ruta.unlink(missing_ok=True)
            raise
        break
    return nombre, ruta
