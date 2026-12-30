(() => {
    "use strict";

    const seccion = document.getElementById("trabajo-importacion");
    const formulario = document.querySelector(".import-form");
    if (formulario) {
        formulario.addEventListener("submit", () => {
            const boton = formulario.querySelector('button[type="submit"]');
            if (boton) {
                boton.disabled = true;
                boton.textContent = "Subiendo archivo…";
            }
        });
    }
    if (!seccion || !seccion.dataset.trabajoId) {
        return;
    }

    const jobId = seccion.dataset.trabajoId;
    const fase = document.getElementById("trabajo-fase");
    const relleno = document.getElementById("trabajo-barra-relleno");
    const botonCancelar = document.getElementById("trabajo-cancelar");
    const campos = {
        encontradas: document.getElementById("trabajo-encontradas"),
        procesadas: document.getElementById("trabajo-procesadas"),
        nuevas: document.getElementById("trabajo-nuevas"),
        duplicadas: document.getElementById("trabajo-duplicadas"),
        descartadas: document.getElementById("trabajo-descartadas"),
        errores: document.getElementById("trabajo-errores"),
        hojas: document.getElementById("trabajo-hojas"),
    };
    const TERMINALES = new Set(["completada", "cancelada", "error"]);
    if (TERMINALES.has(seccion.dataset.estado)) {
        return;
    }

    function textoFase(estado) {
        switch (estado.fase) {
            case "pendiente":
                return "Preparando importación…";
            case "importando":
                return `Importando fotografías: ${estado.procesadas} de ${estado.encontradas}…`;
            case "hojas":
                return "Creando hojas de fichas…";
            case "pdf":
                return `Generando PDF de las hojas: ${estado.hojas_generadas} de ${estado.hojas_total}…`;
            case "completada":
                return "Importación completada.";
            case "cancelada":
                return "Importación cancelada.";
            case "error":
                return estado.error || "La importación no se pudo completar.";
            default:
                return "Importando…";
        }
    }

    function porcentaje(estado) {
        if (estado.estado === "completada") {
            return 100;
        }
        if (estado.fase === "pdf") {
            const parte = estado.hojas_total
                ? (estado.hojas_generadas / estado.hojas_total) * 10
                : 0;
            return Math.min(100, 90 + parte);
        }
        if (estado.fase === "hojas") {
            return 90;
        }
        if (estado.encontradas > 0) {
            return Math.min(90, (estado.procesadas / estado.encontradas) * 90);
        }
        return 0;
    }

    function renderizar(estado) {
        if (fase) {
            fase.textContent = textoFase(estado);
        }
        if (relleno) {
            relleno.style.width = `${porcentaje(estado)}%`;
        }
        for (const clave of ["encontradas", "procesadas", "nuevas", "duplicadas", "descartadas", "errores"]) {
            if (campos[clave]) {
                campos[clave].textContent = String(estado[clave] ?? 0);
            }
        }
        if (campos.hojas) {
            campos.hojas.textContent = `${estado.hojas_generadas} / ${estado.hojas_total}`;
        }
    }

    let recargando = false;
    async function consultar() {
        try {
            const respuesta = await fetch(`/importar/${jobId}/estado`, { cache: "no-store" });
            if (!respuesta.ok) {
                throw new Error("Sin respuesta del servidor.");
            }
            const estado = await respuesta.json();
            renderizar(estado);
            if (TERMINALES.has(estado.estado)) {
                clearInterval(timer);
                if (!recargando) {
                    recargando = true;
                    window.location.replace(`/?trabajo=${jobId}#trabajo-importacion`);
                }
            }
        } catch (_error) {
            if (fase) {
                fase.textContent = "Esperando al servidor…";
            }
        }
    }

    if (botonCancelar) {
        botonCancelar.addEventListener("click", async () => {
            botonCancelar.disabled = true;
            botonCancelar.textContent = "Cancelando…";
            try {
                const respuesta = await fetch(`/importar/${jobId}/cancelar`, { method: "POST" });
                if (respuesta.ok) {
                    renderizar(await respuesta.json());
                }
            } catch (_error) {
                botonCancelar.disabled = false;
                botonCancelar.textContent = "Cancelar importación";
            }
        });
    }

    const timer = setInterval(consultar, 1000);
    consultar();
})();
