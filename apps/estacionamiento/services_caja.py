"""
Capa de aplicación: control de caja y corte de turno.

Se separa de `services.py` por cohesión: ahí vive la operación del vehículo
(entrada, cobro, salida), aquí el control del efectivo. Son responsabilidades
distintas, con reglas distintas y auditorías distintas.

El cálculo de la diferencia no está aquí, sino en `domain/corte.py`, que es
lógica pura. Este módulo solo orquesta: bloquea, consulta y persiste.
"""
from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

from .domain.corte import (
    ResultadoAjuste,
    ResultadoAjusteFondo,
    ResumenCorte,
    calcular_ajuste,
    calcular_ajuste_fondo,
    calcular_corte,
    justificacion_suficiente,
)
from .domain.exceptions import (
    AjusteNoAplicable,
    ErrorConfiguracion,
    TurnoConFoliosAbiertos,
    TurnoYaAbierto,
    TurnoYaCerrado,
)
from .models import (
    AjusteCorte,
    EstadoFolio,
    EstadoPagoPension,
    EstadoRenta,
    EstadoTurno,
    Folio,
    MotivoAjuste,
    PagoPension,
    RentaLocker,
    Turno,
)

logger = logging.getLogger(__name__)


@transaction.atomic
def abrir_turno(
    *,
    operador,
    fondo_inicial: Decimal = Decimal("0.00"),
    momento: datetime | None = None,
    observaciones: str = "",
) -> Turno:
    """
    Caso de uso: apertura de caja.

    El operador declara el fondo inicial —el efectivo de cambio con el que
    arranca—. Sin ese dato el corte no tiene línea base y cualquier diferencia
    sería ininterpretable.
    """
    momento = momento or timezone.now()

    if operador is None or not getattr(operador, "pk", None):
        raise ErrorConfiguracion(
            "La apertura de turno requiere un operador identificado: el corte "
            "se atribuye a una persona, no al sistema."
        )
    if fondo_inicial < 0:
        raise ErrorConfiguracion("El fondo inicial no puede ser negativo.")

    if Turno.objects.filter(operador=operador, estado=EstadoTurno.ABIERTO).exists():
        raise TurnoYaAbierto(
            "Este operador ya tiene un turno abierto. Ciérrelo antes de abrir "
            "uno nuevo."
        )

    turno = Turno.objects.create(
        operador=operador,
        fondo_inicial=fondo_inicial,
        abierto_en=momento,
        estado=EstadoTurno.ABIERTO,
        observaciones=observaciones,
    )
    logger.info(
        "Turno abierto | turno=%s operador=%s fondo=%s",
        turno.pk,
        getattr(operador, "username", operador),
        fondo_inicial,
    )
    return turno


def _importes_del_turno(turno: Turno) -> list[Decimal]:
    """Importes de los folios cobrados durante el turno, en orden de cierre."""
    return list(
        Folio.objects.filter(turno=turno, estado=EstadoFolio.CERRADO)
        .order_by("salida_en")
        .values_list("importe", flat=True)
    )


def _importes_pension_del_turno(turno: Turno) -> list[Decimal]:
    """
    Montos de los pagos de pensión vigentes del turno.

    Un pago cancelado no suma: se canceló mientras el turno seguía abierto,
    que es la única ventana en que se permite, y su efectivo se devolvió.
    """
    return list(
        PagoPension.objects.filter(turno=turno, estado=EstadoPagoPension.VIGENTE)
        .order_by("creado_en")
        .values_list("monto", flat=True)
    )


def _importes_locker_del_turno(turno: Turno) -> list[Decimal]:
    """
    Importes de las rentas de locker cobradas en el turno.

    Una renta cancelada no suma: solo se cancela sin cobrar, de modo que
    nunca movió efectivo.
    """
    return list(
        RentaLocker.objects.filter(turno=turno, estado=EstadoRenta.CERRADA)
        .order_by("salida_en")
        .values_list("importe", flat=True)
    )


def resumen_operativo(turno: Turno) -> dict:
    """
    Avance del turno **sin revelar importes**.

    Es la vista que el operador puede consultar mientras su turno está abierto.
    Informa cuántos folios ha cobrado y cuántos siguen dentro, pero no el total
    de efectivo esperado: revelarlo anularía el cierre ciego, porque el conteo
    físico se ajustaría a esa cifra en lugar de ser independiente.
    """
    # «Cobrados» son los boletos que movieron efectivo, igual que en el corte
    # (`calcular_corte` separa los de importe cero). Antes aquí se contaban
    # todos los cerrados, cortesías incluidas, de modo que el turno abierto
    # decía «3 cobrados, 1 cortesía» y su corte «2 cobrados, 1 cortesía»: la
    # misma palabra con dos significados en dos pantallas consecutivas.
    agregados = Folio.objects.filter(turno=turno).aggregate(
        cobrados=Count(
            "id",
            filter=Q(estado=EstadoFolio.CERRADO, importe__gt=Decimal("0.00")),
        ),
        cortesias=Count(
            "id",
            filter=Q(
                estado=EstadoFolio.CERRADO,
                importe=Decimal("0.00"),
                pension__isnull=True,
            ),
        ),
    )
    return {
        "turno": turno.pk,
        "operador": getattr(turno.operador, "username", str(turno.operador)),
        "abierto_en": turno.abierto_en,
        "estado": turno.estado,
        "folios_cobrados": agregados["cobrados"] or 0,
        "folios_cortesia": agregados["cortesias"] or 0,
        # Cuántos pagos de pensión, nunca cuánto: revelar el importe anularía
        # el cierre ciego igual que revelar el de los boletos.
        "pagos_pension": PagoPension.objects.filter(
            turno=turno, estado=EstadoPagoPension.VIGENTE
        ).count(),
        # Igual con los lockers: cuántos, nunca cuánto.
        "cobros_locker": RentaLocker.objects.filter(
            turno=turno, estado=EstadoRenta.CERRADA, importe__gt=Decimal("0.00")
        ).count(),
        "folios_abiertos_en_patio": Folio.objects.filter(
            estado=EstadoFolio.ABIERTO
        ).count(),
    }


def turnos_abiertos():
    """
    Turnos abiertos ahora mismo, del más antiguo al más reciente.

    Es lo que el perfil administrativo necesita ver al entrar a «Turno y
    corte»: qué cajas están operando, desde cuándo y con quién. Hasta ahora
    esa pantalla solo resolvía el turno del propio usuario, de modo que el
    dueño veía «Abrir turno de caja» mientras su cajero llevaba horas
    cobrando, y la cifra esperada —que la vista dice no ocultarle— no
    aparecía en ninguna parte.

    No revela nada por sí misma: quien la invoque decide a quién mostrar los
    importes. La regla del cierre ciego vive en la vista.
    """
    return (
        Turno.objects.select_related("operador")
        .filter(estado=EstadoTurno.ABIERTO)
        .order_by("abierto_en")
    )


def calcular_resumen(turno: Turno, efectivo_declarado: Decimal | None = None) -> ResumenCorte:
    """
    Corte completo del turno, con importes.

    Uso restringido: mientras el turno está abierto, esta información no debe
    mostrarse al propio operador antes de su conteo. La interfaz de caja la
    invoca únicamente **después** de recibir el efectivo declarado; el perfil
    administrativo puede consultarla en cualquier momento.
    """
    if turno.estado == EstadoTurno.CERRADO and efectivo_declarado is None:
        # Un turno ya cortado devuelve su fotografía, no un recálculo: la cifra
        # declarada por el operador es inmutable.
        return ResumenCorte(
            fondo_inicial=turno.fondo_inicial,
            total_cobrado=turno.total_cobrado or Decimal("0.00"),
            efectivo_esperado=turno.efectivo_esperado or turno.fondo_inicial,
            folios_cobrados=turno.folios_cobrados or 0,
            folios_cortesia=turno.folios_cortesia or 0,
            efectivo_declarado=turno.efectivo_declarado,
            diferencia=turno.diferencia,
            total_pensiones=turno.total_pensiones or Decimal("0.00"),
            pagos_pension=turno.pagos_pension or 0,
            total_lockers=turno.total_lockers or Decimal("0.00"),
            cobros_locker=turno.cobros_locker or 0,
        )

    return calcular_corte(
        fondo_inicial=turno.fondo_inicial,
        importes_cobrados=_importes_del_turno(turno),
        efectivo_declarado=efectivo_declarado,
        importes_pension=_importes_pension_del_turno(turno),
        importes_locker=_importes_locker_del_turno(turno),
    )


@transaction.atomic
def cerrar_turno(
    *,
    turno_id: int,
    efectivo_declarado: Decimal,
    momento: datetime | None = None,
    observaciones: str = "",
    permitir_folios_abiertos: bool = True,
    cerrado_por=None,
    motivo_cierre: str = "",
) -> tuple[Turno, ResumenCorte]:
    """
    Caso de uso: cierre ciego y corte de caja.

    El operador entrega la cifra que contó físicamente; solo entonces se
    calcula y revela la diferencia. El resultado se graba como fotografía
    inmutable en el turno.

    `permitir_folios_abiertos` se deja en verdadero por omisión porque es la
    realidad operativa: al terminar un turno siempre quedan vehículos dentro,
    y sus folios se cobrarán en el siguiente. Ponerlo en falso fuerza a vaciar
    el patio antes de cortar, lo cual solo aplica a un cierre de jornada.

    `cerrado_por` es quien contó y cierra. Si es alguien distinto del
    operador —el perfil administrativo cerrando el turno de un cajero que se
    fue sin cortar—, `motivo_cierre` es obligatorio y queda en las
    observaciones: un corte que no firmó su operador tiene que decir por qué.
    Quién puede hacerlo lo decide la vista, igual que en `ajustar_corte`.
    """
    momento = momento or timezone.now()

    if efectivo_declarado is None:
        raise ErrorConfiguracion(
            "El cierre requiere el efectivo contado. Un corte sin conteo "
            "físico no verifica nada."
        )
    if efectivo_declarado < 0:
        raise ErrorConfiguracion("El efectivo declarado no puede ser negativo.")

    turno = Turno.objects.select_for_update().filter(pk=turno_id).first()
    if turno is None:
        raise ErrorConfiguracion(f"No existe el turno {turno_id}.")
    if turno.estado != EstadoTurno.ABIERTO:
        raise TurnoYaCerrado(
            f"El turno {turno.pk} ya fue cortado el "
            f"{turno.cerrado_en:%Y-%m-%d %H:%M}."
        )

    cierre_ajeno = cerrado_por is not None and cerrado_por.pk != turno.operador_id
    if cierre_ajeno and not justificacion_suficiente(motivo_cierre):
        raise ErrorConfiguracion(
            "Explique por qué cierra el turno de otro operador. El corte "
            "quedará a su nombre y sin ese motivo no se entiende después."
        )

    if not permitir_folios_abiertos:
        pendientes = Folio.objects.filter(estado=EstadoFolio.ABIERTO).count()
        if pendientes:
            raise TurnoConFoliosAbiertos(
                f"Quedan {pendientes} boletos abiertos en el patio. Su cobro "
                "caería en el turno siguiente y distorsionaría ambos cortes."
            )

    resumen = calcular_corte(
        fondo_inicial=turno.fondo_inicial,
        importes_cobrados=_importes_del_turno(turno),
        efectivo_declarado=efectivo_declarado,
        importes_pension=_importes_pension_del_turno(turno),
        importes_locker=_importes_locker_del_turno(turno),
    )

    turno.estado = EstadoTurno.CERRADO
    turno.cerrado_en = momento
    turno.efectivo_declarado = resumen.efectivo_declarado
    turno.total_cobrado = resumen.total_cobrado
    turno.efectivo_esperado = resumen.efectivo_esperado
    turno.diferencia = resumen.diferencia
    turno.folios_cobrados = resumen.folios_cobrados
    turno.folios_cortesia = resumen.folios_cortesia
    turno.total_pensiones = resumen.total_pensiones
    turno.pagos_pension = resumen.pagos_pension
    turno.total_lockers = resumen.total_lockers
    turno.cobros_locker = resumen.cobros_locker
    turno.resumen = resumen.a_dict()
    if cerrado_por is not None:
        turno.cerrado_por = cerrado_por
    if cierre_ajeno:
        turno.resumen["cerrado_por"] = getattr(cerrado_por, "username", str(cerrado_por))
        nota = (
            f"[Cerrado por {getattr(cerrado_por, 'username', cerrado_por)} en "
            f"lugar de {getattr(turno.operador, 'username', turno.operador)}] "
            f"{motivo_cierre.strip()}"
        )
        turno.observaciones = f"{turno.observaciones}\n{nota}".strip()
    if observaciones:
        turno.observaciones = f"{turno.observaciones}\n{observaciones}".strip()
    turno.save()

    # El faltante o sobrante se registra en nivel WARNING: debe destacar en la
    # bitácora sin que nadie tenga que buscarlo.
    # El cierre de un turno ajeno también va en WARNING aunque cuadre: es
    # excepcional por definición y la bitácora debe permitir contarlo.
    nivel = logger.info if resumen.cuadra and not cierre_ajeno else logger.warning
    nivel(
        "Turno cerrado | turno=%s operador=%s cerrado_por=%s esperado=%s "
        "declarado=%s diferencia=%s",
        turno.pk,
        getattr(turno.operador, "username", turno.operador),
        getattr(turno.quien_cerro, "username", turno.quien_cerro),
        resumen.efectivo_esperado,
        resumen.efectivo_declarado,
        resumen.diferencia,
    )
    return turno, resumen


# --- Corrección de un corte ya firmado --------------------------------------


def veredicto_del_corte(turno: Turno) -> dict:
    """
    Qué debe leerse hoy sobre este corte: cuadra, falta o sobra.

    Existe para que la regla «si hay ajuste, la cifra válida es la ajustada»
    se escriba una sola vez. Estaba a punto de repetirse en la pantalla del
    corte, en el reporte y en el PDF, y basta con olvidarla en uno de los tres
    para que un documento que alguien firma declare un faltante ya corregido.

    Devuelve las dos cifras, no solo la vigente: el comprobante debe poder
    mostrar de dónde se partió. Un ajuste que oculta la diferencia original
    sería un borrado con otro nombre.
    """
    vigente = turno.diferencia_vigente
    return {
        "diferencia": vigente,
        "diferencia_original": turno.diferencia,
        "efectivo_vigente": turno.efectivo_vigente,
        "ajustado": turno.tiene_ajuste,
        # Cuál de las dos cifras se corrigió. El comprobante las presenta
        # distinto: una corrección del cambio mueve «Debería haber en caja»
        # y deja intacto lo contado; una de lo contado, al revés.
        "efectivo_corregido": turno.efectivo_ajustado is not None,
        "fondo_corregido": turno.tiene_ajuste_fondo,
        "fondo_vigente": turno.fondo_vigente,
        "esperado_vigente": turno.esperado_vigente,
        "cuadra": vigente is not None and vigente == Decimal("0.00"),
        "hay_faltante": vigente is not None and vigente < 0,
        "hay_sobrante": vigente is not None and vigente > 0,
    }


@transaction.atomic
def ajustar_corte(
    *,
    turno_id: int,
    efectivo_corregido: Decimal,
    motivo: str,
    justificacion: str,
    autorizo,
    momento: datetime | None = None,
) -> tuple[Turno, AjusteCorte, ResultadoAjuste]:
    """
    Caso de uso: corregir el efectivo declarado de un corte ya cerrado.

    Nace de un cierre equivocado en producción —un turno cortado con $140
    menos de los que había en caja— que el sistema no permitía enmendar. El
    operador no se puede desdecir y el administrador no tenía más opción que
    convivir con un faltante inexistente en el histórico.

    Lo que hace y lo que deliberadamente **no** hace:

    * No reabre el turno. Reabrir obligaría a repetir el cierre ciego, y el
      cierre ciego ya cumplió su función: el operador contó sin conocer el
      esperado. Repetirlo ahora, con la cifra esperada a la vista, no
      verificaría nada.
    * No reescribe `efectivo_declarado` ni `diferencia`. La cifra que el
      operador declaró es un hecho, y los hechos no se editan. Queda en el
      turno tal como se firmó.
    * Sí registra un asiento con la cifra correcta, el motivo, la
      justificación escrita y quién respondió por ella, y actualiza los campos
      derivados para que los reportes lean la realidad sin recorrer la
      bitácora.

    Se parte del efectivo **vigente** —el del último ajuste si ya hubo uno— y
    no del original, para que dos correcciones sucesivas se acumulen en lugar
    de pisarse.
    """
    momento = momento or timezone.now()

    if autorizo is None or not getattr(autorizo, "pk", None):
        raise ErrorConfiguracion(
            "El ajuste de un corte requiere un administrador identificado: "
            "una corrección de caja sin responsable no es auditable."
        )
    if efectivo_corregido is None:
        raise ErrorConfiguracion("Capture el efectivo real que había en caja.")
    if efectivo_corregido < 0:
        raise ErrorConfiguracion("El efectivo real no puede ser negativo.")
    # `FONDO` no se acepta aquí: es el motivo de la corrección del cambio de
    # apertura (`corregir_fondo`). Un ajuste de lo contado rotulado así diría
    # en la bitácora que se corrigió una cifra que nadie tocó.
    if motivo not in MotivoAjuste.values or motivo == MotivoAjuste.FONDO:
        raise ErrorConfiguracion(f"Motivo de ajuste desconocido: {motivo!r}.")
    if not justificacion_suficiente(justificacion):
        raise AjusteNoAplicable(
            "Explique qué pasó. Una justificación de una palabra no permite "
            "auditar la corrección meses después."
        )

    turno = Turno.objects.select_for_update().filter(pk=turno_id).first()
    if turno is None:
        raise ErrorConfiguracion(f"No existe el turno {turno_id}.")
    if turno.estado != EstadoTurno.CERRADO:
        raise AjusteNoAplicable(
            f"El turno {turno.pk} todavía está abierto: no hay corte que "
            "corregir. Ciérrelo con la cifra correcta."
        )

    # El esperado es la cifra que el sistema calculó al cerrar. Se toma de la
    # fotografía y no se recalcula: recalcularlo ahora, con folios que pueden
    # haberse cobrado después, cambiaría la base contra la que el operador
    # contó y el ajuste dejaría de ser comparable con el cierre.
    #
    # Se lee el esperado **vigente**: si antes se corrigió el cambio de
    # apertura, la base contra la que se compara lo contado es la corregida.
    esperado = turno.esperado_vigente
    if esperado is None:
        raise AjusteNoAplicable(
            f"El turno {turno.pk} no tiene corte grabado y no puede ajustarse."
        )

    resultado = calcular_ajuste(
        efectivo_esperado=esperado,
        efectivo_declarado_vigente=turno.efectivo_vigente,
        efectivo_corregido=efectivo_corregido,
    )
    if resultado.sin_efecto:
        raise AjusteNoAplicable(
            "El efectivo capturado es idéntico al que ya tiene el corte: no "
            "hay nada que corregir."
        )

    ajuste = AjusteCorte.objects.create(
        turno=turno,
        efectivo_esperado=resultado.efectivo_esperado,
        efectivo_anterior=resultado.efectivo_anterior,
        efectivo_nuevo=resultado.efectivo_nuevo,
        monto=resultado.monto,
        diferencia_anterior=resultado.diferencia_anterior,
        diferencia_nueva=resultado.diferencia_nueva,
        motivo=motivo,
        justificacion=justificacion.strip(),
        autorizo=autorizo,
        creado_en=momento,
    )

    turno.efectivo_ajustado = resultado.efectivo_nuevo
    turno.diferencia_ajustada = resultado.diferencia_nueva
    # El resumen del corte lleva anexo el rastro de los ajustes. Así el JSON
    # que sustenta el comprobante sigue bastando por sí solo para reconstruir
    # el documento, sin consultar otra tabla.
    resumen = dict(turno.resumen or {})
    resumen.setdefault("ajustes", []).append(
        {
            **resultado.a_dict(),
            "motivo": motivo,
            "justificacion": justificacion.strip(),
            "autorizo": getattr(autorizo, "username", str(autorizo)),
            "registrado_en": momento.isoformat(),
        }
    )
    resumen["diferencia_vigente"] = str(resultado.diferencia_nueva)
    turno.resumen = resumen
    turno.save(
        update_fields=["efectivo_ajustado", "diferencia_ajustada", "resumen"]
    )

    # WARNING siempre, incluso cuando el ajuste deja la caja cuadrada. Que un
    # corte firmado se corrija es excepcional por definición, y la bitácora
    # debe permitir contar cuántas veces pasa y a quién: un patrón de ajustes
    # que siempre cuadran la caja es exactamente lo que se vería si alguien
    # usara esta función para tapar faltantes.
    logger.warning(
        "Corte ajustado | turno=%s autorizo=%s esperado=%s antes=%s ahora=%s "
        "monto=%s diferencia=%s->%s motivo=%s",
        turno.pk,
        getattr(autorizo, "username", autorizo),
        resultado.efectivo_esperado,
        resultado.efectivo_anterior,
        resultado.efectivo_nuevo,
        resultado.monto,
        resultado.diferencia_anterior,
        resultado.diferencia_nueva,
        motivo,
    )
    return turno, ajuste, resultado


@transaction.atomic
def corregir_fondo(
    *,
    turno_id: int,
    fondo_corregido: Decimal,
    justificacion: str,
    autorizo,
    momento: datetime | None = None,
) -> tuple[Turno, AjusteCorte, ResultadoAjusteFondo]:
    """
    Caso de uso: corregir el cambio de apertura de un corte ya cerrado.

    Nace de otro cierre equivocado en producción: un turno se abrió declarando
    $9,000 de cambio que no existían. `ajustar_corte` no lo resolvía —solo
    corrige lo contado— y usarlo para cuadrar obligaba a declarar $9,000 de
    efectivo que nunca estuvieron, que después inflaban el efectivo esperado
    y contado del periodo.

    Mismo criterio que `ajustar_corte`:

    * No reescribe `fondo_inicial` ni `efectivo_esperado`: lo declarado al
      abrir y lo que el sistema calculó con ello quedan como se firmaron.
    * Registra un asiento con el cambio anterior, el real, la justificación y
      quién respondió, y deja en el turno las cifras vigentes
      (`fondo_ajustado`, `esperado_ajustado`, `diferencia_ajustada`) para que
      comprobante y reportes lean la realidad sin recorrer la bitácora.
    * No toca lo contado. Si además el conteo estaba mal, eso se corrige
      aparte con `ajustar_corte`; los dos asientos se acumulan.

    Solo aplica a turnos cerrados: es la corrección de un corte. Quién puede
    hacerlo lo decide la vista.
    """
    momento = momento or timezone.now()

    if autorizo is None or not getattr(autorizo, "pk", None):
        raise ErrorConfiguracion(
            "La corrección del cambio de apertura requiere un administrador "
            "identificado: una corrección de caja sin responsable no es "
            "auditable."
        )
    if fondo_corregido is None:
        raise ErrorConfiguracion("Capture el cambio con que realmente abrió la caja.")
    if fondo_corregido < 0:
        raise ErrorConfiguracion("El cambio de apertura no puede ser negativo.")
    if not justificacion_suficiente(justificacion):
        raise AjusteNoAplicable(
            "Explique qué pasó. Una justificación de una palabra no permite "
            "auditar la corrección meses después."
        )

    turno = Turno.objects.select_for_update().filter(pk=turno_id).first()
    if turno is None:
        raise ErrorConfiguracion(f"No existe el turno {turno_id}.")
    if turno.estado != EstadoTurno.CERRADO:
        raise AjusteNoAplicable(
            f"El turno {turno.pk} todavía está abierto: no hay corte que "
            "corregir."
        )
    if turno.esperado_vigente is None or turno.efectivo_vigente is None:
        raise AjusteNoAplicable(
            f"El turno {turno.pk} no tiene corte grabado y no puede corregirse."
        )

    resultado = calcular_ajuste_fondo(
        fondo_vigente=turno.fondo_vigente,
        fondo_corregido=fondo_corregido,
        efectivo_esperado_vigente=turno.esperado_vigente,
        efectivo_contado_vigente=turno.efectivo_vigente,
    )
    if resultado.sin_efecto:
        raise AjusteNoAplicable(
            "El cambio capturado es idéntico al que ya tiene el corte: no hay "
            "nada que corregir."
        )

    ajuste = AjusteCorte.objects.create(
        turno=turno,
        # El esperado ya corregido: el asiento explica por sí solo la
        # diferencia que deja. El anterior se deduce de las dos cifras del
        # cambio.
        efectivo_esperado=resultado.esperado_nuevo,
        efectivo_anterior=resultado.efectivo_contado,
        efectivo_nuevo=resultado.efectivo_contado,
        monto=Decimal("0.00"),
        diferencia_anterior=resultado.diferencia_anterior,
        diferencia_nueva=resultado.diferencia_nueva,
        fondo_anterior=resultado.fondo_anterior,
        fondo_nuevo=resultado.fondo_nuevo,
        motivo=MotivoAjuste.FONDO,
        justificacion=justificacion.strip(),
        autorizo=autorizo,
        creado_en=momento,
    )

    turno.fondo_ajustado = resultado.fondo_nuevo
    turno.esperado_ajustado = resultado.esperado_nuevo
    turno.diferencia_ajustada = resultado.diferencia_nueva
    resumen = dict(turno.resumen or {})
    resumen.setdefault("ajustes", []).append(
        {
            **resultado.a_dict(),
            "motivo": MotivoAjuste.FONDO.value,
            "justificacion": justificacion.strip(),
            "autorizo": getattr(autorizo, "username", str(autorizo)),
            "registrado_en": momento.isoformat(),
        }
    )
    resumen["diferencia_vigente"] = str(resultado.diferencia_nueva)
    resumen["fondo_vigente"] = str(resultado.fondo_nuevo)
    resumen["efectivo_esperado_vigente"] = str(resultado.esperado_nuevo)
    turno.resumen = resumen
    turno.save(
        update_fields=[
            "fondo_ajustado",
            "esperado_ajustado",
            "diferencia_ajustada",
            "resumen",
        ]
    )

    # WARNING siempre, por el mismo motivo que en `ajustar_corte`.
    logger.warning(
        "Cambio de apertura corregido | turno=%s autorizo=%s cambio=%s->%s "
        "esperado=%s->%s contado=%s diferencia=%s->%s",
        turno.pk,
        getattr(autorizo, "username", autorizo),
        resultado.fondo_anterior,
        resultado.fondo_nuevo,
        resultado.esperado_anterior,
        resultado.esperado_nuevo,
        resultado.efectivo_contado,
        resultado.diferencia_anterior,
        resultado.diferencia_nueva,
    )
    return turno, ajuste, resultado


def ajustes_del_turno(turno: Turno):
    """Bitácora de correcciones del turno, de la más antigua a la más reciente."""
    return (
        AjusteCorte.objects.select_related("autorizo")
        .filter(turno=turno)
        .order_by("creado_en")
    )


def reporte_por_rango(desde: datetime, hasta: datetime) -> dict:
    """
    Reporte administrativo de un periodo, con independencia de los turnos.

    Responde a la pregunta del dueño: cuánto se cobró, cuántos vehículos
    entraron y cuánta cortesía se otorgó entre dos fechas. Se resuelve con
    consultas agregadas en la base, no recorriendo folios en memoria.
    """
    if hasta < desde:
        raise ErrorConfiguracion("El rango de fechas está invertido.")

    cobrados = Folio.objects.filter(
        estado=EstadoFolio.CERRADO, salida_en__gte=desde, salida_en__lte=hasta
    )
    agregados = cobrados.aggregate(
        total=Sum("importe"),
        minutos=Sum("minutos"),
        salidas=Count("id"),
        # «Boletos cobrados» con la misma definición que el corte
        # (`calcular_corte`): los que movieron efectivo. Antes aquí se contaban
        # todas las salidas, cortesías incluidas, y el reporte de un día decía
        # «5 cobrados» donde el corte del único turno de ese día decía 4.
        # Incluye el excedente que paga un pensionado vencido: es efectivo y
        # el corte también lo cuenta.
        folios=Count("id", filter=Q(importe__gt=Decimal("0.00"))),
        # Las salidas de pensionado cubiertas también valen $0 y no son
        # cortesías: contarlas así ocultaría las cortesías reales.
        cortesias=Count(
            "id", filter=Q(importe=Decimal("0.00"), pension__isnull=True)
        ),
        pensionados=Count("id", filter=Q(pension__isnull=False)),
    )
    folios = agregados["folios"] or 0
    salidas = agregados["salidas"] or 0
    pagos = PagoPension.objects.filter(
        estado=EstadoPagoPension.VIGENTE, creado_en__gte=desde, creado_en__lte=hasta
    ).aggregate(total=Sum("monto"), pagos=Count("id"), dias=Sum("dias"))
    lockers = RentaLocker.objects.filter(
        estado=EstadoRenta.CERRADA,
        importe__gt=Decimal("0.00"),
        salida_en__gte=desde,
        salida_en__lte=hasta,
    ).aggregate(total=Sum("importe"), cobros=Count("id"))
    total = agregados["total"] or Decimal("0.00")
    minutos = agregados["minutos"] or 0

    return {
        "desde": desde,
        "hasta": hasta,
        "folios_cobrados": folios,
        "folios_cortesia": agregados["cortesias"] or 0,
        # Todas las salidas del periodo: cobradas, cortesías y salidas de
        # pensionado cubiertas. Es el total que corresponde al listado.
        "salidas": salidas,
        "total_cobrado": total,
        "minutos_totales": minutos,
        # Promedios útiles para detectar anomalías de tarificación o de captura.
        # El importe se promedia sobre los boletos que pagaron: dividir entre
        # todas las salidas hacía que cada cortesía bajara el promedio, y el
        # indicador dejaba de decir cuánto paga quien paga. La permanencia sí
        # se promedia sobre todas: el tiempo en el patio no depende de cobrar.
        "importe_promedio": (total / folios).quantize(Decimal("0.01")) if folios else Decimal("0.00"),
        "minutos_promedio": round(minutos / salidas, 1) if salidas else 0.0,
        "turnos_cerrados": Turno.objects.filter(
            estado=EstadoTurno.CERRADO, cerrado_en__gte=desde, cerrado_en__lte=hasta
        ).count(),
        # Pensiones del periodo: el ingreso va aparte del de boletos para que
        # «total cobrado» siga significando lo mismo que en todos los reportes
        # anteriores.
        "salidas_pension": agregados["pensionados"] or 0,
        "pensiones_cobradas": pagos["total"] or Decimal("0.00"),
        "pagos_pension": pagos["pagos"] or 0,
        "dias_pension": pagos["dias"] or 0,
        # Lockers del periodo, también en su propio renglón.
        "lockers_cobrados": lockers["total"] or Decimal("0.00"),
        "cobros_locker": lockers["cobros"] or 0,
        "ingreso_total": (
            total
            + (pagos["total"] or Decimal("0.00"))
            + (lockers["total"] or Decimal("0.00"))
        ),
    }


# --- Vigilancia del turno abierto -------------------------------------------
#
# El sistema avisaba en rojo cuando **no** había turno abierto —porque eso
# impide cobrar— y callaba cuando había uno abierto desde hacía catorce horas.
# Avisaba de lo que estorba y no de lo que hace daño en silencio: un turno que
# cruza la noche mezcla el efectivo de dos días y la diferencia del corte deja
# de ser interpretable, que es la única herramienta de control sobre la caja.

# A partir de cuántas horas un turno abierto deja de ser normal. Una jornada
# larga de caseta cabe de sobra; doce horas significan casi siempre que nadie
# cerró.
HORAS_TURNO_LARGO = 12


def estado_del_turno(turno: Turno, ahora: datetime | None = None) -> dict:
    """
    Cuánto lleva abierto un turno y si ya debería haberse cerrado.

    Devuelve un diccionario y no un booleano porque la pantalla necesita las
    dos cosas: decidir si avisa y decir cuánto lleva. El cálculo vive aquí, y
    no en la plantilla, porque de él depende que se pueda cobrar o no.

    `de_otro_dia` se mide sobre la fecha **local**, no sobre horas
    transcurridas: un turno abierto a las 23:50 y revisado a las 00:10 lleva
    veinte minutos, pero ya pertenece a otra jornada de caja y su corte
    mezclaría el efectivo de dos días.
    """
    ahora = ahora or timezone.now()
    transcurrido = ahora - turno.abierto_en
    horas = transcurrido.total_seconds() / 3600

    abierto_local = timezone.localtime(turno.abierto_en).date()
    hoy_local = timezone.localtime(ahora).date()
    de_otro_dia = abierto_local < hoy_local

    return {
        "horas": horas,
        "horas_enteras": int(horas),
        "minutos_restantes": int((horas - int(horas)) * 60),
        "de_otro_dia": de_otro_dia,
        "es_largo": horas >= HORAS_TURNO_LARGO or de_otro_dia,
        "abierto_en": turno.abierto_en,
    }


def exige_cierre_antes_de_cobrar(turno: Turno, ahora: datetime | None = None) -> bool:
    """
    Si este turno debe cerrarse antes de aceptar un cobro más.

    Solo cuando viene de otra jornada. Un turno largo del mismo día se avisa,
    pero no se frena: el operador puede llevar doce horas legítimas de caseta
    y un vehículo en la rampa no espera a que alguien cuadre la caja.

    No vive dentro de `registrar_salida` a propósito. Ahí afectaría también a
    la API, que existe para integraciones que no operan caja —pensiones, cobro
    con terminal, conciliaciones— y donde este freno no significa nada. El
    problema que resuelve es de la caja, y en la caja se aplica.
    """
    return estado_del_turno(turno, ahora)["de_otro_dia"]
