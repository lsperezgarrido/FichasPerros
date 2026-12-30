"""Pruebas de la importación de exportaciones ZIP de WhatsApp."""

from __future__ import annotations

import hashlib
import io
import sys
import tempfile
import unittest
import unittest.mock
import zipfile
from pathlib import Path

from PIL import Image

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import database  # noqa: E402
import whatsapp_import  # noqa: E402

ZIP1 = BASE_DIR / "pruebas" / "exportacion_whatsapp_01.zip"
ZIP2 = BASE_DIR / "pruebas" / "exportacion_whatsapp_02.zip"
IMAGENES_ZIP1 = [
    "IMG-20240115-WA0001.jpg",
    "IMG-20240115-WA0002.jpg",
    "IMG-20240115-WA0003.jpg",
    "IMG-20240115-WA0004.jpg",
    "IMG-20240115-WA0005.png",
    "IMG-20240115-WA0006.webp",
    "IMG-20240115-WA0007.jpeg",
]
DUPLICADAS_ZIP2 = [
    ("IMG-20240115-WA0001.jpg", "IMG-20240220-WA0010.jpg"),
    ("IMG-20240115-WA0003.jpg", "IMG-20240220-WA0011.jpg"),
    ("IMG-20240115-WA0005.png", "IMG-20240220-WA0012.png"),
    ("IMG-20240115-WA0006.webp", "IMG-20240220-WA0013.webp"),
    ("IMG-20240115-WA0007.jpeg", "IMG-20240220-WA0014.jpeg"),
]
NUEVAS_ZIP2 = [
    "IMG-20240220-WA0015.jpg",
    "IMG-20240220-WA0016.png",
    "IMG-20240220-WA0017.webp",
]


class ImportacionWhatsAppTests(unittest.TestCase):
    """Comprueba los recuentos, la persistencia y los rechazos de seguridad."""

    def setUp(self):
        self._directorio_original = database.DATA_DIR
        self._db_original = database.DB_PATH
        self.temporal = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporal.cleanup)
        self.addCleanup(self._restaurar_database)

        database.DATA_DIR = Path(self.temporal.name) / "data"
        database.DB_PATH = database.DATA_DIR / "fichas.db"
        database.init_db()
        self.fotos_dir = database.DATA_DIR / "fotos"
        self.hash_zip1_original = hashlib.sha256(ZIP1.read_bytes()).hexdigest()
        self.hash_zip2_original = hashlib.sha256(ZIP2.read_bytes()).hexdigest()

    def _restaurar_database(self):
        database.DATA_DIR = self._directorio_original
        database.DB_PATH = self._db_original

    def _filas(self):
        conexion = database.get_connection()
        try:
            return conexion.execute(
                "SELECT nombre_archivo, ruta, hash_sha256 FROM fotos ORDER BY id"
            ).fetchall()
        finally:
            conexion.close()

    def _contar_fotos(self) -> int:
        conexion = database.get_connection()
        try:
            return conexion.execute("SELECT COUNT(*) FROM fotos").fetchone()[0]
        finally:
            conexion.close()

    def _importar(self, archivo):
        if isinstance(archivo, Path):
            return whatsapp_import.importar_zip_whatsapp(archivo)
        with archivo.open("rb") as manejador:
            return whatsapp_import.importar_zip_whatsapp(manejador)

    def test_ids_nuevas_solo_incluye_fotos_recien_importadas(self):
        primera = self._importar(ZIP1)
        self.assertEqual(len(primera.ids_nuevas), 7)
        self.assertEqual(len(set(primera.ids_nuevas)), 7)

        segunda = self._importar(ZIP1)
        self.assertEqual(segunda.nuevas, 0)
        self.assertEqual(segunda.ids_nuevas, [])

    def test_importar_zip1(self):
        resultado = self._importar(ZIP1)
        self.assertEqual(resultado.encontradas, 7)
        self.assertEqual(resultado.nuevas, 7)
        self.assertEqual(resultado.duplicadas, 0)
        self.assertEqual(resultado.descartadas, 0)
        self.assertEqual(resultado.errores, 0)
        self.assertEqual(self._contar_fotos(), 7)

    def test_reimportar_zip1(self):
        self._importar(ZIP1)
        resultado = self._importar(ZIP1)
        self.assertEqual(resultado.encontradas, 7)
        self.assertEqual(resultado.nuevas, 0)
        self.assertEqual(resultado.duplicadas, 7)
        self.assertEqual(resultado.descartadas, 0)
        self.assertEqual(resultado.errores, 0)
        self.assertEqual(self._contar_fotos(), 7)

    def test_importar_zip2_con_duplicados_y_nuevas(self):
        self._importar(ZIP1)
        resultado = self._importar(ZIP2)
        self.assertEqual(resultado.encontradas, 8)
        self.assertEqual(resultado.nuevas, 3)
        self.assertEqual(resultado.duplicadas, 5)
        self.assertEqual(resultado.descartadas, 0)
        self.assertEqual(resultado.errores, 0)
        self.assertEqual(self._contar_fotos(), 10)

    def test_total_de_diez_fotos_unicas(self):
        for _ in range(2):
            self._importar(ZIP1)
        self._importar(ZIP2)
        self.assertEqual(self._contar_fotos(), 10)
        filas = self._filas()
        self.assertEqual(len({fila["hash_sha256"] for fila in filas}), 10)
        self.assertEqual(len(list(self.fotos_dir.iterdir())), 10)
        self.assertEqual(
            {fila["nombre_archivo"] for fila in filas},
            set(IMAGENES_ZIP1) | set(NUEVAS_ZIP2),
        )
        for fila in filas:
            self.assertTrue(fila["ruta"].startswith("fotos/"))
            self.assertNotEqual(fila["ruta"], fila["nombre_archivo"])

    def test_fotos_guardadas_se_abren_y_conservan_su_hash(self):
        self._importar(ZIP1)
        self._importar(ZIP2)
        filas = self._filas()
        self.assertEqual(len(filas), 10)
        for fila in filas:
            ruta = database.DATA_DIR / fila["ruta"]
            self.assertTrue(ruta.is_file(), ruta)
            # Lo guardado es la copia JPEG reducida; el hash de la fila es
            # el del archivo fuente (comprobado abajo contra los ZIP).
            self.assertEqual(ruta.suffix, ".jpg")
            with Image.open(ruta) as imagen:
                imagen.load()
                self.assertEqual(imagen.format, "JPEG")
                self.assertGreater(imagen.width, 0)
                self.assertGreater(imagen.height, 0)
                self.assertLessEqual(
                    max(imagen.width, imagen.height),
                    whatsapp_import.MAX_LADO_COPIA,
                )

        hashes_origen = set()
        for archivo_zip in (ZIP1, ZIP2):
            with zipfile.ZipFile(archivo_zip) as archivo:
                for nombre in archivo.namelist():
                    if Path(nombre).suffix.lower() in whatsapp_import.EXTENSIONES_IMAGEN:
                        hashes_origen.add(
                            hashlib.sha256(archivo.read(nombre)).hexdigest()
                        )
        self.assertEqual({fila["hash_sha256"] for fila in filas}, hashes_origen)

    def test_copia_reducida_limita_el_lado_mayor(self):
        buffer = io.BytesIO()
        Image.new("RGB", (2000, 1000), "red").save(buffer, "JPEG")
        datos = buffer.getvalue()
        archivo_zip = Path(self.temporal.name) / "grande.jpg.zip"
        with zipfile.ZipFile(archivo_zip, "w") as archivo:
            archivo.writestr("grande.jpg", datos)

        resultado = self._importar(archivo_zip)
        self.assertEqual(resultado.nuevas, 1)
        fila = self._filas()[0]
        self.assertEqual(fila["hash_sha256"], hashlib.sha256(datos).hexdigest())
        with Image.open(database.DATA_DIR / fila["ruta"]) as imagen:
            self.assertEqual(imagen.format, "JPEG")
            self.assertEqual(imagen.size, (1600, 800))

    def test_duplicada_no_pasa_por_validacion(self):
        # ZIP2 trae 5 fotos ya importadas con otro nombre: se reconocen por
        # hash sin decodificarlas; solo se validan las 3 nuevas.
        self._importar(ZIP1)
        with unittest.mock.patch.object(
            whatsapp_import, "validar_imagen", wraps=whatsapp_import.validar_imagen
        ) as validar:
            resultado = self._importar(ZIP2)
        self.assertEqual(resultado.duplicadas, 5)
        self.assertEqual(resultado.nuevas, 3)
        self.assertEqual(validar.call_count, 3)

    def test_cancelacion_conserva_los_lotes_grabados(self):
        # Con lotes de 2, al cancelar tras la tercera foto solo quedan
        # grabadas las dos primeras; el archivo del lote sin grabar se borra.
        cancelar = []
        def progreso(resultado):
            if resultado.nuevas >= 3:
                cancelar.append(True)

        with self.assertRaises(whatsapp_import.ImportacionCancelada) as ctx:
            whatsapp_import.importar_zip_whatsapp(
                ZIP1,
                progreso=progreso,
                cancelar=lambda: bool(cancelar),
                tamano_lote=2,
            )
        self.assertEqual(len(ctx.exception.resultado.ids_nuevas), 2)
        self.assertEqual(self._contar_fotos(), 2)
        self.assertEqual(len(list(self.fotos_dir.iterdir())), 2)

    def test_analizar_manifiesto_clasifica_conocidas_y_nuevas(self):
        self._importar(ZIP1)
        # Fila antigua sin CRC: coincide por nombre y tamaño.
        conexion = database.get_connection()
        try:
            with conexion:
                conexion.execute(
                    "INSERT INTO fotos (nombre_archivo, ruta, hash_sha256, tamano_origen) "
                    "VALUES (?, ?, ?, ?)",
                    ("antigua.jpg", "fotos/antigua.jpg", "hash-antigua", 555),
                )
        finally:
            conexion.close()
        with zipfile.ZipFile(ZIP1) as archivo:
            info = archivo.getinfo(IMAGENES_ZIP1[0])
        resultado = whatsapp_import.analizar_manifiesto(
            [
                {"nombre": info.filename, "tamano": info.file_size, "crc": info.CRC},
                {"nombre": "antigua.jpg", "tamano": 555, "crc": 12345},
                {"nombre": "nueva.jpg", "tamano": 123, "crc": 999},
                {"nombre": "nueva.jpg", "tamano": 123, "crc": 999},
            ]
        )
        self.assertEqual(resultado["total_entradas"], 4)
        self.assertEqual(resultado["conocidas"], 3)
        self.assertEqual(resultado["nuevas"], 1)
        self.assertEqual(resultado["indices_nuevas"], [2])
        self.assertEqual(resultado["bytes_nuevos"], 123)

    def test_analizar_manifiesto_rechaza_entradas_invalidas(self):
        for entradas in (
            "no-es-una-lista",
            [{"nombre": "x.jpg"}],
            [{"nombre": "x.jpg", "tamano": -1, "crc": 0}],
            [{"nombre": "x.jpg", "tamano": True, "crc": 0}],
            [{"nombre": "x.jpg", "tamano": 1, "crc": 0x100000000}],
        ):
            with self.assertRaises(whatsapp_import.ImportacionInvalida):
                whatsapp_import.analizar_manifiesto(entradas)

    def test_limites_solo_cuentan_imagenes(self):
        def info(nombre, tamano):
            entrada = zipfile.ZipInfo(nombre)
            entrada.file_size = tamano
            return entrada

        class ArchivoStub:
            def __init__(self, infos):
                self._infos = infos

            def infolist(self):
                return self._infos

        # Mucho vídeo/audio no cuenta para los límites de imágenes.
        infos = [info("video.mp4", 3_000_000_000)]
        infos += [info(f"audio{i}.opus", 100_000) for i in range(20000)]
        infos.append(info("foto.jpg", 1000))
        candidatas = whatsapp_import._validar_estructura_zip(ArchivoStub(infos))
        self.assertEqual(len(candidatas), 1)

        demasiadas = [info(f"foto{i}.jpg", 1000) for i in range(10001)]
        with self.assertRaises(whatsapp_import.ImportacionInvalida):
            whatsapp_import._validar_estructura_zip(ArchivoStub(demasiadas))

    def test_los_zip_originales_no_se_modifican(self):
        self._importar(ZIP1)
        self._importar(ZIP2)
        self.assertEqual(
            hashlib.sha256(ZIP1.read_bytes()).hexdigest(), self.hash_zip1_original
        )
        self.assertEqual(
            hashlib.sha256(ZIP2.read_bytes()).hexdigest(), self.hash_zip2_original
        )

        with zipfile.ZipFile(ZIP1) as archivo1, zipfile.ZipFile(ZIP2) as archivo2:
            for nombre1, nombre2 in DUPLICADAS_ZIP2:
                self.assertEqual(archivo1.read(nombre1), archivo2.read(nombre2))

    def test_zip_slip_se_rechaza_sin_importar(self):
        archivo_malicioso = Path(self.temporal.name) / "malicioso.zip"
        with zipfile.ZipFile(archivo_malicioso, "w") as archivo:
            archivo.writestr("chat.txt", "exportación")
            with zipfile.ZipFile(ZIP1) as original:
                imagen = original.read(IMAGENES_ZIP1[0])
            archivo.writestr("../fuera.jpg", imagen)

        with self.assertRaises(whatsapp_import.ImportacionInvalida):
            whatsapp_import.importar_zip_whatsapp(archivo_malicioso)
        self.assertEqual(self._contar_fotos(), 0)
        if self.fotos_dir.exists():
            self.assertEqual(len(list(self.fotos_dir.iterdir())), 0)
        self.assertFalse((Path(self.temporal.name) / "fuera.jpg").exists())

    def test_archivo_que_no_es_zip_se_rechaza(self):
        falso_zip = Path(self.temporal.name) / "falso.zip"
        falso_zip.write_text("esto no es un ZIP", encoding="utf-8")
        with self.assertRaises(whatsapp_import.ImportacionInvalida):
            whatsapp_import.importar_zip_whatsapp(falso_zip)
        self.assertEqual(self._contar_fotos(), 0)

    def test_imagen_invalida_se_descarta_sin_cambios(self):
        archivo_invalido = Path(self.temporal.name) / "imagen_invalida.zip"
        with zipfile.ZipFile(archivo_invalido, "w") as archivo:
            archivo.writestr("chat.txt", "exportación")
            archivo.writestr("falsa.jpg", b"contenido que no es una imagen")

        resultado = whatsapp_import.importar_zip_whatsapp(archivo_invalido)
        self.assertEqual(resultado.encontradas, 1)
        self.assertEqual(resultado.nuevas, 0)
        self.assertEqual(resultado.duplicadas, 0)
        self.assertEqual(resultado.descartadas, 1)
        self.assertEqual(resultado.errores, 0)
        self.assertEqual(self._contar_fotos(), 0)
        self.assertEqual(len(list(self.fotos_dir.iterdir())), 0)

    def test_imagen_demasiado_grande_se_descarta_sin_cambios(self):
        archivo_grande = Path(self.temporal.name) / "imagen_grande.zip"
        datos = b"\x00" * (whatsapp_import.MAX_BYTES_IMAGEN + 1)
        with zipfile.ZipFile(archivo_grande, "w", zipfile.ZIP_DEFLATED) as archivo:
            archivo.writestr("chat.txt", "exportación")
            archivo.writestr("demasiado_grande.jpg", datos)

        resultado = whatsapp_import.importar_zip_whatsapp(archivo_grande)
        self.assertEqual(resultado.encontradas, 1)
        self.assertEqual(resultado.nuevas, 0)
        self.assertEqual(resultado.descartadas, 1)
        self.assertEqual(self._contar_fotos(), 0)
        self.assertEqual(len(list(self.fotos_dir.iterdir())), 0)

    def test_zip_sin_imagenes_devuelve_ceros(self):
        solo_chat = Path(self.temporal.name) / "solo_chat.zip"
        with zipfile.ZipFile(solo_chat, "w") as archivo:
            archivo.writestr("chat.txt", "sin fotografías")
            archivo.writestr("audio.opus", b"OggS")
        resultado = whatsapp_import.importar_zip_whatsapp(solo_chat)
        self.assertEqual(resultado.encontradas, 0)
        self.assertEqual(resultado.nuevas, 0)
        self.assertEqual(self._contar_fotos(), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
