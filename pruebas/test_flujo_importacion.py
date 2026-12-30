"""Prueba del flujo completo: importar, crear fichas y generar el PDF."""

from __future__ import annotations

import io
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import app  # noqa: E402
import database  # noqa: E402

ZIP = BASE_DIR / "pruebas" / "exportacion_whatsapp_01.zip"
ZIP2 = BASE_DIR / "pruebas" / "exportacion_whatsapp_02.zip"


class FlujoImportacionTests(unittest.TestCase):
    def setUp(self):
        self._originales = (
            database.DATA_DIR,
            database.DB_PATH,
            database.DOCUMENTOS_DIR,
        )
        self.temporal = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporal.cleanup)
        self.addCleanup(self._restaurar)

        base = Path(self.temporal.name)
        database.DATA_DIR = base / "data"
        database.DB_PATH = database.DATA_DIR / "fichas.db"
        database.DOCUMENTOS_DIR = base / "documentos"
        database.init_db()

    def _restaurar(self):
        (
            database.DATA_DIR,
            database.DB_PATH,
            database.DOCUMENTOS_DIR,
        ) = self._originales

    def _importar(self, cliente):
        """Lanza la importación en segundo plano y espera a que termine."""
        respuesta = cliente.post(
            "/importar",
            data={
                "archivo_zip": (
                    io.BytesIO(ZIP.read_bytes()),
                    "exportacion.zip",
                )
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(respuesta.status_code, 302)
        job_id = parse_qs(urlparse(respuesta.headers["Location"]).query)["trabajo"][0]
        estado = self._esperar_trabajo(cliente, job_id)
        self.assertEqual(estado["estado"], "completada", estado)
        return cliente.get(f"/?trabajo={job_id}")

    def _esperar_trabajo(self, cliente, job_id):
        for _ in range(200):
            respuesta = cliente.get(f"/importar/{job_id}/estado")
            self.assertEqual(respuesta.status_code, 200)
            estado = respuesta.get_json()
            if estado["estado"] in {"completada", "error", "cancelada"}:
                return estado
            time.sleep(0.05)
        self.fail(f"La importación {job_id} no terminó a tiempo")

    def _pdfs(self):
        return list(database.DOCUMENTOS_DIR.glob("fichas_*.pdf"))

    def test_importar_crea_fichas_y_pdf_y_reimportar_no_duplica(self):
        with app.app.test_client() as cliente:
            primera = self._importar(cliente)

        self.assertEqual(primera.status_code, 200)
        self.assertEqual(len(database.listar_fichas()), 7)
        self.assertEqual(len(database.listar_hojas()), 2)
        self.assertEqual(len(self._pdfs()), 2)
        self.assertIn(b"PDF generado con 7", primera.data)
        self.assertIn(b"Ver PDF", primera.data)

        with app.app.test_client() as cliente:
            segunda = self._importar(cliente)

        self.assertEqual(segunda.status_code, 200)
        self.assertEqual(len(database.listar_fichas()), 7)
        self.assertEqual(len(database.listar_hojas()), 2)
        self.assertEqual(len(self._pdfs()), 2)
        self.assertNotIn(b"PDF generado con", segunda.data)

    def test_analizar_manifiesto_y_subir_delta(self):
        with app.app.test_client() as cliente:
            self._importar(cliente)  # ZIP1 completo, 7 fotos
            self.assertEqual(len(database.listar_fotos()), 7)

            with zipfile.ZipFile(ZIP2) as archivo:
                infos = [
                    info
                    for info in archivo.infolist()
                    if not info.is_dir()
                    and Path(info.filename).suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
                ]
                entradas = [
                    {
                        "nombre": Path(info.filename).name,
                        "tamano": info.file_size,
                        "crc": info.CRC,
                    }
                    for info in infos
                ]
                analisis = cliente.post("/importar/analizar", json={"entradas": entradas})
                self.assertEqual(analisis.status_code, 200)
                datos = analisis.get_json()
                self.assertEqual(datos["conocidas"], 5)
                self.assertEqual(datos["nuevas"], 3)

                buffer = io.BytesIO()
                with zipfile.ZipFile(buffer, "w") as delta:
                    for indice in datos["indices_nuevas"]:
                        info = infos[indice]
                        delta.writestr(info.filename, archivo.read(info.filename))
                buffer.seek(0)

            self.assertEqual(
                cliente.post("/importar/analizar", json={"entradas": "x"}).status_code,
                400,
            )

            respuesta = cliente.post(
                "/importar/delta",
                data={"archivo_zip": (buffer, "delta.zip")},
                content_type="multipart/form-data",
            )
            self.assertEqual(respuesta.status_code, 201)
            estado = self._esperar_trabajo(cliente, respuesta.get_json()["id"])
            self.assertEqual(estado["estado"], "completada")
            self.assertEqual(estado["nuevas"], 3)
            self.assertEqual(len(database.listar_fotos()), 10)


if __name__ == "__main__":
    unittest.main(verbosity=2)
