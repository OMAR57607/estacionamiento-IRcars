"""
Análisis de salud del repositorio.

Responde una pregunta que las pruebas no hacen: además de que el código haga
lo que debe, ¿está el repositorio en buen estado para seguir operando? Lo
corre el flujo «Salud del repositorio» en cada propuesta de cambio y cada
semana, y también se puede correr a mano:

    python scripts/salud_repo.py                # resumen en la terminal
    python scripts/salud_repo.py --estricto     # sale con error si hay avisos

Cinco revisiones, cada una independiente de las demás:

1. **Cobertura de pruebas.** Qué parte del código ejercitan las pruebas.
2. **Dependencias vulnerables.** Vulnerabilidades publicadas para las
   versiones fijadas en los `requirements` (pip-audit).
3. **Seguridad del código.** Patrones riesgosos en el código propio (bandit).
4. **Configuración de producción.** `manage.py check --deploy` con los
   ajustes con que corre el servicio.
5. **Dependencias desactualizadas.** Qué hay más nuevo de lo que se fijó.
   Solo informa: quedarse atrás no es un defecto hasta que hay una
   vulnerabilidad, y eso ya lo dice la revisión 2.

**Por ahora solo avisa.** El flujo nunca se pone en rojo por esto: el
repositorio arranca con avisos pendientes y bloquear desde el primer día
obligaría a resolverlos todos antes de poder fusionar cualquier otra cosa.
`--estricto` existe para endurecerlo cuando el repositorio esté limpio.

Las migraciones faltantes no se revisan aquí: ya las bloquea el flujo de
pruebas, y repetirlas solo duplicaría el aviso.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent

# Debajo de este porcentaje la cobertura se marca como aviso. Se fija un poco
# por debajo de la actual para que el aviso señale una caída, no el estado de
# hoy. Configurable sin tocar el código.
COBERTURA_MINIMA = float(os.environ.get("SALUD_COBERTURA_MINIMA", "85"))

ARCHIVOS_REQUISITOS = ("requirements.txt", "requirements-build.txt")
CODIGO_PROPIO = ("apps", "config", "scripts")
EXCLUIDOS_DEL_ANALISIS = "*/tests/*,*/migrations/*"

OK, AVISO, ERROR = "ok", "aviso", "error"
ICONO = {OK: "✅", AVISO: "⚠️", ERROR: "❌"}


@dataclass
class Resultado:
    """Lo que devuelve cada revisión: un veredicto, una línea y el detalle."""

    nombre: str
    estado: str
    resumen: str
    detalle: list[str] = field(default_factory=list)


def _correr(comando: list[str], *, entorno: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        comando,
        cwd=RAIZ,
        capture_output=True,
        text=True,
        env={**os.environ, **(entorno or {})},
    )


def _tabla(encabezados: list[str], filas: list[list[str]]) -> list[str]:
    lineas = [
        "| " + " | ".join(encabezados) + " |",
        "|" + "|".join("---" for _ in encabezados) + "|",
    ]
    lineas += ["| " + " | ".join(str(c) for c in fila) + " |" for fila in filas]
    return lineas


def _paquetes_fijados() -> set[str]:
    """Nombres de los paquetes que el repositorio fija, normalizados."""
    nombres = set()
    for archivo in ARCHIVOS_REQUISITOS:
        ruta = RAIZ / archivo
        if not ruta.exists():
            continue
        for linea in ruta.read_text(encoding="utf-8").splitlines():
            coincidencia = re.match(r"\s*([A-Za-z0-9_.\-]+)(\[[^\]]*\])?\s*==", linea)
            if coincidencia:
                nombres.add(_normalizar(coincidencia.group(1)))
    return nombres


def _normalizar(nombre: str) -> str:
    """Normalización de PEP 503: `Django`, `django` y `django_` son el mismo."""
    return re.sub(r"[-_.]+", "-", nombre).lower()


# --- 1. Cobertura -----------------------------------------------------------


def revisar_cobertura(directorio: Path) -> Resultado:
    nombre = "Cobertura de pruebas"
    datos = directorio / ".coverage"
    pruebas = _correr(
        [
            sys.executable, "-m", "coverage", "run", f"--data-file={datos}",
            "--source=apps,config", f"--omit={EXCLUIDOS_DEL_ANALISIS}",
            "-m", "pytest", "-q", "-p", "no:warnings", "-p", "no:cacheprovider",
        ]
    )
    if pruebas.returncode != 0:
        cola = pruebas.stdout.strip().splitlines()[-15:]
        return Resultado(
            nombre, ERROR, "Las pruebas fallaron: la cobertura no es medible.",
            ["```", *cola, "```"],
        )

    salida_json = directorio / "cobertura.json"
    _correr([sys.executable, "-m", "coverage", "json", f"--data-file={datos}",
             "-o", str(salida_json), "-q"])
    reporte = json.loads(salida_json.read_text())
    total = reporte["totals"]["percent_covered"]

    # Los cinco archivos con menos cobertura: es por donde conviene empezar.
    archivos = sorted(
        (
            (ruta, info["summary"]["percent_covered"], info["summary"]["missing_lines"])
            for ruta, info in reporte["files"].items()
            if info["summary"]["num_statements"]
        ),
        key=lambda fila: fila[1],
    )[:5]
    detalle = _tabla(
        ["Archivo con menos cobertura", "Cobertura", "Líneas sin probar"],
        [[f"`{ruta}`", f"{cobertura:.0f} %", sin_probar] for ruta, cobertura, sin_probar in archivos],
    )
    estado = OK if total >= COBERTURA_MINIMA else AVISO
    return Resultado(
        nombre, estado, f"{total:.1f} % (mínimo esperado: {COBERTURA_MINIMA:.0f} %).", detalle
    )


# --- 2. Dependencias vulnerables ---------------------------------------------


def _version(texto: str):
    from packaging.version import InvalidVersion, Version

    try:
        return Version(texto)
    except InvalidVersion:
        return None


def revisar_vulnerabilidades(directorio: Path) -> Resultado:
    nombre = "Dependencias vulnerables"
    por_paquete: dict[tuple[str, str], dict] = {}
    for archivo in ARCHIVOS_REQUISITOS:
        if not (RAIZ / archivo).exists():
            continue
        salida = directorio / f"pip-audit-{archivo}.json"
        auditoria = _correr(
            [sys.executable, "-m", "pip_audit", "-r", archivo, "-f", "json",
             "-o", str(salida), "--progress-spinner", "off"]
        )
        # pip-audit sale con 1 cuando encuentra vulnerabilidades: eso no es un
        # fallo de la herramienta. Sin archivo de salida, sí lo es.
        if not salida.exists():
            return Resultado(
                nombre, ERROR, f"pip-audit no pudo revisar `{archivo}`.",
                ["```", *auditoria.stderr.strip().splitlines()[-10:], "```"],
            )
        for dependencia in json.loads(salida.read_text())["dependencies"]:
            if not dependencia.get("vulns"):
                continue
            clave = (dependencia["name"], dependencia["version"])
            registro = por_paquete.setdefault(clave, {"ids": set(), "corrige": None})
            actual = _version(dependencia["version"])
            for vulnerabilidad in dependencia["vulns"]:
                # La misma vulnerabilidad llega con su identificador y sus
                # alias (PYSEC, CVE, GHSA): se cuenta una sola vez.
                identificadores = {vulnerabilidad["id"], *vulnerabilidad.get("aliases", [])}
                if registro["ids"] & identificadores:
                    continue
                registro["ids"].add(vulnerabilidad["id"])
                # De sus versiones corregidas, la más baja que es posterior a
                # la instalada; el paquete queda limpio en la mayor de ellas.
                candidatas = [
                    v for v in (_version(f) for f in vulnerabilidad.get("fix_versions", []))
                    if v is not None and (actual is None or v > actual)
                ]
                if candidatas:
                    minima = min(candidatas)
                    if registro["corrige"] is None or minima > registro["corrige"]:
                        registro["corrige"] = minima

    if not por_paquete:
        return Resultado(nombre, OK, "Sin vulnerabilidades conocidas en las versiones fijadas.")

    total = sum(len(r["ids"]) for r in por_paquete.values())
    filas = [
        [f"`{paquete}`", version, len(r["ids"]), str(r["corrige"]) if r["corrige"] else "sin corrección publicada"]
        for (paquete, version), r in sorted(por_paquete.items(), key=lambda item: -len(item[1]["ids"]))
    ]
    return Resultado(
        nombre, AVISO,
        f"{total} vulnerabilidades conocidas en {len(por_paquete)} paquete(s).",
        _tabla(["Paquete", "Versión fijada", "Vulnerabilidades", "Limpio desde"], filas)
        + ["", "Actualizar exige probar la aplicación con la versión nueva: "
               "un salto de versión mayor (Django 5 → 6) puede requerir cambios."],
    )


# --- 3. Seguridad del código -------------------------------------------------


def revisar_codigo(directorio: Path) -> Resultado:
    nombre = "Seguridad del código"
    salida = directorio / "bandit.json"
    _correr(
        [sys.executable, "-m", "bandit", "-q", "-r", *CODIGO_PROPIO,
         "-x", EXCLUIDOS_DEL_ANALISIS, "-f", "json", "-o", str(salida)]
    )
    if not salida.exists():
        return Resultado(nombre, ERROR, "bandit no pudo analizar el código.")
    hallazgos = json.loads(salida.read_text())["results"]
    # Severidad baja se omite del veredicto: en esta base es casi siempre
    # `assert` o `subprocess` en scripts propios, y llenaría el aviso de ruido.
    relevantes = [h for h in hallazgos if h["issue_severity"] in ("MEDIUM", "HIGH")]
    if not relevantes:
        return Resultado(
            nombre, OK,
            f"Sin hallazgos de severidad media o alta ({len(hallazgos)} de severidad baja).",
        )
    filas = [
        [h["issue_severity"].lower(), h["test_id"], f"`{h['filename']}:{h['line_number']}`", h["issue_text"]]
        for h in relevantes
    ]
    return Resultado(
        nombre, AVISO, f"{len(relevantes)} hallazgo(s) de severidad media o alta.",
        _tabla(["Severidad", "Regla", "Dónde", "Qué"], filas)
        + ["", "Un falso positivo revisado se marca en la línea con `# nosec <regla>` "
               "y un comentario que explique por qué es seguro."],
    )


# --- 4. Configuración de producción -----------------------------------------


def revisar_despliegue(directorio: Path) -> Resultado:
    nombre = "Configuración de producción"
    # Ajustes de producción con una clave aleatoria de un solo uso: con una
    # clave fija y corta, Django avisaría de una debilidad que en el servidor
    # real no existe.
    entorno = {
        "DJANGO_DEBUG": "False",
        "DJANGO_SECRET_KEY": secrets.token_urlsafe(50),
        "DJANGO_ALLOWED_HOSTS": "caja.example.com",
        "DATABASE_URL": f"sqlite:///{directorio / 'despliegue.sqlite3'}",
    }
    revision = _correr(
        [sys.executable, "manage.py", "check", "--deploy", "--fail-level", "WARNING"],
        entorno=entorno,
    )
    salida = (revision.stdout + revision.stderr).strip().splitlines()
    if revision.returncode == 0:
        return Resultado(nombre, OK, "`check --deploy` sin observaciones.")
    return Resultado(
        nombre, AVISO, "`check --deploy` tiene observaciones.",
        ["```", *salida[-20:], "```"],
    )


# --- 5. Dependencias desactualizadas ----------------------------------------


def revisar_actualizaciones(_directorio: Path) -> Resultado:
    nombre = "Dependencias desactualizadas"
    listado = _correr([sys.executable, "-m", "pip", "list", "--outdated", "--format=json"])
    if listado.returncode != 0:
        return Resultado(nombre, OK, "No se pudo consultar (sin efecto en el veredicto).")
    fijados = _paquetes_fijados()
    atrasados = [
        p for p in json.loads(listado.stdout or "[]") if _normalizar(p["name"]) in fijados
    ]
    if not atrasados:
        return Resultado(nombre, OK, "Todas las dependencias fijadas están en su última versión.")

    def es_mayor(paquete) -> bool:
        actual, nueva = _version(paquete["version"]), _version(paquete["latest_version"])
        return bool(actual and nueva and nueva.major > actual.major)

    filas = [
        [f"`{p['name']}`", p["version"], p["latest_version"], "sí" if es_mayor(p) else "no"]
        for p in sorted(atrasados, key=lambda p: p["name"].lower())
    ]
    # Informativo: un paquete viejo sin vulnerabilidades no es un defecto.
    return Resultado(
        nombre, OK, f"{len(atrasados)} con versión más nueva disponible (informativo).",
        _tabla(["Paquete", "Fijada", "Última", "Cambio mayor"], filas),
    )


# --- Informe -----------------------------------------------------------------

REVISIONES = (
    revisar_cobertura,
    revisar_vulnerabilidades,
    revisar_codigo,
    revisar_despliegue,
    revisar_actualizaciones,
)


def _informe(resultados: list[Resultado]) -> str:
    lineas = ["# Salud del repositorio", ""]
    lineas += _tabla(
        ["", "Revisión", "Resultado"],
        [[ICONO[r.estado], r.nombre, r.resumen] for r in resultados],
    )
    for resultado in resultados:
        if resultado.detalle:
            lineas += ["", f"## {ICONO[resultado.estado]} {resultado.nombre}", "", *resultado.detalle]
    lineas += [
        "",
        "_Este análisis solo avisa: no bloquea la fusión. "
        "Se corre a mano con `python scripts/salud_repo.py`._",
    ]
    return "\n".join(lineas) + "\n"


def _anotar_en_github(resultados: list[Resultado]) -> None:
    """Avisos visibles en la propuesta de cambio, sin poner el flujo en rojo."""
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    for resultado in resultados:
        if resultado.estado != OK:
            print(f"::warning title=Salud: {resultado.nombre}::{resultado.resumen}")


def main(argumentos: list[str] | None = None) -> int:
    lector = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    lector.add_argument(
        "--estricto", action="store_true",
        help="Sale con error si alguna revisión deja un aviso o un error.",
    )
    lector.add_argument(
        "--directorio", type=Path,
        help="Dónde dejar los reportes de cada herramienta (por omisión, uno temporal).",
    )
    opciones = lector.parse_args(argumentos)

    directorio = opciones.directorio or Path(tempfile.mkdtemp(prefix="salud-"))
    directorio.mkdir(parents=True, exist_ok=True)

    resultados = []
    for revision in REVISIONES:
        try:
            resultados.append(revision(directorio))
        except Exception as exc:  # noqa: BLE001 — una revisión rota no tumba las demás
            nombre = revision.__name__.removeprefix("revisar_").replace("_", " ").capitalize()
            resultados.append(Resultado(nombre, ERROR, f"La revisión falló: {exc}"))

    informe = _informe(resultados)
    (directorio / "salud.md").write_text(informe, encoding="utf-8")
    resumen_github = os.environ.get("GITHUB_STEP_SUMMARY")
    if resumen_github:
        with open(resumen_github, "a", encoding="utf-8") as destino:
            destino.write(informe)
    print(informe)
    _anotar_en_github(resultados)

    if opciones.estricto and any(r.estado != OK for r in resultados):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
