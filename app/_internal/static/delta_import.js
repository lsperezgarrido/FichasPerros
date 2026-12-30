(() => {
    "use strict";

    const FIRMA_LOCAL = 0x04034b50;
    const FIRMA_CENTRAL = 0x02014b50;
    const FIRMA_EOCD = 0x06054b50;

    async function leerDirectorioCentral(archivo) {
        const tamano = archivo.size;
        if (!Number.isFinite(tamano) || tamano < 22) {
            throw new Error("El archivo es demasiado pequeño para ser un ZIP");
        }
        const tamanoCola = Math.min(tamano, 65536 + 22);
        const cola = await archivo.slice(tamano - tamanoCola, tamano).arrayBuffer();
        const vistaCola = new DataView(cola);
        let posEocd = -1;
        for (let i = vistaCola.byteLength - 22; i >= 0; i--) {
            if (vistaCola.getUint32(i, true) === FIRMA_EOCD) {
                posEocd = i;
                break;
            }
        }
        if (posEocd < 0) {
            throw new Error("No se encontró el índice del ZIP");
        }
        const total = vistaCola.getUint16(posEocd + 10, true);
        const tamanoCD = vistaCola.getUint32(posEocd + 12, true);
        const offsetCD = vistaCola.getUint32(posEocd + 16, true);
        if (total === 0xffff || tamanoCD === 0xffffffff || offsetCD === 0xffffffff) {
            throw new Error("ZIP64 no soportado en la subida incremental");
        }
        const buffer = await archivo.slice(offsetCD, offsetCD + tamanoCD).arrayBuffer();
        if (buffer.byteLength < tamanoCD) {
            throw new Error("El índice del ZIP está incompleto");
        }
        const vista = new DataView(buffer);
        const decUtf8 = new TextDecoder("utf-8");
        const decLatin1 = new TextDecoder("iso-8859-1");
        const entradas = [];
        let pos = 0;
        for (let n = 0; n < total; n++) {
            if (pos + 46 > vista.byteLength || vista.getUint32(pos, true) !== FIRMA_CENTRAL) {
                throw new Error("El índice del ZIP está dañado");
            }
            const flags = vista.getUint16(pos + 8, true);
            const metodo = vista.getUint16(pos + 10, true);
            const hora = vista.getUint16(pos + 12, true);
            const fecha = vista.getUint16(pos + 14, true);
            const crc = vista.getUint32(pos + 16, true);
            const tamanoComprimido = vista.getUint32(pos + 20, true);
            const tamanoDescomprimido = vista.getUint32(pos + 24, true);
            const lenNombre = vista.getUint16(pos + 28, true);
            const lenExtra = vista.getUint16(pos + 30, true);
            const lenComentario = vista.getUint16(pos + 32, true);
            const offsetLocal = vista.getUint32(pos + 42, true);
            if (
                tamanoComprimido === 0xffffffff
                || tamanoDescomprimido === 0xffffffff
                || offsetLocal === 0xffffffff
            ) {
                throw new Error("ZIP64 no soportado en la subida incremental");
            }
            const finNombre = pos + 46 + lenNombre;
            if (finNombre + lenExtra + lenComentario > vista.byteLength) {
                throw new Error("El índice del ZIP está dañado");
            }
            const nombreBytes = new Uint8Array(buffer.slice(pos + 46, finNombre));
            const nombre = (flags & 0x800 ? decUtf8 : decLatin1).decode(nombreBytes);
            entradas.push({
                nombre,
                nombreBytes,
                flags,
                metodo,
                hora,
                fecha,
                crc,
                tamanoComprimido,
                tamanoDescomprimido,
                offsetLocal,
            });
            pos = finNombre + lenExtra + lenComentario;
        }
        return entradas;
    }

    function esCandidata(entrada) {
        return !entrada.nombre.endsWith("/")
            && /\.(jpe?g|png|webp)$/i.test(entrada.nombre);
    }

    function nombreBase(nombre) {
        const partes = nombre.split("/");
        return partes[partes.length - 1];
    }

    async function leerManifiesto(archivo) {
        const entradas = await leerDirectorioCentral(archivo);
        const candidatas = entradas.filter(esCandidata);
        return {
            entradasCentrales: entradas,
            candidatas,
            manifiesto: candidatas.map((entrada) => ({
                nombre: nombreBase(entrada.nombre),
                tamano: entrada.tamanoDescomprimido,
                crc: entrada.crc,
            })),
        };
    }

    async function datosComprimidos(archivo, entrada) {
        const buffer = await archivo
            .slice(entrada.offsetLocal, entrada.offsetLocal + 30)
            .arrayBuffer();
        if (buffer.byteLength < 30 || new DataView(buffer).getUint32(0, true) !== FIRMA_LOCAL) {
            throw new Error("Una entrada del ZIP está dañada");
        }
        const vista = new DataView(buffer);
        const inicio = entrada.offsetLocal + 30
            + vista.getUint16(26, true)
            + vista.getUint16(28, true);
        if (inicio + entrada.tamanoComprimido > archivo.size) {
            throw new Error("Una entrada del ZIP está dañada");
        }
        return archivo.slice(inicio, inicio + entrada.tamanoComprimido);
    }

    async function construirZipDelta(archivo, seleccionadas) {
        if (seleccionadas.length > 0xffff) {
            throw new Error("Demasiadas entradas para la subida incremental");
        }
        const partes = [];
        const partesCentrales = [];
        let offset = 0;
        for (const entrada of seleccionadas) {
            if (entrada.flags & 0x0001) {
                throw new Error("El ZIP está cifrado");
            }
            const datos = await datosComprimidos(archivo, entrada);
            const flags = entrada.flags & ~0x0008;
            const local = new Uint8Array(30 + entrada.nombreBytes.length);
            const vistaLocal = new DataView(local.buffer);
            vistaLocal.setUint32(0, FIRMA_LOCAL, true);
            vistaLocal.setUint16(4, 20, true);
            vistaLocal.setUint16(6, flags, true);
            vistaLocal.setUint16(8, entrada.metodo, true);
            vistaLocal.setUint16(10, entrada.hora, true);
            vistaLocal.setUint16(12, entrada.fecha, true);
            vistaLocal.setUint32(14, entrada.crc, true);
            vistaLocal.setUint32(18, entrada.tamanoComprimido, true);
            vistaLocal.setUint32(22, entrada.tamanoDescomprimido, true);
            vistaLocal.setUint16(26, entrada.nombreBytes.length, true);
            local.set(entrada.nombreBytes, 30);

            const central = new Uint8Array(46 + entrada.nombreBytes.length);
            const vistaCentral = new DataView(central.buffer);
            vistaCentral.setUint32(0, FIRMA_CENTRAL, true);
            vistaCentral.setUint16(4, 20, true);
            vistaCentral.setUint16(6, 20, true);
            vistaCentral.setUint16(8, flags, true);
            vistaCentral.setUint16(10, entrada.metodo, true);
            vistaCentral.setUint16(12, entrada.hora, true);
            vistaCentral.setUint16(14, entrada.fecha, true);
            vistaCentral.setUint32(16, entrada.crc, true);
            vistaCentral.setUint32(20, entrada.tamanoComprimido, true);
            vistaCentral.setUint32(24, entrada.tamanoDescomprimido, true);
            vistaCentral.setUint16(28, entrada.nombreBytes.length, true);
            vistaCentral.setUint32(42, offset, true);
            central.set(entrada.nombreBytes, 46);

            partes.push(local, datos);
            partesCentrales.push(central);
            offset += local.length + entrada.tamanoComprimido;
        }

        const tamanoCentral = partesCentrales.reduce((total, parte) => total + parte.length, 0);
        const eocd = new Uint8Array(22);
        const vistaEocd = new DataView(eocd.buffer);
        vistaEocd.setUint32(0, FIRMA_EOCD, true);
        vistaEocd.setUint16(8, seleccionadas.length, true);
        vistaEocd.setUint16(10, seleccionadas.length, true);
        vistaEocd.setUint32(12, tamanoCentral, true);
        vistaEocd.setUint32(16, offset, true);
        return new Blob([...partes, ...partesCentrales, eocd], { type: "application/zip" });
    }

    const api = { leerDirectorioCentral, leerManifiesto, construirZipDelta, esCandidata };
    if (typeof window !== "undefined") {
        window.FichasDelta = api;
    }
    if (typeof module !== "undefined" && module.exports) {
        module.exports = api;
    }
    if (typeof document === "undefined") {
        return;
    }

    const formulario = document.querySelector(".import-form");
    const entradaArchivo = document.getElementById("archivo_zip");
    const estadoDelta = document.getElementById("delta-estado");
    if (!formulario || !entradaArchivo) {
        return;
    }

    function formatoMB(bytes) {
        return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    }

    let enCurso = false;
    formulario.addEventListener("submit", async (evento) => {
        if (enCurso) {
            evento.preventDefault();
            return;
        }
        const archivo = entradaArchivo.files && entradaArchivo.files[0];
        if (!archivo) {
            return;
        }
        evento.preventDefault();
        enCurso = true;
        const boton = formulario.querySelector('button[type="submit"]');
        if (boton) {
            boton.disabled = true;
            boton.textContent = "Analizando exportación…";
        }
        try {
            const { candidatas, manifiesto } = await leerManifiesto(archivo);
            const respuestaAnalisis = await fetch("/importar/analizar", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ entradas: manifiesto }),
            });
            const analisis = await respuestaAnalisis.json().catch(() => ({}));
            if (!respuestaAnalisis.ok) {
                throw new Error(analisis.error || "El servidor no pudo analizar el archivo");
            }
            if (estadoDelta) {
                estadoDelta.textContent =
                    `${analisis.total_entradas} fotos en la exportación: `
                    + `${analisis.conocidas} ya importadas, ${analisis.nuevas} nuevas `
                    + `(${formatoMB(analisis.bytes_nuevos)}). Subiendo solo las nuevas…`;
            }
            const seleccionadas = analisis.indices_nuevas.map((indice) => candidatas[indice]);
            const delta = await construirZipDelta(archivo, seleccionadas);
            const datos = new FormData();
            datos.append("archivo_zip", delta, "delta_whatsapp.zip");
            const respuesta = await fetch("/importar/delta", { method: "POST", body: datos });
            const resultado = await respuesta.json().catch(() => ({}));
            if (respuesta.status === 409 && resultado.url) {
                window.location.replace(resultado.url);
                return;
            }
            if (!respuesta.ok) {
                throw new Error(resultado.error || "El servidor no aceptó el archivo");
            }
            window.location.replace(resultado.url);
        } catch (error) {
            if (estadoDelta) {
                estadoDelta.textContent =
                    `No se pudo preparar la subida incremental (${error.message}). `
                    + "Se subirá la exportación completa.";
            }
            formulario.submit();
        }
    });
})();
