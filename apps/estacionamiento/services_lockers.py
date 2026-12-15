"""
Casos de uso de la renta de lockers.

Mismo reparto que el resto de la aplicación: aquí se orquesta —transacciones,
bloqueos, adscripción al turno, bitácora— y las cuentas las hace
`domain/lockers.py`, que a su vez delega en el motor de tarifas. Las vistas no
deciden nada de esto.

Lo que no se escribe en la bitácora: el nombre de pila, el teléfono ni la
referencia del cliente. Son datos personales, y la bitácora la leen más personas, durante
más tiempo, que la pantalla de la caja. Para trazar basta el número de locker y el código de la
renta.
"""
from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone

from .domain import lockers as dominio
from .domain.exceptions import (
    ErrorConfiguracion,
    LockerNoDisponible,
    LockerNoEncontrado,
    PagoInsuficiente,
    RentaNoEncontrada,
    RentaYaCerrada,
    SinTurnoAbierto,
    TarifaLockerNoConfigurada,
)
from .models import EstadoRenta, Locker, RentaLocker, TarifaLocker

logger = logging.getLogger(__name__)

MAXIMO_REFERENCIA = 60


# --- Consultas ---------------------------------------------------------------


def tarifa_vigente() -> TarifaLocker:
    tarifa = TarifaLocker.objects.filter(activa=True).first()
    if tarifa is None:
        raise TarifaLockerNoConfigurada(
            "No hay precio de locker configurado. El perfil administrativo lo "
            "fija en Precio."
        )
    return tarifa


def tarifa_vigente_o_nada() -> TarifaLocker | None:
    return TarifaLocker.objects.filter(activa=True).first()


def obtener_locker(numero: int) -> Locker:
    locker = Locker.objects.filter(numero=numero).first()
    if locker is None:
        raise LockerNoEncontrado(f"No existe el locker {numero}.")
    return locker


def renta_abierta_de(locker: Locker) -> RentaLocker | None:
    return (
        RentaLocker.objects.select_related("tarifa", "operador_entrada")
        .filter(locker=locker, estado=EstadoRenta.ABIERTA)
        .first()
    )


def obtener_renta(uuid) -> RentaLocker:
    renta = (
        RentaLocker.objects.select_related(
            "locker", "tarifa", "operador_entrada", "operador_salida", "cancelado_por"
        )
        .filter(uuid=uuid)
        .first()
    )
    if renta is None:
        raise RentaNoEncontrada("No existe esa renta de locker.")
    return renta


def cotizar(renta: RentaLocker, ahora: datetime | None = None) -> dominio.CobroRenta:
    """
    Lo que costaría la renta si se cobrara ahora.

    Con el precio al que se rentó, que es el que se le exhibió al cliente, y
    con exactamente la regla del cobro: lo que la pantalla informa es lo que
    se cobra.
    """
    return dominio.cotizar_renta(
        entrada=renta.entrada_en,
        salida=ahora or timezone.now(),
        parametros=renta.tarifa.a_parametros(),
    )


def tablero(ahora: datetime | None = None) -> list[dict]:
    """
    Todos los lockers, en orden de número, con su situación.

    Dos consultas para todo el mueble —lockers y rentas abiertas— sin
    importar cuántos haya: la pantalla se pide muchas veces al día.
    """
    ahora = ahora or timezone.now()
    abiertas = {
        renta.locker_id: renta
        for renta in RentaLocker.objects.select_related("tarifa").filter(
            estado=EstadoRenta.ABIERTA
        )
    }
    filas = []
    for locker in Locker.objects.order_by("numero"):
        renta = abiertas.get(locker.pk)
        filas.append(
            {
                "locker": locker,
                "renta": renta,
                "minutos": (
                    dominio.minutos_transcurridos(renta.entrada_en, ahora)
                    if renta
                    else None
                ),
                "estado": (
                    "ocupado" if renta else ("libre" if locker.activo else "fuera")
                ),
            }
        )
    return filas


def conteos(filas: list[dict]) -> dict:
    """Cuántos lockers hay en cada situación, a partir del tablero."""
    resultado = {"libre": 0, "ocupado": 0, "fuera": 0}
    for fila in filas:
        resultado[fila["estado"]] += 1
    resultado["total"] = len(filas)
    return resultado


def en_uso(ahora: datetime | None = None) -> list[dict]:
    """
    Los lockers rentados ahora mismo, en orden de número, con su tiempo.

    Es la lista que la caja enseña bajo la captura, como «Vehículos dentro»:
    una consulta, sin cotizar fila por fila —el importe se calcula al cobrar,
    que es cuando importa—.
    """
    ahora = ahora or timezone.now()
    rentas = (
        RentaLocker.objects.select_related("locker")
        .filter(estado=EstadoRenta.ABIERTA)
        .order_by("locker__numero")
    )
    return [
        {
            "numero": renta.locker.numero,
            "nombre": renta.nombre,
            "referencia": renta.referencia,
            "entrada_en": renta.entrada_en,
            "minutos": dominio.minutos_transcurridos(renta.entrada_en, ahora),
            "uuid": renta.uuid,
        }
        for renta in rentas
    ]


def para_caja(ahora: datetime | None = None) -> dict:
    """
    Todo lo que la tarjeta de lockers de la caja necesita, en dos consultas.

    * Los conteos («N en uso · N libres»).
    * Las rentas abiertas, para «Lockers en uso».
    * Las opciones del selector de número —todos los lockers que existen, con
      su situación— y el número sugerido: el primer locker libre. El operador
      puede elegir otro; la sugerencia ahorra teclear en el caso común.
    """
    filas = tablero(ahora)
    cuenta = conteos(filas)
    rentas = [
        {
            "numero": fila["locker"].numero,
            "nombre": fila["renta"].nombre,
            "referencia": fila["renta"].referencia,
            "entrada_en": fila["renta"].entrada_en,
            "minutos": fila["minutos"],
            "uuid": fila["renta"].uuid,
        }
        for fila in filas
        if fila["renta"] is not None
    ]
    libres = [fila["locker"].numero for fila in filas if fila["estado"] == "libre"]
    return {
        "en_uso": cuenta["ocupado"],
        "libres": cuenta["libre"],
        "total": cuenta["total"],
        "rentas": rentas,
        "opciones": [(fila["locker"].numero, _etiqueta(fila)) for fila in filas],
        "sugerido": libres[0] if libres else None,
    }


def _etiqueta(fila: dict) -> str:
    """Cómo se lee un locker en el selector: número y situación."""
    numero = fila["locker"].numero
    if fila["estado"] == "libre":
        return f"{numero} · Libre"
    if fila["estado"] == "fuera":
        return f"{numero} · Fuera de servicio"
    nombre = fila["renta"].nombre
    return f"{numero} · En uso" + (f" · {nombre}" if nombre else "")


def resumen() -> dict:
    """
    Cuántos lockers hay en uso y cuántos libres, en dos conteos.

    Es lo que la caja enseña de pasada: no necesita el tablero entero.
    """
    en_uso = RentaLocker.objects.filter(estado=EstadoRenta.ABIERTA).count()
    en_servicio = Locker.objects.filter(activo=True).count()
    return {
        "en_uso": en_uso,
        # Un locker ocupado que se sacó de servicio no existe —la regla lo
        # impide—, de modo que la resta no puede quedar negativa.
        "libres": max(0, en_servicio - en_uso),
        "total": Locker.objects.count(),
    }


# --- Renta -------------------------------------------------------------------


@transaction.atomic
def rentar(
    *,
    numero: int,
    nombre: str,
    telefono: str,
    referencia: str = "",
    operador=None,
    momento: datetime | None = None,
) -> RentaLocker:
    """
    Caso de uso: entrega de un locker. No cobra.

    Se cobra al recoger, por el tiempo real, igual que un boleto. Por eso no
    exige turno: la renta no mueve efectivo hasta que se cobra.

    Exige el nombre de pila y el teléfono del cliente: no se entrega un
    locker sin saber a quién llamar si no regresa. `referencia` ya no se
    captura en pantalla; se acepta por compatibilidad.
    """
    momento = momento or timezone.now()
    referencia = (referencia or "").strip()[:MAXIMO_REFERENCIA]

    locker = Locker.objects.select_for_update().filter(numero=numero).first()
    if locker is None:
        raise LockerNoEncontrado(f"No existe el locker {numero}.")
    if not locker.activo:
        raise LockerNoDisponible(
            f"El locker {numero} está fuera de servicio. Elija otro."
        )
    # Después de saber que el locker existe y sirve: si no, el aviso útil es
    # ese y no el de un dato del cliente. Se valida aquí y no solo en el
    # formulario: la API o un script también llegan a este caso de uso, y la
    # regla del dato es del dominio.
    nombre, telefono = dominio.datos_del_cliente(nombre, telefono)
    tarifa = tarifa_vigente()

    try:
        # Punto de guardado: si otra caja renta el mismo locker en el mismo
        # instante, la restricción única de la base rechaza la segunda y la
        # transacción externa sigue utilizable.
        with transaction.atomic():
            renta = RentaLocker.objects.create(
                locker=locker,
                tarifa=tarifa,
                nombre=nombre,
                telefono=telefono,
                referencia=referencia,
                entrada_en=momento,
                operador_entrada=operador,
            )
    except IntegrityError as exc:
        raise LockerNoDisponible(
            f"El locker {numero} ya está en uso. Cóbrelo antes de volver a rentarlo."
        ) from exc

    logger.info(
        "Locker rentado | locker=%s renta=%s operador=%s",
        numero,
        renta.codigo,
        getattr(operador, "username", "sistema"),
    )
    return renta


# --- Cobro -------------------------------------------------------------------


@transaction.atomic
def cobrar(
    *,
    uuid,
    pago_recibido: Decimal | None,
    operador,
    momento: datetime | None = None,
) -> RentaLocker:
    """
    Caso de uso: cobro de una renta y liberación del locker.

    Exige turno abierto —el efectivo entra al corte igual que el de los
    boletos— y respeta el freno del turno de otra jornada. El importe lo
    calcula el dominio con el precio al que se rentó; aquí se bloquea la renta
    para que dos cajas no la cobren dos veces y se copian los parámetros.
    """
    from .services import obtener_turno_abierto
    from .services_caja import exige_cierre_antes_de_cobrar

    momento = momento or timezone.now()

    turno = obtener_turno_abierto(operador)
    if turno is None:
        raise SinTurnoAbierto(
            "No hay un turno de caja abierto. Abra turno antes de cobrar el "
            "locker: un ingreso sin turno queda fuera del corte."
        )
    if exige_cierre_antes_de_cobrar(turno, momento):
        raise SinTurnoAbierto(
            f"El turno {turno.pk} sigue abierto desde el "
            f"{timezone.localtime(turno.abierto_en):%d/%m a las %H:%M}. Ciérrelo "
            "antes de cobrar: si no, el efectivo de dos días se mezcla en un "
            "mismo corte."
        )

    renta = (
        RentaLocker.objects.select_for_update()
        .select_related("tarifa", "locker")
        .filter(uuid=uuid)
        .first()
    )
    if renta is None:
        raise RentaNoEncontrada("No existe esa renta de locker.")
    if renta.estado != EstadoRenta.ABIERTA:
        raise RentaYaCerrada(
            f"La renta del locker {renta.locker.numero} ya está "
            f"{renta.get_estado_display().lower()}."
        )

    cobro = cotizar(renta, momento)
    importe = cobro.importe

    cambio = None
    if pago_recibido is not None:
        if pago_recibido < importe:
            raise PagoInsuficiente(
                f"El pago recibido (${pago_recibido}) es menor al importe del "
                f"locker (${importe})."
            )
        cambio = pago_recibido - importe

    parametros = renta.tarifa.a_parametros()
    renta.estado = EstadoRenta.CERRADA
    renta.salida_en = momento
    renta.minutos = cobro.minutos
    renta.importe = importe
    renta.pago_recibido = pago_recibido
    renta.cambio = cambio
    renta.tarifa_cuota_hora = parametros.cuota_hora
    renta.tarifa_tope_diario = parametros.tope_diario
    renta.desglose = cobro.desglose()
    renta.turno = turno
    renta.operador_salida = operador
    renta.save()

    logger.info(
        "Locker cobrado | locker=%s renta=%s minutos=%s importe=%s turno=%s",
        renta.locker.numero,
        renta.codigo,
        cobro.minutos,
        importe,
        turno.pk,
    )
    return renta


@transaction.atomic
def cancelar(*, uuid, motivo: str, operador) -> RentaLocker:
    """
    Caso de uso: cancelación de una renta que no se cobró.

    Solo una renta abierta: la que ya se cobró forma parte del corte de su
    turno y, si estuvo mal, se corrige con un ajuste del corte. Cancelar
    libera el locker sin cobro, de modo que es exactamente el movimiento con
    que se taparía un cobro embolsado; por eso exige motivo, la vista lo
    reserva al perfil administrativo con su contraseña y la bitácora lo
    registra en `WARNING`.
    """
    if not (motivo or "").strip():
        raise ErrorConfiguracion("La cancelación de una renta requiere el motivo.")
    renta = (
        RentaLocker.objects.select_for_update()
        .select_related("locker")
        .filter(uuid=uuid)
        .first()
    )
    if renta is None:
        raise RentaNoEncontrada("No existe esa renta de locker.")
    if renta.estado != EstadoRenta.ABIERTA:
        raise RentaYaCerrada(
            "Solo se cancela una renta sin cobrar. Si el cobro estuvo mal, "
            "corríjalo con un ajuste del corte."
        )
    renta.estado = EstadoRenta.CANCELADA
    renta.cancelado_en = timezone.now()
    renta.cancelado_por = operador
    renta.motivo_cancelacion = motivo.strip()
    renta.save()
    logger.warning(
        "Renta de locker cancelada | locker=%s renta=%s operador=%s",
        renta.locker.numero,
        renta.codigo,
        getattr(operador, "username", "sistema"),
    )
    return renta


@transaction.atomic
def cambiar_servicio(*, numero: int, activo: bool, operador) -> Locker:
    """
    Saca de servicio un locker o lo devuelve.

    No se puede sacar uno ocupado: el cliente que tiene la llave tiene que
    poder recoger y pagar. Se cobra primero y después se retira.
    """
    locker = Locker.objects.select_for_update().filter(numero=numero).first()
    if locker is None:
        raise LockerNoEncontrado(f"No existe el locker {numero}.")
    if not activo and RentaLocker.objects.filter(
        locker=locker, estado=EstadoRenta.ABIERTA
    ).exists():
        raise LockerNoDisponible(
            f"El locker {numero} está en uso. Cóbrelo antes de sacarlo de servicio."
        )
    locker.activo = activo
    locker.save(update_fields=["activo"])
    logger.warning(
        "Locker %s | locker=%s operador=%s",
        "en servicio" if activo else "fuera de servicio",
        numero,
        getattr(operador, "username", "sistema"),
    )
    return locker


@transaction.atomic
def cambiar_precio(
    *, cuota_hora: Decimal, tope_diario: Decimal | None, operador=None
) -> TarifaLocker:
    """
    Pone en vigencia un precio nuevo y desactiva el anterior.

    Las rentas ya abiertas conservan el precio con que se rentaron —apuntan
    a él—, igual que un boleto conserva el precio exhibido al entrar.
    """
    # Valida con la misma regla con que se cobrará: un precio que el motor
    # rechace no debe llegar a quedar vigente.
    dominio.parametros(cuota_hora=cuota_hora, tope_diario=tope_diario)
    ahora = timezone.now()
    TarifaLocker.objects.filter(activa=True).update(activa=False)
    tarifa = TarifaLocker.objects.create(
        nombre=f"Locker {ahora:%Y-%m-%d %H:%M:%S}",
        cuota_hora=cuota_hora,
        tope_diario=tope_diario,
        activa=True,
        vigente_desde=ahora,
    )
    logger.warning(
        "Precio de locker cambiado | tarifa=%s hora=%s dia=%s operador=%s",
        tarifa.pk,
        cuota_hora,
        tope_diario,
        getattr(operador, "username", "sistema"),
    )
    return tarifa


# --- Corte y reportes --------------------------------------------------------


def importes_del_turno(turno) -> list[Decimal]:
    """Importes de las rentas cobradas en el turno. Base del corte."""
    return list(
        RentaLocker.objects.filter(turno=turno, estado=EstadoRenta.CERRADA)
        .order_by("salida_en")
        .values_list("importe", flat=True)
    )


def cobros_del_turno(turno):
    return (
        RentaLocker.objects.select_related("locker")
        .filter(turno=turno, estado=EstadoRenta.CERRADA)
        .order_by("salida_en")
    )
