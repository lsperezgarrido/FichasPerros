"""Trabajos de importación largos, ejecutados en un hilo en segundo plano.

La aplicación es local y monousuario: basta un registro en memoria con el
progreso de cada trabajo y la consulta periódica de su estado. Las fotos se
graban por lotes dentro del importador, así que cancelar (o incluso cerrar
la aplicación) no pierde lo ya importado.
"""

from __future__ import annotations

import logging
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import database
import hoja_service
import whatsapp_import

logger = logging.getLogger("fichasperros.importaciones")
ESTADOS_ACTIVOS = {"pendiente", "en curso"}


@dataclass
class TrabajoImportacion:
    id: str
    ruta_zip: Path
    nombre_archivo: str
    estado: str = "pendiente"
    fase: str = "pendiente"
    encontradas: int = 0
    procesadas: int = 0
    nuevas: int = 0
    duplicadas: int = 0
    descartadas: int = 0
    errores: int = 0
    hojas_total: int = 0
    hojas_generadas: int = 0
    ids_nuevas: list[int] = field(default_factory=list)
    documentos: list[str] = field(default_factory=list)
    error: str | None = None
    _cancelar: threading.Event = field(default_factory=threading.Event, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _hojas_creadas: bool = field(default=False, repr=False)

    def estoy_cancelado(self) -> bool:
        return self._cancelar.is_set()

    def solicitar_cancelacion(self) -> None:
        self._cancelar.set()

    def _fijar(self, **valores) -> None:
        with self._lock:
            for campo, valor in valores.items():
                setattr(self, campo, valor)

    def actualizar_progreso(self, resultado: whatsapp_import.ResultadoImportacion) -> None:
        with self._lock:
            self.encontradas = resultado.encontradas
            self.nuevas = resultado.nuevas
            self.duplicadas = resultado.duplicadas
            self.descartadas = resultado.descartadas
            self.errores = resultado.errores
            self.procesadas = (
                self.nuevas + self.duplicadas + self.descartadas + self.errores
            )

    def registrar_resultado(
        self, resultado: whatsapp_import.ResultadoImportacion
    ) -> None:
        """Fija los contadores definitivos: nuevas son las ya grabadas."""
        with self._lock:
            self.encontradas = resultado.encontradas
            self.ids_nuevas = list(resultado.ids_nuevas)
            self.nuevas = len(resultado.ids_nuevas)
            self.duplicadas = resultado.duplicadas
            self.descartadas = resultado.descartadas
            self.errores = resultado.errores
            self.procesadas = (
                self.nuevas + self.duplicadas + self.descartadas + self.errores
            )

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "id": self.id,
                "estado": self.estado,
                "fase": self.fase,
                "nombre_archivo": self.nombre_archivo,
                "encontradas": self.encontradas,
                "procesadas": self.procesadas,
                "nuevas": self.nuevas,
                "duplicadas": self.duplicadas,
                "descartadas": self.descartadas,
                "errores": self.errores,
                "hojas_total": self.hojas_total,
                "hojas_generadas": self.hojas_generadas,
                "error": self.error,
            }


_trabajos: dict[str, TrabajoImportacion] = {}
_registro_lock = threading.Lock()


def registrar(trabajo: TrabajoImportacion) -> TrabajoImportacion:
    with _registro_lock:
        _trabajos[trabajo.id] = trabajo
    return trabajo


def obtener(job_id: str) -> TrabajoImportacion | None:
    with _registro_lock:
        return _trabajos.get(job_id)


def trabajo_activo() -> TrabajoImportacion | None:
    """El trabajo en curso, si lo hay (solo se lanza uno cada vez)."""
    with _registro_lock:
        trabajos = list(_trabajos.values())
    for trabajo in trabajos:
        if trabajo.estado in ESTADOS_ACTIVOS:
            return trabajo
    return None


def nuevo_id() -> str:
    return uuid.uuid4().hex


def limpiar_subidas_huerfanas() -> int:
    """Borra los ZIP subidos de sesiones anteriores que quedaron sin trabajo.

    Al arrancar no hay ningún trabajo en memoria, así que cualquier ZIP en
    ``imports/`` es de una sesión cerrada a mitad de importación.
    """
    directorio = database.DATA_DIR / "imports"
    if not directorio.is_dir():
        return 0
    borrados = 0
    for ruta in directorio.glob("*.zip"):
        ruta.unlink(missing_ok=True)
        borrados += 1
    return borrados


def lanzar(trabajo: TrabajoImportacion) -> TrabajoImportacion:
    registrar(trabajo)
    threading.Thread(
        target=ejecutar,
        args=(trabajo,),
        name=f"fichas-importacion-{trabajo.id[:8]}",
        daemon=True,
    ).start()
    return trabajo


def ejecutar(trabajo: TrabajoImportacion) -> None:
    """Importa las fotos y genera automáticamente los PDF de las hojas."""
    try:
        trabajo._fijar(estado="en curso", fase="importando")
        resultado = whatsapp_import.importar_zip_whatsapp(
            trabajo.ruta_zip,
            progreso=trabajo.actualizar_progreso,
            cancelar=trabajo.estoy_cancelado,
        )
        trabajo.registrar_resultado(resultado)
        if resultado.ids_nuevas:
            trabajo._fijar(fase="hojas")
            hojas = hoja_service.registrar_importacion(resultado.ids_nuevas)
            trabajo._hojas_creadas = True
            trabajo._fijar(hojas_total=len(hojas))
            trabajo._fijar(fase="pdf")
            for indice, hoja_id in enumerate(hojas, start=1):
                if trabajo.estoy_cancelado():
                    raise whatsapp_import.ImportacionCancelada(resultado)
                nombre = hoja_service.generar_pdf_hoja(hoja_id)
                with trabajo._lock:
                    if nombre:
                        trabajo.documentos.append(nombre)
                    trabajo.hojas_generadas = indice
        trabajo._fijar(estado="completada", fase="completada")
    except whatsapp_import.ImportacionCancelada as exc:
        trabajo.registrar_resultado(exc.resultado)
        if trabajo.ids_nuevas and not trabajo._hojas_creadas:
            # Las fotos ya grabadas quedan agrupadas en hojas pendientes.
            try:
                hojas = hoja_service.registrar_importacion(trabajo.ids_nuevas)
                trabajo._hojas_creadas = True
                trabajo._fijar(hojas_total=len(hojas))
            except Exception:
                logger.exception(
                    "No se pudieron crear las hojas de la importación cancelada %s",
                    trabajo.id,
                )
        trabajo._fijar(estado="cancelada", fase="cancelada")
    except whatsapp_import.ImportacionInvalida as exc:
        trabajo._fijar(estado="error", fase="error", error=str(exc))
    except Exception:
        logger.exception("Error inesperado en la importación %s", trabajo.id)
        trabajo._fijar(
            estado="error",
            fase="error",
            error=(
                "No se pudo completar la importación. "
                "Revisa el archivo e inténtalo de nuevo."
            ),
        )
    finally:
        trabajo.ruta_zip.unlink(missing_ok=True)
