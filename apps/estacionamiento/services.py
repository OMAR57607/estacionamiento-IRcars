"""
Capa de aplicación: casos de uso del estacionamiento.

Aquí reside la orquestación —transacciones, bloqueos, selección de cajón,
registro de auditoría—, mientras el cálculo del importe permanece en
`domain/tarifas.py`. Esta separación es deliberada: el controlador HTTP no
contiene lógica de negocio, y la lógica de negocio no conoce HTTP. El mismo
servicio podrá ser invocado mañana por un panel de caja en Streamlit o por el
controlador de la pluma, sin duplicar una sola regla.

Nota sobre concurrencia: un estacionamiento con dos casetas de entrada puede
registrar dos vehículos en el mismo instante. La asignación de cajón usa
`select_for_update(skip_locked=True)`, de modo que cada transacción toma un
cajón distinto sin bloquearse mutuamente, y las restricciones únicas del
modelo actúan como última línea de defensa.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from .domain.exceptions import (
    ErrorConfiguracion,
    FolioNoEncontrado,
    FolioYaCerrado,
    PagoInsuficiente,
    SinCajonesDisponibles,
    SinTurnoAbierto,
    VehiculoYaDentro,
)
from .domain import pensiones as dominio_pensiones
from .domain.tarifas import Cotizacion, ParametrosTarifa, cotizar, minutos_transcurridos
from .models import (
    Cajon,
    EstadoFolio,
    EstadoPension,
    EstadoTurno,
    Folio,
    Pension,
    Tarifa,
    TipoCajon,
    TipoVehiculo,
    Turno,
)

logger = logging.getLogger(__name__)

# Placas nacionales y extranjeras: alfanuméricas, admiten guion. Se valida el
# formato de forma permisiva a propósito: rechazar una placa válida impediría
# el ingreso de un cliente, un costo operativo mayor que aceptar una atípica.
PATRON_PLACA = re.compile(r"^[A-Z0-9\-]{3,15}$")


def normalizar_placa(placa: str) -> str:
    """
    Homogeneiza la placa: mayúsculas, sin espacios ni caracteres de relleno.

    Garantiza que la búsqueda y la detección de duplicados sean insensibles a
    mayúsculas y a la forma en que el operador capturó el dato.
    """
    normalizada = (placa or "").strip().upper().replace(" ", "")
    if not PATRON_PLACA.match(normalizada):
        raise ErrorConfiguracion(
            "Placa inválida: se esperan de 3 a 15 caracteres alfanuméricos."
        )
    return normalizada


def obtener_tarifa_vigente(
    momento: datetime | None = None,
    tipo_vehiculo: str = TipoVehiculo.AUTOMOVIL,
) -> Tarifa:
    """
    Recupera la tarifa activa del tipo pedido, la más reciente ya vigente.

    Si no existe ninguna, se interrumpe la operación: cobrar sin tarifa
    exhibida y registrada no es admisible ni contable ni normativamente.

    No hay respaldo al precio de automóvil cuando falta el de motocicleta, y
    es deliberado. Cobrar una moto a precio de auto sin avisar es peor que
    detener esa entrada: el operador no tendría forma de notarlo y el cliente
    pagaría de más amparado en un precio que nunca se le exhibió.
    """
    momento = momento or timezone.now()
    tarifa = (
        Tarifa.objects.filter(
            activa=True, vigente_desde__lte=momento, tipo_vehiculo=tipo_vehiculo
        )
        .order_by("-vigente_desde")
        .first()
    )
    if tarifa is None:
        etiqueta = TipoVehiculo(tipo_vehiculo).label.lower()
        raise ErrorConfiguracion(
            f"No hay un precio vigente para {etiqueta}. Regístrelo en la "
            "pantalla de Precio antes de operar."
        )
    return tarifa


@transaction.atomic
def cambiar_precio(
    *,
    parametros: ParametrosTarifa,
    tipo_vehiculo: str = TipoVehiculo.AUTOMOVIL,
    operador=None,
) -> Tarifa:
    """
    Crea el precio nuevo y desactiva el anterior **del mismo tipo**.

    El filtro por tipo no es un detalle: sin él, cambiar el precio del
    automóvil desactivaría el de la motocicleta y la siguiente moto no podría
    entrar. La base lo impediría a medias —solo garantiza que no haya dos
    activos del mismo tipo—, así que la regla tiene que estar aquí.

    El nombre lleva marca de tiempo porque el modelo lo exige único y ya no se
    pide al usuario, que no tiene por qué bautizar un precio.

    Vivía en la vista, sin transacción: si la creación fallaba después de
    desactivar el anterior, ese tipo de vehículo se quedaba sin precio y la
    caseta no podía cobrarlo. Tampoco dejaba rastro de quién lo cambió, siendo
    el parámetro más sensible del sistema; los precios de locker y de pensión
    sí lo dejaban.
    """
    ahora = timezone.now()
    etiqueta = TipoVehiculo(tipo_vehiculo).label
    Tarifa.objects.filter(activa=True, tipo_vehiculo=tipo_vehiculo).update(
        activa=False
    )
    # El nombre es único y la marca llega al segundo: dos cambios en el mismo
    # segundo —un doble envío del formulario, una integración que corrige de
    # inmediato— chocaban y el segundo terminaba en un error del servidor.
    nombre = base = f"{etiqueta} {ahora:%Y-%m-%d %H:%M:%S}"
    intento = 1
    while Tarifa.objects.filter(nombre=nombre).exists():
        intento += 1
        nombre = f"{base} ({intento})"
    tarifa = Tarifa.objects.create(
        tipo_vehiculo=tipo_vehiculo,
        nombre=nombre,
        cuota_hora=parametros.cuota_hora,
        minutos_cortesia=parametros.minutos_cortesia,
        fraccion_minutos=parametros.fraccion_minutos,
        minutos_tolerancia=parametros.minutos_tolerancia,
        cobro_minimo=parametros.cobro_minimo,
        tope_diario=parametros.tope_diario,
        activa=True,
        vigente_desde=ahora,
    )
    # WARNING, como los precios de locker y de pensión: cambiar lo que se
    # cobra debe saltar a la vista al revisar la bitácora.
    logger.warning(
        "Precio cambiado | tarifa=%s tipo=%s hora=%s cortesia=%s fraccion=%s "
        "tolerancia=%s minimo=%s tope=%s operador=%s",
        tarifa.pk,
        tipo_vehiculo,
        tarifa.cuota_hora,
        tarifa.minutos_cortesia,
        tarifa.fraccion_minutos,
        tarifa.minutos_tolerancia,
        tarifa.cobro_minimo,
        tarifa.tope_diario,
        getattr(operador, "username", "sistema"),
    )
    return tarifa


def _minutos_transcurridos(entrada: datetime, salida: datetime) -> int:
    """
    Minutos completos entre entrada y salida.

    La aritmética vive en `domain.tarifas.minutos_transcurridos`, junto al
    resto de la regla de cobro: así la consulta pública del boleto, que corre
    en otro proceso y hasta en otra máquina, aplica exactamente el mismo
    truncamiento y no puede mostrar al cliente un importe distinto del que se
    le cobrará. Este alias se conserva porque es el nombre que usan los casos
    de uso de este módulo.
    """
    return minutos_transcurridos(entrada, salida)


def _asignar_cajon(tipo_cajon: str) -> Cajon | None:
    """
    Asigna el primer cajón libre del tipo solicitado.

    Si no existe inventario de cajones **en absoluto**, devuelve `None`: el
    estacionamiento opera en modo "solo tiempo y caja" y el folio se emite sin
    cajón. Esta tolerancia es deliberada —exigir un inventario que el negocio
    no lleva detendría la operación sin aportar control alguno—.

    La ausencia se evalúa sobre el inventario completo, no sobre los cajones
    activos. Si usted dio de alta cajones y los desactivó todos (obra, cierre
    parcial), eso expresa que sí administra capacidad: la entrada se bloquea en
    lugar de degradarse en silencio a modo libre, porque un ingreso admitido
    donde no hay espacio físico es un problema real, no un trámite.
    """
    if not Cajon.objects.exists():
        return None

    # Subconsulta de cajones ocupados: un cajón está libre si no participa en
    # ningún folio abierto.
    ocupados = Folio.objects.filter(
        estado=EstadoFolio.ABIERTO, cajon__isnull=False
    ).values("cajon_id")
    cajon = (
        Cajon.objects.filter(activo=True, tipo=tipo_cajon)
        .exclude(id__in=ocupados)
        .order_by("codigo")
        # skip_locked: si otra caseta ya tomó este cajón, se pasa al siguiente
        # en lugar de esperar. Evita que una entrada bloquee a la otra.
        .select_for_update(skip_locked=True)
        .first()
    )
    if cajon is None:
        raise SinCajonesDisponibles(
            f"No hay cajones disponibles del tipo {tipo_cajon}."
        )
    return cajon


@transaction.atomic
def registrar_entrada(
    *,
    placa: str,
    tipo_cajon: str = TipoCajon.AUTOMOVIL,
    operador=None,
    momento: datetime | None = None,
    observaciones: str = "",
) -> Folio:
    """
    Caso de uso: ingreso de un vehículo.

    Asigna el primer cajón libre del tipo solicitado y abre el folio con la
    tarifa vigente. Es atómico: o se asigna el cajón y se emite el folio, o no
    ocurre nada. Un folio sin cajón, o un cajón ocupado sin folio, serían
    estados inconsistentes imposibles de reconciliar en el corte de caja.
    """
    momento = momento or timezone.now()
    placa = normalizar_placa(placa)

    if Folio.objects.filter(placa=placa, estado=EstadoFolio.ABIERTO).exists():
        raise VehiculoYaDentro(
            f"La placa {placa} ya tiene un boleto abierto. Registre primero su "
            "salida o verifique si se trata de una placa duplicada."
        )

    # Pensión: la decide la placa contra la base, nunca el operador. Si la
    # vigencia cubre este instante, la estancia es de pensión; si venció, el
    # vehículo entra como cualquier otro y paga por hora, salvo que renueve.
    pension = (
        Pension.objects.filter(placa=placa, estado=EstadoPension.ACTIVA).first()
    )
    if pension is not None and dominio_pensiones.cubre(
        momento=momento, vigente_hasta=pension.vigente_hasta
    ):
        tipo_cajon = _cajon_de_pensionado(pension, tipo_cajon)
    else:
        pension = None

    # El precio lo decide el vehículo, no el cajón: un auto en un cajón
    # accesible paga tarifa de auto.
    tarifa = obtener_tarifa_vigente(
        momento, tipo_vehiculo=TipoVehiculo.desde_cajon(tipo_cajon)
    )

    cajon = _asignar_cajon(tipo_cajon)

    folio = Folio.objects.create(
        placa=placa,
        cajon=cajon,
        pension=pension,
        tarifa=tarifa,
        estado=EstadoFolio.ABIERTO,
        entrada_en=momento,
        operador_entrada=operador,
        observaciones=observaciones,
    )

    logger.info(
        "Entrada registrada | folio=%s placa=%s cajon=%s tarifa=%s pension=%s",
        folio.uuid,
        folio.placa,
        cajon.codigo if cajon else "sin-inventario",
        tarifa.nombre,
        pension.pk if pension else "-",
    )
    return folio


def _cajon_de_pensionado(pension: Pension, elegido: str) -> str:
    """
    Tipo de cajón para un pensionado.

    El tipo de vehículo lo fija la pensión, no lo que se tocó en pantalla: una
    motocicleta pensionada va a cajón de moto aunque el operador dejara
    «Automóvil». Lo único que se respeta de la elección es el cajón accesible,
    que es una necesidad de quien conduce y no una clase de vehículo.
    """
    if pension.tipo_vehiculo == TipoVehiculo.MOTOCICLETA:
        return TipoCajon.MOTOCICLETA
    if elegido == TipoCajon.ACCESIBLE:
        return TipoCajon.ACCESIBLE
    return TipoCajon.AUTOMOVIL


def obtener_turno_abierto(operador) -> Turno | None:
    """
    Devuelve el turno abierto del operador, o `None` si no tiene ninguno.

    Consulta de solo lectura: no abre turnos de forma implícita. Abrir caja es
    un acto deliberado del operador, que declara su fondo inicial y asume la
    responsabilidad del efectivo.
    """
    if operador is None or not getattr(operador, "pk", None):
        return None
    return Turno.objects.filter(operador=operador, estado=EstadoTurno.ABIERTO).first()


def obtener_folio(uuid_folio) -> Folio:
    """Recupera un folio por su identificador público."""
    folio = Folio.objects.select_related("cajon", "tarifa").filter(uuid=uuid_folio).first()
    if folio is None:
        raise FolioNoEncontrado(f"No existe el boleto {uuid_folio}.")
    return folio


def buscar_folio_abierto_por_placa(placa: str) -> Folio | None:
    """
    Localiza el folio abierto de una placa.

    Es la consulta central de la caja: el operador no teclea un UUID, teclea
    la placa que ve en el parabrisas. La normalización previa hace que la
    búsqueda sea insensible a mayúsculas y a espacios.
    """
    placa = normalizar_placa(placa)
    return (
        Folio.objects.select_related("cajon", "tarifa")
        .filter(placa=placa, estado=EstadoFolio.ABIERTO)
        .first()
    )


def folios_en_patio(momento: datetime | None = None) -> list[dict]:
    """
    Vehículos actualmente dentro, con su permanencia acumulada.

    Alimenta el tablero del operador. Los minutos se calculan en memoria
    porque dependen del instante de consulta, no de un dato almacenado: no
    existe forma de indexarlos ni razón para persistirlos.

    Los pensionados llevan además su vigencia, para que el patio avise del que
    se está pasando mientras todavía está dentro y puede renovar.
    """
    from datetime import timedelta

    from django.conf import settings

    momento = momento or timezone.now()
    aviso = timedelta(hours=getattr(settings, "IRCARS_PENSION_AVISO_HORAS", 2))
    filas = []
    for folio in (
        Folio.objects.select_related("cajon", "pension", "tarifa")
        .filter(estado=EstadoFolio.ABIERTO)
        .order_by("entrada_en")
    ):
        vigencia = None
        if folio.pension_id:
            vigencia = dominio_pensiones.estado_vigencia(
                ahora=momento, vigente_hasta=folio.pension.vigente_hasta, aviso=aviso
            )
        filas.append(
            {
                "uuid": str(folio.uuid),
                "placa": folio.placa,
                "cajon": folio.cajon.codigo if folio.cajon else "—",
                "entrada_en": folio.entrada_en,
                "minutos": max(0, _minutos_transcurridos(folio.entrada_en, momento)),
                "es_pension": bool(folio.pension_id),
                # Las motos no reciben la marca de cliente frecuente: por lo
                # regular no traen placa y la capturada es de relleno.
                "es_moto": folio.tarifa.tipo_vehiculo == TipoVehiculo.MOTOCICLETA,
                "pension_id": folio.pension_id,
                "vigencia": vigencia,
            }
        )
    return filas


def cotizar_folio(folio: Folio, momento: datetime | None = None) -> Cotizacion:
    """
    Caso de uso: consulta del importe a pagar, sin efectos secundarios.

    Permite al operador informar el monto al cliente antes de cobrar y cerrar.
    Una cotización nunca modifica el folio.
    """
    momento = momento or timezone.now()
    if folio.estado == EstadoFolio.CERRADO:
        raise FolioYaCerrado(
            f"El boleto de {folio.placa} ya se cobró el {timezone.localtime(folio.salida_en):%d/%m/%Y %H:%M}."
        )
    # Un boleto cancelado no se cobra: `registrar_salida` lo rechaza. Cotizarlo
    # como si siguiera abierto le daba a la API un importe que crecía con el
    # tiempo para un boleto que ya no debe nada.
    if folio.estado == EstadoFolio.CANCELADO:
        raise FolioYaCerrado(
            f"El boleto de {folio.placa} está cancelado: no hay nada que cobrar."
        )
    if folio.pension_id:
        # De un pensionado solo se cobra lo que exceda su vigencia.
        return cotizar_salida_pension(folio, momento).cotizacion
    minutos = _minutos_transcurridos(folio.entrada_en, momento)
    return cotizar(minutos, folio.tarifa.a_parametros())


def cotizar_salida_pension(
    folio: Folio, momento: datetime | None = None
) -> dominio_pensiones.SalidaPension:
    """
    Lo que pagaría al salir ahora un vehículo en pensión.

    La vigencia se lee de la pensión en este momento, no de cuando entró: si
    el cliente renovó estando dentro, la renovación cuenta.
    """
    momento = momento or timezone.now()
    vigente_hasta = (
        Pension.objects.filter(pk=folio.pension_id)
        .values_list("vigente_hasta", flat=True)
        .first()
    )
    return dominio_pensiones.cotizar_salida(
        entrada=folio.entrada_en,
        salida=momento,
        vigente_hasta=vigente_hasta,
        parametros=folio.tarifa.a_parametros(),
    )


@transaction.atomic
def registrar_salida(
    *,
    uuid_folio,
    pago_recibido: Decimal | None = None,
    operador=None,
    momento: datetime | None = None,
    turno: Turno | None = None,
    exigir_turno: bool = False,
) -> tuple[Folio, Cotizacion]:
    """
    Caso de uso: cobro y salida del vehículo.

    Calcula el importe, valida el pago, copia los parámetros tarifarios al
    folio y lo cierra. El bloqueo de fila evita que dos cajas cobren el mismo
    folio en paralelo y generen un doble cobro.

    Adscripción al turno: si no se recibe un turno explícito, se busca el
    turno abierto del operador y el cobro se adscribe automáticamente. Esto
    no es opcional por comodidad —un ingreso que no cae en ningún turno queda
    fuera de todo corte—.

    `exigir_turno` interrumpe el cobro cuando no hay turno abierto. La caja
    lo activa, porque ahí se maneja efectivo; la API lo deja desactivado para
    permitir integraciones que no operan caja (pensiones, cobro con terminal,
    conciliaciones automáticas).

    **Pensionados.** Si la estancia quedó entera dentro de la vigencia, el
    folio se cierra en $0 y **sin turno**: no mueve efectivo y no pertenece a
    ningún corte. Adscribirlo al turno lo contaría como cortesía y ocultaría
    las cortesías reales entre las salidas de pensión. Si la estancia rebasó la
    vigencia, el excedente se cobra como cualquier boleto: con turno, con
    validación del pago y con copia de la tarifa aplicada.
    """
    momento = momento or timezone.now()

    # select_for_update sin skip_locked: aquí sí se debe esperar, porque el
    # folio es único y la segunda transacción debe ver el estado ya cerrado.
    #
    # `of=("self",)` restringe el bloqueo a la fila del folio. Es necesario y
    # no una optimización: al ser `cajon` opcional, `select_related` genera un
    # LEFT OUTER JOIN, y PostgreSQL rechaza `FOR UPDATE` sobre el lado nulable
    # de un outer join con «FOR UPDATE cannot be applied to the nullable side
    # of an outer join». Además es lo correcto desde el diseño: lo que debe
    # protegerse del doble cobro es el folio, no los catálogos de cajón y
    # tarifa, que solo se leen.
    folio = (
        Folio.objects.select_for_update(of=("self",))
        .select_related("cajon", "tarifa")
        .filter(uuid=uuid_folio)
        .first()
    )
    if folio is None:
        raise FolioNoEncontrado(f"No existe el boleto {uuid_folio}.")
    if folio.estado != EstadoFolio.ABIERTO:
        raise FolioYaCerrado(
            f"El boleto de {folio.placa} ya no está abierto (estado actual: {folio.get_estado_display().lower()})."
        )

    minutos = _minutos_transcurridos(folio.entrada_en, momento)
    salida_pension = None
    if folio.pension_id:
        salida_pension = cotizar_salida_pension(folio, momento)
        cotizacion = salida_pension.cotizacion
    else:
        cotizacion = cotizar(minutos, folio.tarifa.a_parametros())

    if salida_pension is not None and cotizacion.importe == 0:
        return _cerrar_estancia_cubierta(folio, salida_pension, operador, momento), cotizacion

    if turno is None and operador is not None:
        turno = obtener_turno_abierto(operador)
    if exigir_turno and turno is None:
        raise SinTurnoAbierto(
            "No hay un turno de caja abierto. Abra turno antes de cobrar: un "
            "ingreso sin turno queda fuera del corte."
        )

    cambio = None
    if pago_recibido is not None:
        if pago_recibido < cotizacion.importe:
            raise PagoInsuficiente(
                f"El pago recibido (${pago_recibido}) es menor al importe a "
                f"cobrar (${cotizacion.importe})."
            )
        cambio = pago_recibido - cotizacion.importe

    parametros = folio.tarifa
    folio.salida_en = momento
    folio.minutos = minutos
    folio.importe = cotizacion.importe
    folio.pago_recibido = pago_recibido
    folio.cambio = cambio
    folio.desglose = (
        salida_pension.desglose() if salida_pension else cotizacion.desglose()
    )
    # Copia de la tarifa: el importe queda reproducible de forma permanente.
    # Al excedente de una pensión se le aplicó sin cortesía, y eso es lo que
    # se copia: la copia debe reproducir el importe, no la tarifa exhibida.
    folio.tarifa_cuota_hora = parametros.cuota_hora
    folio.tarifa_minutos_cortesia = 0 if salida_pension else parametros.minutos_cortesia
    folio.tarifa_fraccion_minutos = parametros.fraccion_minutos
    folio.tarifa_minutos_tolerancia = parametros.minutos_tolerancia
    folio.tarifa_cobro_minimo = parametros.cobro_minimo
    folio.tarifa_tope_diario = parametros.tope_diario
    folio.estado = EstadoFolio.CERRADO
    folio.operador_salida = operador
    folio.turno = turno
    folio.save()

    logger.info(
        "Salida registrada | folio=%s placa=%s minutos=%s importe=%s cortesia=%s",
        folio.uuid,
        folio.placa,
        minutos,
        cotizacion.importe,
        cotizacion.es_cortesia,
    )
    return folio, cotizacion


def _cerrar_estancia_cubierta(folio, salida_pension, operador, momento) -> Folio:
    """
    Cierra en $0 la estancia de un pensionado que salió dentro de su vigencia.

    Sin turno, sin pago y sin copia de tarifa: no hubo cobro que reproducir.
    El desglose sí se guarda, porque dice hasta cuándo estaba cubierto y es lo
    que responde una aclaración.
    """
    folio.salida_en = momento
    folio.minutos = salida_pension.minutos_totales
    folio.importe = Decimal("0.00")
    folio.pago_recibido = None
    folio.cambio = None
    folio.desglose = salida_pension.desglose()
    folio.estado = EstadoFolio.CERRADO
    folio.operador_salida = operador
    folio.turno = None
    folio.save()
    logger.info(
        "Salida de pensionado | folio=%s placa=%s minutos=%s pension=%s",
        folio.uuid,
        folio.placa,
        folio.minutos,
        folio.pension_id,
    )
    return folio


@transaction.atomic
def cancelar_folio(*, uuid_folio, motivo: str, operador=None) -> Folio:
    """
    Caso de uso: cancelación administrativa de un folio abierto.

    Previsto para errores de captura (placa equivocada, entrada duplicada).
    Exige un motivo: una cancelación sin justificación documentada es un hueco
    de control interno y una vía de fuga de ingresos.
    """
    if not motivo or not motivo.strip():
        raise ErrorConfiguracion("La cancelación requiere un motivo documentado.")

    folio = Folio.objects.select_for_update().filter(uuid=uuid_folio).first()
    if folio is None:
        raise FolioNoEncontrado(f"No existe el boleto {uuid_folio}.")
    if folio.estado != EstadoFolio.ABIERTO:
        raise FolioYaCerrado(
            f"Solo se cancelan boletos abiertos (estado actual: {folio.get_estado_display().lower()})."
        )

    folio.estado = EstadoFolio.CANCELADO
    folio.observaciones = (
        f"{folio.observaciones}\n[CANCELADO] {motivo.strip()}".strip()
    )
    folio.operador_salida = operador
    folio.save()

    logger.warning(
        "Folio cancelado | folio=%s placa=%s operador=%s motivo=%s",
        folio.uuid,
        folio.placa,
        getattr(operador, "username", "sistema"),
        motivo.strip(),
    )
    return folio


def consultar_ocupacion() -> dict:
    """
    Estado de ocupación en tiempo real, desglosado por tipo de cajón.

    Alimenta tanto el tablero del operador como el letrero de "LLENO" en el
    acceso. Se resuelve en dos consultas agregadas, no en un recorrido en
    memoria, para que el costo no crezca con el tamaño del estacionamiento.
    """
    from django.db.models import Count

    capacidad = {
        fila["tipo"]: fila["total"]
        for fila in Cajon.objects.filter(activo=True)
        .values("tipo")
        .annotate(total=Count("id"))
    }
    ocupacion = {
        fila["cajon__tipo"]: fila["total"]
        for fila in Folio.objects.filter(estado=EstadoFolio.ABIERTO)
        .values("cajon__tipo")
        .annotate(total=Count("id"))
    }

    detalle = []
    for tipo, etiqueta in TipoCajon.choices:
        total = capacidad.get(tipo, 0)
        ocupados = ocupacion.get(tipo, 0)
        detalle.append(
            {
                "tipo": tipo,
                "etiqueta": etiqueta,
                "capacidad": total,
                "ocupados": ocupados,
                "disponibles": max(0, total - ocupados),
                "porcentaje_ocupacion": round(ocupados / total * 100, 1) if total else 0.0,
            }
        )

    capacidad_total = sum(capacidad.values())
    ocupados_total = sum(ocupacion.values())
    return {
        "capacidad_total": capacidad_total,
        "ocupados_total": ocupados_total,
        "disponibles_total": max(0, capacidad_total - ocupados_total),
        "lleno": capacidad_total > 0 and ocupados_total >= capacidad_total,
        "detalle": detalle,
    }
