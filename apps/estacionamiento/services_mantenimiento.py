"""
Capa de aplicación: mantenimiento de los datos.

Existe por una necesidad concreta y acotada: tras las pruebas de instalación,
la base queda con boletos, turnos y precios que no corresponden a ninguna
operación real. Dejarlos ahí envenena el primer corte de caja y cualquier
reporte posterior, porque nadie distingue después un cobro de prueba de uno de
verdad.

Tres decisiones gobiernan este módulo:

* **Se respalda antes de borrar.** La copia se hace con la API de respaldo de
  SQLite y no copiando el archivo: en modo WAL hay escrituras que todavía
  viven en el diario, de modo que una copia a lo bruto puede salir incompleta
  justo cuando más falta hace. El respaldo convierte una acción irreversible
  en una reversible, que es lo que se le debe exigir a un botón que borra.

* **Se borra todo o no se borra nada.** Los folios referencian turnos y
  tarifas con `PROTECT`, así que el orden importa y un borrado a medias
  dejaría la base en un estado que la aplicación no sabe interpretar.

* **Nunca se tocan los operadores.** Son la identidad con la que se firma cada
  movimiento y la única pieza cuya pérdida obliga a reinstalar. El precio
  vigente tampoco se toca: sin él la caseta no puede ni abrir.

* **Las pensiones se conservan, pero sin pagar.** Sus pagos son dinero de
  los turnos y se van con ellos. El cliente —nombre, placa, teléfono— se
  queda: si era real, volver a darlo de alta cuesta más que cobrarle; si era
  de prueba, se da de baja a mano. Su vigencia se vacía, porque sin pago que
  la respalde sería una estancia gratis.

Está pensado para retirarse cuando la operación madure —el dueño lo usa
mientras atiende él mismo la caseta—, y por eso vive en su propio archivo en
lugar de repartido entre los servicios existentes.
"""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from .domain.exceptions import ErrorConfiguracion
from .models import (
    AjusteCorte,
    EstadoFolio,
    EstadoTurno,
    Folio,
    PagoPension,
    Pension,
    RentaLocker,
    Tarifa,
    Turno,
)

logger = logging.getLogger(__name__)


def resumen_movimientos() -> dict:
    """
    Qué hay ahora mismo en la base, para enseñarlo antes de borrar nada.

    Un diálogo de borrado que no dice cuántas cosas se va a llevar obliga a
    confiar a ciegas; con las cifras delante, un número inesperado detiene al
    usuario a tiempo.
    """
    return {
        "folios": Folio.objects.count(),
        "folios_abiertos": Folio.objects.filter(estado=EstadoFolio.ABIERTO).count(),
        "turnos": Turno.objects.count(),
        "turnos_abiertos": Turno.objects.filter(estado=EstadoTurno.ABIERTO).count(),
        "rentas_locker": RentaLocker.objects.count(),
        "pagos_pension": PagoPension.objects.count(),
        "ajustes": AjusteCorte.objects.count(),
        "pensiones_pagadas": Pension.objects.filter(vigente_hasta__isnull=False).count(),
        "precios": Tarifa.objects.count(),
        "precios_historicos": Tarifa.objects.filter(activa=False).count(),
    }


def respaldar_base(destino: Path | None = None) -> Path | None:
    """
    Copia consistente de la base, junto al archivo original.

    Devuelve la ruta del respaldo, o `None` si el motor no es SQLite —en el
    servidor el respaldo es responsabilidad de la infraestructura, no de una
    pantalla de caja—.

    Se usa `Connection.backup` y no `shutil.copy` a propósito: con el diario
    WAL activo, parte de lo escrito recientemente está fuera del archivo
    principal, y una copia plana lo perdería sin avisar.

    Llamarla dentro de una transacción es un error en cualquier motor, no solo
    en SQLite: la regla de uso es la misma aunque en PostgreSQL no haya copia
    que hacer.
    """
    # La API de respaldo de SQLite reintenta en bucle mientras la base de
    # origen esté bloqueada, y una transacción abierta la bloquea: dentro de
    # un `atomic` esto no fallaría, se quedaría colgado para siempre. Más vale
    # un error que lo diga que una aplicación congelada sin explicación.
    #
    # Se comprueba antes que el motor a propósito. Si solo se exigiera en
    # SQLite, un llamado mal colocado pasaría inadvertido en el servidor y en
    # las pruebas contra PostgreSQL, y aparecería como un cuelgue justo en la
    # instalación local de la caseta, que es donde el respaldo sí se hace.
    if connection.in_atomic_block:
        raise ErrorConfiguracion(
            "El respaldo no puede hacerse dentro de una transacción abierta. "
            "Debe ejecutarse antes de empezar a borrar."
        )

    if connection.vendor != "sqlite":
        return None

    if destino is None:
        origen = Path(settings.DATABASES["default"]["NAME"])
        marca = timezone.localtime().strftime("%Y%m%d-%H%M%S")
        destino = origen.parent / f"respaldo-antes-de-borrar-{marca}.sqlite3"

    connection.ensure_connection()
    copia = sqlite3.connect(str(destino))
    try:
        connection.connection.backup(copia)
    finally:
        copia.close()

    logger.warning("Respaldo creado antes de borrar | archivo=%s", destino)
    return destino


def purgar_movimientos(
    *,
    operador,
    incluir_historico_precios: bool = False,
    respaldar: bool = True,
) -> dict:
    """
    Borra boletos, turnos y todo lo que cuelga de ellos, conservando
    operadores, precios vigentes y pensiones.

    `incluir_historico_precios` limpia además los precios ya desactivados, que
    después de unas pruebas suelen ser media docena de cifras que nunca
    estuvieron exhibidas. El precio en uso jamás se borra: es la condición sin
    la cual la caseta no puede operar.

    Devuelve lo que se llevó por delante y dónde quedó el respaldo, para
    poder decírselo al usuario y dejarlo en la bitácora.
    """
    if operador is None or not getattr(operador, "pk", None):
        raise ErrorConfiguracion(
            "El borrado requiere un operador identificado: queda registrado a "
            "nombre de quien lo ejecuta."
        )

    # El respaldo va fuera de la transacción y antes de tocar nada: dentro de
    # ella copiaría un estado que todavía puede deshacerse.
    respaldo = respaldar_base() if respaldar else None

    with transaction.atomic():
        # El orden lo imponen las claves foráneas `PROTECT`: todo lo que
        # referencia un turno se va antes que él. Si se agrega otro modelo que
        # apunte a `Turno`, debe borrarse aquí: la prueba
        # `test_cubre_todo_lo_que_referencia_un_turno` lo exige.
        folios, _ = Folio.objects.all().delete()
        # El inventario de lockers y su precio vigente se conservan, como el
        # de la caja.
        rentas_locker, _ = RentaLocker.objects.all().delete()
        pagos_pension, _ = PagoPension.objects.all().delete()
        # Las correcciones de corte son asientos sobre turnos que dejan de
        # existir: sin el turno no corrigen nada.
        ajustes, _ = AjusteCorte.objects.all().delete()
        turnos, _ = Turno.objects.all().delete()

        # Sin pagos, ninguna vigencia está respaldada. Se vacía, que es lo
        # mismo que «nunca se cobró»: la próxima entrada paga por hora o se
        # le cobra la pensión, en lugar de entrar gratis.
        pensiones_sin_pago = Pension.objects.filter(vigente_hasta__isnull=False).update(
            vigente_hasta=None
        )

        precios = 0
        if incluir_historico_precios:
            precios, _ = Tarifa.objects.filter(activa=False).delete()

    resultado = {
        "folios_borrados": folios,
        "turnos_borrados": turnos,
        "rentas_locker_borradas": rentas_locker,
        "pagos_pension_borrados": pagos_pension,
        "ajustes_borrados": ajustes,
        "pensiones_sin_pago": pensiones_sin_pago,
        "precios_borrados": precios,
        "respaldo": str(respaldo) if respaldo else None,
    }

    # Nivel WARNING a propósito: es la operación más destructiva de la
    # aplicación y debe saltar a la vista al revisar la bitácora, sin que
    # nadie tenga que buscarla.
    logger.warning(
        "Movimientos borrados | operador=%s folios=%s turnos=%s rentas_locker=%s "
        "pagos_pension=%s ajustes=%s pensiones_sin_pago=%s precios=%s respaldo=%s",
        getattr(operador, "username", operador),
        resultado["folios_borrados"],
        resultado["turnos_borrados"],
        resultado["rentas_locker_borradas"],
        resultado["pagos_pension_borrados"],
        resultado["ajustes_borrados"],
        resultado["pensiones_sin_pago"],
        resultado["precios_borrados"],
        resultado["respaldo"],
    )
    return resultado
