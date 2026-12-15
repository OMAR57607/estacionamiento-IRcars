"""
Modelos de persistencia (capa de infraestructura).

Criterios de diseño aplicados:

* **Integridad en la base, no solo en el código.** Las reglas "un cajón no
  puede tener dos folios abiertos" y "una placa no puede entrar dos veces sin
  salir" se expresan como restricciones únicas parciales de PostgreSQL. Si dos
  cajas registran una entrada en el mismo milisegundo, la base rechaza la
  segunda. Validar únicamente en Python dejaría una condición de carrera.

* **Importes reproducibles.** Al cobrar, los parámetros de la tarifa se copian
  al folio. Si mañana sube la cuota, el folio de ayer sigue explicando su
  propio importe. Sin esta copia, cualquier cambio de precio reescribiría la
  historia contable.

* **Borrado protegido.** Tarifas y cajones referidos por folios no pueden
  eliminarse (`PROTECT`): la trazabilidad de un movimiento con efecto
  económico no debe romperse.
"""
from __future__ import annotations

import uuid
from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone

from .domain.tarifas import ParametrosTarifa
from .domain import lockers as lockers_dominio


class TipoCajon(models.TextChoices):
    """Clasificación del espacio. Condiciona la asignación en la entrada."""

    AUTOMOVIL = "AUTO", "Automóvil"
    MOTOCICLETA = "MOTO", "Motocicleta"
    ACCESIBLE = "ACCESIBLE", "Accesible (personas con discapacidad)"


class TipoVehiculo(models.TextChoices):
    """
    Lo que determina **qué precio se cobra**.

    Se declara aparte de `TipoCajon` aunque los valores se parezcan, porque
    responden a preguntas distintas: el tipo de cajón dice dónde cabe el
    vehículo —y por eso incluye «accesible», que es un espacio reservado, no
    una clase de vehículo— y el tipo de vehículo dice cuánto paga. Un auto
    estacionado en un cajón accesible paga tarifa de auto.

    Mezclarlos obligaría a decidir qué cobra un «cajón accesible», que es una
    pregunta sin respuesta.
    """

    AUTOMOVIL = "AUTO", "Automóvil"
    MOTOCICLETA = "MOTO", "Motocicleta"

    @classmethod
    def desde_cajon(cls, tipo_cajon: str) -> str:
        """Qué precio corresponde a quien pide un cajón de este tipo."""
        return (
            cls.MOTOCICLETA
            if tipo_cajon == TipoCajon.MOTOCICLETA
            else cls.AUTOMOVIL
        )


class EstadoFolio(models.TextChoices):
    ABIERTO = "ABIERTO", "Abierto"
    CERRADO = "CERRADO", "Cerrado y liquidado"
    CANCELADO = "CANCELADO", "Cancelado"


class EstadoTurno(models.TextChoices):
    ABIERTO = "ABIERTO", "Abierto"
    CERRADO = "CERRADO", "Cerrado"


class Turno(models.Model):
    """
    Turno de caja: la unidad del corte.

    Cada cobro queda adscrito al turno en que ocurrió, de modo que el corte
    sea reconstruible y atribuible a un operador identificado.

    Los campos del corte (`total_cobrado`, `efectivo_esperado`, `diferencia`)
    se graban como fotografía en el momento del cierre. Son redundantes
    respecto a los folios a propósito: un corte firmado no debe recalcularse
    después, porque un recálculo con datos posteriores cambiaría una cifra ya
    declarada por el operador.
    """

    operador = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="turnos",
        verbose_name="operador",
    )
    estado = models.CharField(
        "estado", max_length=10, choices=EstadoTurno.choices, default=EstadoTurno.ABIERTO
    )

    fondo_inicial = models.DecimalField(
        "fondo inicial",
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Efectivo con el que inicia la caja (cambio).",
    )
    abierto_en = models.DateTimeField("abierto en", default=timezone.now)
    cerrado_en = models.DateTimeField("cerrado en", null=True, blank=True)
    # Quién contó el efectivo y cerró. Casi siempre es el propio operador; el
    # perfil administrativo puede cerrar el turno de otro cuando éste se fue
    # sin cortar. Sin este campo, ese corte aparecería firmado por un cajero
    # que no contó nada. Nulo en los turnos cerrados antes de que existiera:
    # entonces solo el operador podía cerrar, y es él quien cerró.
    cerrado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="turnos_cortados",
        verbose_name="cerrado por",
    )

    # --- Fotografía del corte (se graba al cerrar) -------------------------
    efectivo_declarado = models.DecimalField(
        "efectivo declarado",
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Efectivo contado físicamente por el operador (cierre ciego).",
    )
    total_cobrado = models.DecimalField(
        "total cobrado", max_digits=12, decimal_places=2, null=True, blank=True
    )
    efectivo_esperado = models.DecimalField(
        "efectivo esperado", max_digits=12, decimal_places=2, null=True, blank=True
    )
    diferencia = models.DecimalField(
        "diferencia",
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Positiva = sobrante; negativa = faltante.",
    )
    folios_cobrados = models.PositiveIntegerField(
        "folios cobrados", null=True, blank=True
    )
    folios_cortesia = models.PositiveIntegerField(
        "folios en cortesía", null=True, blank=True
    )
    resumen = models.JSONField(
        "resumen del corte",
        null=True,
        blank=True,
        help_text="Detalle emitido por el motor de corte. Base del comprobante.",
    )
    observaciones = models.TextField("observaciones", blank=True)

    # --- Pensiones cobradas en el turno ------------------------------------
    #
    # Fotografía del cierre, como el resto de los campos de arriba. Va aparte
    # de `total_cobrado` para que esa cifra conserve su significado —boletos
    # cobrados— y el comprobante pueda decir de dónde salió cada peso. `NULL`
    # en los turnos cerrados antes de que existieran las pensiones.
    total_pensiones = models.DecimalField(
        "total de pensiones cobradas",
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
    )
    pagos_pension = models.PositiveIntegerField(
        "pagos de pensión", null=True, blank=True
    )
    # Rentas de locker cobradas en el turno, con el mismo criterio que las
    # pensiones: fotografía del cierre, en su propio renglón y `NULL` en los
    # turnos cerrados antes de que existieran los lockers.
    total_lockers = models.DecimalField(
        "total de lockers cobrados",
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
    )
    cobros_locker = models.PositiveIntegerField(
        "cobros de locker", null=True, blank=True
    )

    # --- Corrección del corte (ver AjusteCorte) ----------------------------
    #
    # El corte cerrado es inmutable y los campos de arriba no se reescriben
    # nunca. Cuando la cifra declarada estaba mal —el caso que motivó esto:
    # un turno cerrado con $140 menos de los que había en caja—, la
    # corrección se registra como asiento aparte y su efecto acumulado se
    # refleja aquí.
    #
    # Son redundantes respecto a la bitácora de ajustes, igual que los
    # campos del corte son redundantes respecto a los folios, y por el mismo
    # motivo: el reporte de un mes consulta miles de turnos y recorrer sus
    # ajustes uno a uno para saber cuánto falta en caja convertiría una
    # consulta agregada en un recorrido en memoria. `NULL` significa «nunca
    # se ajustó», que no es lo mismo que «se ajustó a cero».
    efectivo_ajustado = models.DecimalField(
        "efectivo corregido",
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        help_text=(
            "Efectivo real tras la corrección administrativa. Vacío si el "
            "corte nunca se ajustó."
        ),
    )
    diferencia_ajustada = models.DecimalField(
        "diferencia corregida",
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Diferencia resultante del último ajuste aplicado.",
    )
    # Corrección del cambio de apertura. El ajuste de arriba corrige lo
    # contado; estos dos campos corrigen el otro lado de la resta, para el
    # caso en que lo mal declarado fue el cambio con que se abrió —un turno
    # abierto con $9,000 de cambio que nunca existieron—. `fondo_inicial` y
    # `efectivo_esperado` conservan lo que se declaró y lo que de ahí resultó;
    # aquí va la cifra que hoy se da por buena. `NULL` = nunca se corrigió.
    fondo_ajustado = models.DecimalField(
        "cambio de apertura corregido",
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        help_text=(
            "Cambio con que realmente abrió la caja. Vacío si el declarado "
            "al abrir nunca se corrigió."
        ),
    )
    esperado_ajustado = models.DecimalField(
        "efectivo esperado corregido",
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Efectivo esperado tras corregir el cambio de apertura.",
    )

    class Meta:
        verbose_name = "turno"
        verbose_name_plural = "turnos"
        ordering = ["-abierto_en"]
        constraints = [
            # Un operador no puede tener dos turnos abiertos: el efectivo
            # quedaría repartido entre dos cortes sin forma de reconciliarlo.
            models.UniqueConstraint(
                fields=["operador"],
                condition=models.Q(estado=EstadoTurno.ABIERTO),
                name="uq_operador_un_turno_abierto",
            ),
            # Un turno cerrado debe tener siempre fecha de cierre y conteo.
            models.CheckConstraint(
                condition=models.Q(estado=EstadoTurno.ABIERTO)
                | models.Q(cerrado_en__isnull=False, efectivo_declarado__isnull=False),
                name="ck_turno_cerrado_completo",
            ),
        ]
        indexes = [
            models.Index(fields=["estado", "abierto_en"], name="idx_turno_estado_fecha"),
        ]

    def __str__(self) -> str:
        return f"Turno {self.pk} · {self.operador} · {self.abierto_en:%Y-%m-%d %H:%M}"

    @property
    def quien_cerro(self):
        """Quién contó y cerró: el operador, salvo que lo cerrara otro."""
        return self.cerrado_por or self.operador

    @property
    def cerrado_por_otro(self) -> bool:
        """Si el turno lo cerró alguien distinto de su operador."""
        return self.cerrado_por_id is not None and self.cerrado_por_id != self.operador_id

    # Las tres propiedades siguientes existen para que ninguna pantalla,
    # reporte ni PDF tenga que recordar la regla «si hay ajuste usa el
    # ajustado». Escrita una vez, un olvido deja de poder mostrar la cifra
    # equivocada en un documento que alguien firma.

    @property
    def tiene_ajuste(self) -> bool:
        """Si el corte fue corregido después de cerrarse, en cualquier cifra."""
        return self.efectivo_ajustado is not None or self.fondo_ajustado is not None

    @property
    def tiene_ajuste_fondo(self) -> bool:
        """Si se corrigió el cambio con que se abrió."""
        return self.fondo_ajustado is not None

    @property
    def efectivo_vigente(self) -> Decimal | None:
        """Efectivo que el corte da por bueno hoy."""
        if self.efectivo_ajustado is not None:
            return self.efectivo_ajustado
        return self.efectivo_declarado

    @property
    def fondo_vigente(self) -> Decimal:
        """Cambio de apertura que el corte da por bueno hoy."""
        if self.fondo_ajustado is not None:
            return self.fondo_ajustado
        return self.fondo_inicial

    @property
    def esperado_vigente(self) -> Decimal | None:
        """
        Lo que debería haber en caja, ya con el cambio de apertura corregido.

        Es la cifra contra la que se compara lo contado y la que suman los
        reportes: sumar la del cierre contaría como esperado un cambio que
        nunca estuvo en la caja.
        """
        if self.esperado_ajustado is not None:
            return self.esperado_ajustado
        return self.efectivo_esperado

    @property
    def diferencia_vigente(self) -> Decimal | None:
        """
        Diferencia que el corte da por buena hoy.

        Es la cifra que debe leerse para saber si la caja cuadra. La original
        sigue disponible en `diferencia` y el comprobante muestra las dos:
        una sin la otra cuenta media historia.
        """
        # Se pregunta por la propia cifra y no por `efectivo_ajustado`: una
        # corrección del cambio de apertura también mueve la diferencia sin
        # tocar lo contado.
        if self.diferencia_ajustada is not None:
            return self.diferencia_ajustada
        return self.diferencia


class Tarifa(models.Model):
    """
    Cuadro tarifario vigente.

    Se conserva el histórico completo: las tarifas no se editan ni se borran,
    se desactivan y se crea una nueva. Esto permite responder con precisión
    qué precio estaba exhibido en una fecha determinada.
    """

    nombre = models.CharField("nombre", max_length=100, unique=True)
    tipo_vehiculo = models.CharField(
        "tipo de vehículo",
        max_length=10,
        choices=TipoVehiculo.choices,
        default=TipoVehiculo.AUTOMOVIL,
        help_text="Qué vehículos pagan este precio.",
    )
    cuota_hora = models.DecimalField(
        "cuota por hora",
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Precio de una hora completa de permanencia.",
    )
    minutos_cortesia = models.PositiveIntegerField(
        "minutos de cortesía",
        default=0,
        help_text="Tolerancia sin costo. Ej. 15 minutos para maniobras.",
    )
    fraccion_minutos = models.PositiveSmallIntegerField(
        "fracción de cobro (minutos)",
        default=1,
        help_text=(
            "Bloque mínimo facturable. 1 = cobro por minuto real "
            "(proporcionalidad estricta). Un valor mayor redondea hacia arriba."
        ),
    )
    minutos_tolerancia = models.PositiveSmallIntegerField(
        "tolerancia por hora (minutos)",
        default=0,
        help_text=(
            "Minutos de gracia sobre cada hora cumplida. Dentro de ellos se "
            "cobra el tiempo real; al rebasarlos se cobra la hora completa. "
            "Ej. 15: a la 1:10 se cobra proporcional y a la 1:16, dos horas. "
            "0 = sin salto, cobro proporcional siempre."
        ),
    )
    cobro_minimo = models.DecimalField(
        "cobro mínimo",
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    tope_diario = models.DecimalField(
        "tope diario",
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Importe máximo por día natural iniciado. Vacío = sin tope.",
    )
    activa = models.BooleanField("activa", default=True)
    vigente_desde = models.DateTimeField("vigente desde", default=timezone.now)
    creada_en = models.DateTimeField("creada en", auto_now_add=True)

    class Meta:
        verbose_name = "tarifa"
        verbose_name_plural = "tarifas"
        ordering = ["-vigente_desde"]
        constraints = [
            # Dos precios activos para el mismo tipo de vehículo dejarían el
            # cobro a merced del orden de una consulta. La restricción lo hace
            # imposible en la base, no solo en el código que la escribe.
            models.UniqueConstraint(
                fields=["tipo_vehiculo"],
                condition=models.Q(activa=True),
                name="uq_tarifa_activa_por_tipo",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.nombre} · {self.get_tipo_vehiculo_display()} (${self.cuota_hora}/h)"

    def a_parametros(self) -> ParametrosTarifa:
        """
        Traduce el registro al objeto de dominio.

        Esta es la única frontera entre la persistencia y el motor de cálculo:
        el motor jamás recibe una instancia de modelo.
        """
        return ParametrosTarifa(
            cuota_hora=self.cuota_hora,
            minutos_cortesia=self.minutos_cortesia,
            fraccion_minutos=self.fraccion_minutos,
            minutos_tolerancia=self.minutos_tolerancia,
            cobro_minimo=self.cobro_minimo,
            tope_diario=self.tope_diario,
        )


class Cajon(models.Model):
    """Espacio físico de estacionamiento."""

    codigo = models.CharField(
        "código", max_length=20, unique=True, help_text="Ej. A-01, B-14."
    )
    zona = models.CharField("zona", max_length=50, blank=True)
    tipo = models.CharField(
        "tipo", max_length=12, choices=TipoCajon.choices, default=TipoCajon.AUTOMOVIL
    )
    activo = models.BooleanField(
        "activo",
        default=True,
        help_text="Desactive el cajón si está fuera de servicio (obra, reservado).",
    )

    class Meta:
        verbose_name = "cajón"
        verbose_name_plural = "cajones"
        ordering = ["codigo"]
        indexes = [
            # La consulta de asignación filtra por tipo y disponibilidad.
            models.Index(fields=["tipo", "activo"], name="idx_cajon_tipo_activo"),
        ]

    def __str__(self) -> str:
        return f"{self.codigo} [{self.get_tipo_display()}]"

    def save(self, *args, **kwargs):
        # Normalización en mayúsculas: el código es un identificador operativo
        # y debe ser insensible a cómo lo capture el operador.
        self.codigo = self.codigo.strip().upper()
        super().save(*args, **kwargs)


class Folio(models.Model):
    """
    Boleto de estacionamiento: un ciclo completo de entrada, cobro y salida.

    Es el registro contable de la operación. Una vez cerrado, no debe
    modificarse: cualquier corrección se documenta con una cancelación y un
    nuevo folio.
    """

    uuid = models.UUIDField(
        "folio", default=uuid.uuid4, editable=False, unique=True, db_index=True
    )
    placa = models.CharField("placa", max_length=15, db_index=True)
    # Opcional a propósito: un estacionamiento que solo controla tiempo y caja
    # no necesita inventariar cajones. Si se define inventario, la asignación
    # se vuelve obligatoria y el control de capacidad entra en vigor; si no
    # hay inventario, el folio se emite sin cajón y la operación no se detiene.
    cajon = models.ForeignKey(
        Cajon,
        on_delete=models.PROTECT,
        related_name="folios",
        verbose_name="cajón",
        null=True,
        blank=True,
    )
    # Estancia cubierta por pensión. La decide la placa contra la base al
    # registrar la entrada —nunca el operador— y puede asignarse después si
    # el cliente renueva estando dentro.
    pension = models.ForeignKey(
        "Pension",
        on_delete=models.PROTECT,
        related_name="folios",
        verbose_name="pensión",
        null=True,
        blank=True,
    )
    turno = models.ForeignKey(
        "Turno",
        on_delete=models.PROTECT,
        related_name="folios",
        verbose_name="turno de cobro",
        null=True,
        blank=True,
        help_text="Turno en que se cobró el folio. Base del corte de caja.",
    )
    tarifa = models.ForeignKey(
        Tarifa, on_delete=models.PROTECT, related_name="folios", verbose_name="tarifa"
    )
    estado = models.CharField(
        "estado", max_length=10, choices=EstadoFolio.choices, default=EstadoFolio.ABIERTO
    )

    entrada_en = models.DateTimeField("entrada", default=timezone.now)
    salida_en = models.DateTimeField("salida", null=True, blank=True)
    minutos = models.PositiveIntegerField("minutos de permanencia", null=True, blank=True)

    importe = models.DecimalField(
        "importe cobrado", max_digits=10, decimal_places=2, null=True, blank=True
    )
    pago_recibido = models.DecimalField(
        "pago recibido", max_digits=10, decimal_places=2, null=True, blank=True
    )
    cambio = models.DecimalField(
        "cambio entregado", max_digits=10, decimal_places=2, null=True, blank=True
    )

    # --- Copia de la tarifa en el momento del cobro (auditabilidad) ---------
    # Redundante por diseño: garantiza que el importe sea reproducible aunque
    # el cuadro tarifario cambie después del cierre.
    tarifa_cuota_hora = models.DecimalField(
        "cuota/hora aplicada", max_digits=10, decimal_places=2, null=True, blank=True
    )
    tarifa_minutos_cortesia = models.PositiveIntegerField(
        "cortesía aplicada (min)", null=True, blank=True
    )
    tarifa_fraccion_minutos = models.PositiveSmallIntegerField(
        "fracción aplicada (min)", null=True, blank=True
    )
    tarifa_minutos_tolerancia = models.PositiveSmallIntegerField(
        "tolerancia aplicada (min)", null=True, blank=True
    )
    tarifa_cobro_minimo = models.DecimalField(
        "cobro mínimo aplicado", max_digits=10, decimal_places=2, null=True, blank=True
    )
    tarifa_tope_diario = models.DecimalField(
        "tope diario aplicado", max_digits=10, decimal_places=2, null=True, blank=True
    )
    desglose = models.JSONField(
        "desglose del cálculo",
        null=True,
        blank=True,
        help_text="Detalle emitido por el motor de tarifas. Base del comprobante.",
    )

    # --- Trazabilidad -------------------------------------------------------
    operador_entrada = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="folios_entrada",
        verbose_name="operador de entrada",
    )
    operador_salida = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="folios_salida",
        verbose_name="operador de salida",
    )
    observaciones = models.TextField("observaciones", blank=True)
    creado_en = models.DateTimeField("creado en", auto_now_add=True)
    actualizado_en = models.DateTimeField("actualizado en", auto_now=True)

    class Meta:
        verbose_name = "folio"
        verbose_name_plural = "folios"
        ordering = ["-entrada_en"]
        constraints = [
            # Doble ocupación imposible a nivel de base de datos.
            models.UniqueConstraint(
                fields=["cajon"],
                condition=models.Q(estado=EstadoFolio.ABIERTO),
                name="uq_cajon_un_folio_abierto",
            ),
            # Una placa no puede tener dos folios abiertos simultáneamente.
            models.UniqueConstraint(
                fields=["placa"],
                condition=models.Q(estado=EstadoFolio.ABIERTO),
                name="uq_placa_un_folio_abierto",
            ),
            # Un folio cerrado debe tener siempre salida e importe.
            models.CheckConstraint(
                condition=models.Q(estado=EstadoFolio.ABIERTO)
                | models.Q(estado=EstadoFolio.CANCELADO)
                | models.Q(salida_en__isnull=False, importe__isnull=False),
                name="ck_folio_cerrado_completo",
            ),
        ]
        indexes = [
            models.Index(fields=["estado", "entrada_en"], name="idx_folio_estado_fecha"),
        ]

    def __str__(self) -> str:
        return f"Folio {self.uuid} · {self.placa}"

    def save(self, *args, **kwargs):
        # La placa se almacena normalizada en mayúsculas y sin espacios. Esto
        # habilita búsquedas insensibles a mayúsculas sin penalizar índices y
        # evita duplicados del tipo "abc123" / "ABC 123".
        self.placa = self.placa.strip().upper().replace(" ", "")
        super().save(*args, **kwargs)


class MotivoAjuste(models.TextChoices):
    """
    Por qué se corrige un corte ya firmado.

    La lista es cerrada a propósito. Un campo de texto libre produce bitácoras
    en las que cada ajuste se explica con otras palabras y no hay forma de
    contar cuántas veces pasó lo mismo —que es justo lo que delata un problema
    recurrente—. La justificación escrita sigue siendo obligatoria y va además
    del motivo, no en su lugar.
    """

    RECUENTO = "RECUENTO", "Error de conteo: se recontó el efectivo"
    LOCALIZADO = "LOCALIZADO", "Efectivo localizado después del cierre"
    NO_REGISTRADO = "NO_REGISTRADO", "Cobro no registrado en el sistema"
    CAPTURA = "CAPTURA", "Error al teclear el efectivo declarado"
    RETIRO = "RETIRO", "Retiro de efectivo no descontado"
    OTRO = "OTRO", "Otro (se detalla en la justificación)"
    # No es un motivo que se elija: lo pone el sistema en la corrección del
    # cambio de apertura, que es otro asiento y otra pantalla. Va en la misma
    # lista para que la bitácora de un turno se lea en una sola columna.
    FONDO = "FONDO", "Cambio de apertura mal declarado"

    @classmethod
    def de_efectivo(cls) -> list[tuple[str, str]]:
        """Los motivos que explican una corrección de lo contado."""
        return [(valor, rotulo) for valor, rotulo in cls.choices if valor != cls.FONDO]


class AjusteCorte(models.Model):
    """
    Asiento de corrección sobre un corte ya cerrado.

    Responde a una necesidad real de operación: un turno se cerró declarando
    $140 menos de los que había en caja, y el sistema no ofrecía forma de
    corregirlo. Las dos salidas que quedaban eran malas. Dejar el faltante
    falso envenena el histórico —si la diferencia de un corte puede ser un
    error de dedo, deja de significar nada y el control de caja entero se
    vuelve decorativo—. Editar la base a mano corrige la cifra y borra al
    responsable.

    **El corte original no se reescribe.** `Turno` conserva intactos el
    efectivo que el operador declaró y la diferencia que resultó. Este
    registro guarda aparte la cifra corregida, quién la autorizó, cuándo y
    por qué. El comprobante muestra las dos, y es esa coexistencia la que
    hace al ajuste un acto auditable en lugar de un borrado: un faltante que
    puede desaparecer sin rastro no disuade a nadie de provocarlo.

    Varios ajustes sobre un mismo turno son válidos y se acumulan. Cada uno
    registra de qué cifra partió, de modo que la cadena completa se reconstruye
    sin ambigüedad aunque alguien corrija dos veces.
    """

    turno = models.ForeignKey(
        Turno,
        on_delete=models.PROTECT,
        related_name="ajustes",
        verbose_name="turno corregido",
    )

    # --- Cifras del asiento -------------------------------------------------
    efectivo_esperado = models.DecimalField(
        "efectivo esperado",
        max_digits=12,
        decimal_places=2,
        help_text=(
            "Copia de lo que el sistema esperaba. Redundante a propósito: el "
            "asiento debe explicar su propio monto sin depender del turno."
        ),
    )
    efectivo_anterior = models.DecimalField(
        "efectivo declarado antes del ajuste", max_digits=12, decimal_places=2
    )
    efectivo_nuevo = models.DecimalField(
        "efectivo real", max_digits=12, decimal_places=2
    )
    monto = models.DecimalField(
        "monto del ajuste",
        max_digits=12,
        decimal_places=2,
        help_text="Positivo = apareció efectivo; negativo = había menos.",
    )
    diferencia_anterior = models.DecimalField(
        "diferencia antes del ajuste", max_digits=12, decimal_places=2
    )
    diferencia_nueva = models.DecimalField(
        "diferencia después del ajuste", max_digits=12, decimal_places=2
    )

    # --- Corrección del cambio de apertura ----------------------------------
    #
    # Vacíos en un ajuste de lo contado. Cuando llevan valor, el asiento
    # corrige el cambio con que se abrió: `efectivo_esperado` guarda entonces
    # el esperado ya corregido, lo contado no se mueve (`monto` vale cero) y
    # el esperado anterior se deduce de estas dos cifras.
    fondo_anterior = models.DecimalField(
        "cambio de apertura antes de la corrección",
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
    )
    fondo_nuevo = models.DecimalField(
        "cambio de apertura real", max_digits=12, decimal_places=2, null=True, blank=True
    )

    # --- Responsabilidad ----------------------------------------------------
    motivo = models.CharField(
        "motivo", max_length=20, choices=MotivoAjuste.choices
    )
    justificacion = models.TextField(
        "justificación",
        help_text=(
            "Qué pasó, con detalle suficiente para que se entienda meses "
            "después sin preguntar a nadie."
        ),
    )
    autorizo = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="ajustes_autorizados",
        verbose_name="autorizó",
        help_text="Perfil administrativo que respondió por la corrección.",
    )
    creado_en = models.DateTimeField("registrado en", default=timezone.now)

    class Meta:
        verbose_name = "ajuste de corte"
        verbose_name_plural = "ajustes de corte"
        ordering = ["-creado_en"]
        constraints = [
            # Un ajuste de cero no corrige nada y solo ensucia la bitácora.
            # Se impide en la base y no solo en el servicio: la restricción
            # sobrevive a cualquier vía de entrada futura. Un asiento mueve
            # algo si cambia lo contado o si cambia el cambio de apertura.
            models.CheckConstraint(
                condition=~models.Q(monto=Decimal("0.00"))
                | (
                    models.Q(fondo_anterior__isnull=False, fondo_nuevo__isnull=False)
                    & ~models.Q(fondo_anterior=models.F("fondo_nuevo"))
                ),
                name="ck_ajuste_mueve_algo",
            ),
            # Un ajuste sin justificación escrita es indistinguible de un
            # faltante encubierto.
            models.CheckConstraint(
                condition=~models.Q(justificacion=""),
                name="ck_ajuste_justificado",
            ),
        ]
        indexes = [
            models.Index(fields=["turno", "creado_en"], name="idx_ajuste_turno_fecha"),
        ]

    def __str__(self) -> str:
        if self.corrige_fondo:
            return (
                f"Corrección del cambio de apertura de {self.monto_fondo:+.2f} "
                f"al turno {self.turno_id}"
            )
        return f"Ajuste de {self.monto:+.2f} al turno {self.turno_id}"

    @property
    def corrige_fondo(self) -> bool:
        """Si el asiento corrige el cambio de apertura y no lo contado."""
        return self.fondo_nuevo is not None

    @property
    def monto_fondo(self) -> Decimal | None:
        """Lo que la corrección movió en el cambio de apertura."""
        if self.fondo_nuevo is None or self.fondo_anterior is None:
            return None
        return self.fondo_nuevo - self.fondo_anterior

    @property
    def monto_mostrado(self) -> Decimal:
        """
        La cifra que el asiento movió, sea lo contado o el cambio.

        La bitácora tiene una sola columna de importe; sin esto, una
        corrección del cambio aparecería en ella como un ajuste de $0.00.
        """
        return self.monto_fondo if self.corrige_fondo else self.monto


# --- Pensión diaria ----------------------------------------------------------
#
# Mismo criterio que el resto de los registros con efecto económico: nada se
# edita ni se borra. El precio se cambia creando un plan nuevo; una pensión se
# da de baja con motivo; un pago se cancela con motivo y solo mientras su turno
# siga abierto. Las reglas de cálculo viven en `domain/pensiones.py` y los
# casos de uso en `services_pensiones.py`.


class PlanPension(models.Model):
    """
    Precio de la pensión diaria.

    Un solo plan activo para cualquier tipo de vehículo: es lo que decidió el
    dueño. Se conserva el histórico completo, igual que con las tarifas, para
    poder responder qué precio estaba exhibido en una fecha. Cada pago copia
    además el precio que se cobró.
    """

    nombre = models.CharField("nombre", max_length=100)
    precio_diario = models.DecimalField(
        "precio por día",
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
        help_text="Lo que cuesta un día (24 horas) de pensión.",
    )
    activo = models.BooleanField("activo", default=True)
    vigente_desde = models.DateTimeField("vigente desde", default=timezone.now)
    creado_en = models.DateTimeField("creado en", auto_now_add=True)

    class Meta:
        verbose_name = "plan de pensión"
        verbose_name_plural = "planes de pensión"
        ordering = ["-vigente_desde"]
        constraints = [
            # Dos precios activos dejarían el cobro a merced del orden de una
            # consulta.
            models.UniqueConstraint(
                fields=["activo"],
                condition=models.Q(activo=True),
                name="uq_plan_pension_un_activo",
            ),
            models.CheckConstraint(
                condition=models.Q(precio_diario__gt=Decimal("0.00")),
                name="ck_plan_pension_precio_positivo",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.nombre} (${self.precio_diario}/día)"


class EstadoPension(models.TextChoices):
    ACTIVA = "ACTIVA", "Activa"
    BAJA = "BAJA", "Dada de baja"


class Pension(models.Model):
    """
    El contrato de pensión de un vehículo.

    `vigente_hasta` es redundante respecto a los pagos, a propósito y por el
    mismo motivo que la fotografía del corte: cada entrada de vehículo
    pregunta si la placa está cubierta, y esa pregunta no debe recorrer
    pagos. Solo lo escribe `services_pensiones`.

    Nombre y teléfono son datos personales: no viajan al boleto público, no se
    escriben en la bitácora y solo los ve personal con sesión.
    """

    placa = models.CharField("placa", max_length=15, db_index=True)
    tipo_vehiculo = models.CharField(
        "tipo de vehículo",
        max_length=10,
        choices=TipoVehiculo.choices,
        default=TipoVehiculo.AUTOMOVIL,
        help_text="Decide el tipo de cajón y la tarifa del excedente.",
    )
    nombre_cliente = models.CharField("nombre del cliente", max_length=120)
    telefono = models.CharField("teléfono", max_length=20, blank=True)
    descripcion_vehiculo = models.CharField(
        "vehículo", max_length=80, blank=True, help_text="Marca, modelo y color."
    )
    estado = models.CharField(
        "estado", max_length=10, choices=EstadoPension.choices, default=EstadoPension.ACTIVA
    )
    vigente_hasta = models.DateTimeField(
        "vigente hasta",
        null=True,
        blank=True,
        help_text="Fin del último periodo pagado. Vacío si nunca se cobró.",
    )
    notas = models.TextField("notas", blank=True)

    alta_en = models.DateTimeField("alta", default=timezone.now)
    alta_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="pensiones_dadas_de_alta",
        verbose_name="dio de alta",
    )
    baja_en = models.DateTimeField("baja", null=True, blank=True)
    baja_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="pensiones_dadas_de_baja",
        verbose_name="dio de baja",
    )
    motivo_baja = models.TextField("motivo de la baja", blank=True)

    class Meta:
        verbose_name = "pensión"
        verbose_name_plural = "pensiones"
        ordering = ["placa"]
        constraints = [
            models.UniqueConstraint(
                fields=["placa"],
                condition=models.Q(estado=EstadoPension.ACTIVA),
                name="uq_pension_activa_por_placa",
            ),
            # Una baja sin fecha o sin motivo es indistinguible de un borrado.
            models.CheckConstraint(
                condition=models.Q(estado=EstadoPension.ACTIVA)
                | (models.Q(baja_en__isnull=False) & ~models.Q(motivo_baja="")),
                name="ck_pension_baja_documentada",
            ),
        ]
        indexes = [
            models.Index(fields=["estado", "vigente_hasta"], name="idx_pension_estado_vig"),
        ]

    def __str__(self) -> str:
        return f"Pensión {self.placa}"

    def save(self, *args, **kwargs):
        # Misma normalización que el folio: es la llave con que se cruzan.
        self.placa = self.placa.strip().upper().replace(" ", "")
        self.telefono = "".join(c for c in self.telefono if c.isdigit())
        super().save(*args, **kwargs)


class EstadoPagoPension(models.TextChoices):
    VIGENTE = "VIGENTE", "Vigente"
    CANCELADO = "CANCELADO", "Cancelado"


class PagoPension(models.Model):
    """
    El asiento de dinero de una pensión.

    Siempre pertenece a un turno: el efectivo de la pensión entra al corte
    igual que el de los boletos. Copia el precio del plan para que el recibo
    se explique solo aunque el precio cambie después.
    """

    uuid = models.UUIDField("recibo", default=uuid.uuid4, editable=False, unique=True)
    pension = models.ForeignKey(
        Pension, on_delete=models.PROTECT, related_name="pagos", verbose_name="pensión"
    )
    periodo_desde = models.DateTimeField("cubre desde")
    periodo_hasta = models.DateTimeField("cubre hasta")
    dias = models.PositiveSmallIntegerField("días pagados")
    monto = models.DecimalField("monto", max_digits=10, decimal_places=2)
    pago_recibido = models.DecimalField(
        "pago recibido", max_digits=10, decimal_places=2, null=True, blank=True
    )
    cambio = models.DecimalField(
        "cambio entregado", max_digits=10, decimal_places=2, null=True, blank=True
    )

    # --- Copia del plan en el momento del pago ------------------------------
    plan = models.ForeignKey(
        PlanPension, on_delete=models.PROTECT, related_name="pagos", verbose_name="plan"
    )
    plan_nombre = models.CharField("plan aplicado", max_length=100)
    plan_precio_diario = models.DecimalField(
        "precio diario aplicado", max_digits=10, decimal_places=2
    )

    turno = models.ForeignKey(
        Turno, on_delete=models.PROTECT, related_name="cobros_pension", verbose_name="turno"
    )
    operador = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="pagos_pension",
        verbose_name="cobró",
    )
    estado = models.CharField(
        "estado",
        max_length=10,
        choices=EstadoPagoPension.choices,
        default=EstadoPagoPension.VIGENTE,
    )
    cancelado_en = models.DateTimeField("cancelado en", null=True, blank=True)
    cancelado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="pagos_pension_cancelados",
        verbose_name="canceló",
    )
    motivo_cancelacion = models.TextField("motivo de la cancelación", blank=True)
    creado_en = models.DateTimeField("cobrado en", default=timezone.now)

    class Meta:
        verbose_name = "pago de pensión"
        verbose_name_plural = "pagos de pensión"
        ordering = ["-creado_en"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(periodo_hasta__gt=models.F("periodo_desde")),
                name="ck_pago_pension_periodo",
            ),
            models.CheckConstraint(
                condition=models.Q(monto__gt=Decimal("0.00")),
                name="ck_pago_pension_monto_positivo",
            ),
            models.CheckConstraint(
                condition=models.Q(estado=EstadoPagoPension.VIGENTE)
                | (models.Q(cancelado_en__isnull=False) & ~models.Q(motivo_cancelacion="")),
                name="ck_pago_pension_cancelacion_documentada",
            ),
        ]
        indexes = [
            models.Index(fields=["turno", "estado"], name="idx_pago_pension_turno"),
            models.Index(fields=["pension", "periodo_hasta"], name="idx_pago_pension_periodo"),
        ]

    def __str__(self) -> str:
        return f"Pago {self.uuid} · {self.pension.placa} · ${self.monto}"


# --- Lockers -----------------------------------------------------------------
#
# Renta de casilleros por tiempo: $10 la hora, $25 todo el día. Mismo criterio
# que los boletos y las pensiones: el precio vive en la base con histórico, la
# renta copia los parámetros con que se cobró, el cobro entra al corte del
# turno y nada se borra. Las reglas de cálculo viven en `domain/lockers.py`
# —que delega en el motor de tarifas— y los casos de uso en
# `services_lockers.py`.


class TarifaLocker(models.Model):
    """
    Precio de la renta de lockers.

    Solo se capturan las dos cifras que se exhiben —por hora y todo el día—;
    la regla —hora o fracción, mínimo una hora— se deriva de ellas en el dominio
    (`domain.lockers.parametros`). Se conserva el histórico completo, igual
    que con las tarifas: un precio no se edita, se crea otro.
    """

    nombre = models.CharField("nombre", max_length=100)
    cuota_hora = models.DecimalField(
        "precio por hora",
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    tope_diario = models.DecimalField(
        "precio de todo el día",
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.01"))],
        help_text="Lo más que se cobra por cada día (24 horas) iniciado.",
    )
    activa = models.BooleanField("activa", default=True)
    vigente_desde = models.DateTimeField("vigente desde", default=timezone.now)
    creada_en = models.DateTimeField("creada en", auto_now_add=True)

    class Meta:
        verbose_name = "precio de locker"
        verbose_name_plural = "precios de locker"
        ordering = ["-vigente_desde"]
        constraints = [
            # Dos precios activos dejarían el cobro a merced del orden de una
            # consulta.
            models.UniqueConstraint(
                fields=["activa"],
                condition=models.Q(activa=True),
                name="uq_tarifa_locker_una_activa",
            ),
            models.CheckConstraint(
                condition=models.Q(cuota_hora__gt=Decimal("0.00")),
                name="ck_tarifa_locker_cuota_positiva",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.nombre} (${self.cuota_hora}/h)"

    def a_parametros(self) -> ParametrosTarifa:
        """Única frontera entre este registro y el motor de cobro."""
        from .domain.lockers import parametros

        return parametros(cuota_hora=self.cuota_hora, tope_diario=self.tope_diario)


class Locker(models.Model):
    """
    Un casillero físico, identificado por el número rotulado en su puerta.

    El inventario lo crea la migración con los 28 del mueble. `activo` permite
    sacar uno de servicio —una chapa rota, una puerta que no cierra— sin
    perder su historial.
    """

    numero = models.PositiveSmallIntegerField("número", unique=True)
    activo = models.BooleanField(
        "en servicio",
        default=True,
        help_text="Desactívelo si la puerta o la chapa no funcionan.",
    )

    class Meta:
        verbose_name = "locker"
        verbose_name_plural = "lockers"
        ordering = ["numero"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(numero__gte=1), name="ck_locker_numero_positivo"
            ),
        ]

    def __str__(self) -> str:
        return f"Locker {self.numero}"


class EstadoRenta(models.TextChoices):
    ABIERTA = "ABIERTA", "En uso"
    CERRADA = "CERRADA", "Cobrada"
    CANCELADA = "CANCELADA", "Cancelada"


class RentaLocker(models.Model):
    """
    Una ocupación de locker: desde que se entrega la llave hasta que se cobra.

    Se cobra al recoger, por el tiempo real, igual que un boleto. Apunta al
    precio vigente al rentar —es el que se le exhibió al cliente— y al cobrar
    copia sus parámetros, para que el importe se explique solo aunque el
    precio cambie después.

    Del cliente se anotan, obligatorios al rentar, el nombre de pila —para
    llamarlo— y un teléfono de 10 dígitos —para localizarlo si no regresa—.
    La regla vive en el dominio (`domain/lockers.datos_del_cliente`); en la
    base quedan en blanco por omisión solo para las rentas anteriores a ella.
    `referencia` (placa u otra seña) ya no se captura: se conserva para esas
    rentas. Ninguno de estos datos sale de la caja ni va a la bitácora.
    """

    uuid = models.UUIDField(
        "renta", default=uuid.uuid4, editable=False, unique=True, db_index=True
    )
    locker = models.ForeignKey(
        Locker, on_delete=models.PROTECT, related_name="rentas", verbose_name="locker"
    )
    tarifa = models.ForeignKey(
        TarifaLocker,
        on_delete=models.PROTECT,
        related_name="rentas",
        verbose_name="precio",
    )
    nombre = models.CharField(
        "nombre de pila",
        max_length=30,
        blank=True,
        default="",
        help_text="Solo el nombre, sin apellidos, para llamar al cliente al recoger.",
    )
    telefono = models.CharField(
        "teléfono",
        max_length=10,
        blank=True,
        default="",
        help_text="10 dígitos, para localizar al cliente si no regresa.",
    )
    referencia = models.CharField(
        "referencia del cliente",
        max_length=60,
        blank=True,
        help_text="Placa u otra seña. Ya no se captura; se conserva en rentas anteriores.",
    )
    estado = models.CharField(
        "estado", max_length=10, choices=EstadoRenta.choices, default=EstadoRenta.ABIERTA
    )

    entrada_en = models.DateTimeField("rentado en", default=timezone.now)
    salida_en = models.DateTimeField("liberado en", null=True, blank=True)
    minutos = models.PositiveIntegerField("minutos de uso", null=True, blank=True)
    importe = models.DecimalField(
        "importe cobrado", max_digits=10, decimal_places=2, null=True, blank=True
    )
    pago_recibido = models.DecimalField(
        "pago recibido", max_digits=10, decimal_places=2, null=True, blank=True
    )
    cambio = models.DecimalField(
        "cambio entregado", max_digits=10, decimal_places=2, null=True, blank=True
    )

    # --- Copia del precio en el momento del cobro (auditabilidad) ----------
    tarifa_cuota_hora = models.DecimalField(
        "precio por hora aplicado", max_digits=10, decimal_places=2, null=True, blank=True
    )
    tarifa_tope_diario = models.DecimalField(
        "precio de todo el día aplicado",
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )
    desglose = models.JSONField("desglose del cálculo", null=True, blank=True)

    turno = models.ForeignKey(
        Turno,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="rentas_locker",
        verbose_name="turno de cobro",
    )
    operador_entrada = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="rentas_locker_entregadas",
        verbose_name="rentó",
    )
    operador_salida = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="rentas_locker_cobradas",
        verbose_name="cobró",
    )
    cancelado_en = models.DateTimeField("cancelada en", null=True, blank=True)
    cancelado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="rentas_locker_canceladas",
        verbose_name="canceló",
    )
    motivo_cancelacion = models.TextField("motivo de la cancelación", blank=True)

    class Meta:
        verbose_name = "renta de locker"
        verbose_name_plural = "rentas de locker"
        ordering = ["-entrada_en"]
        constraints = [
            # Doble ocupación imposible a nivel de base de datos: si dos cajas
            # rentan el mismo locker en el mismo instante, la base rechaza la
            # segunda.
            models.UniqueConstraint(
                fields=["locker"],
                condition=models.Q(estado=EstadoRenta.ABIERTA),
                name="uq_locker_una_renta_abierta",
            ),
            # Una renta cobrada tiene siempre salida, importe y turno: un
            # cobro sin turno quedaría fuera de todo corte.
            models.CheckConstraint(
                condition=~models.Q(estado=EstadoRenta.CERRADA)
                | models.Q(
                    salida_en__isnull=False,
                    importe__isnull=False,
                    turno__isnull=False,
                ),
                name="ck_renta_locker_cobrada_completa",
            ),
            # Una cancelación sin fecha o sin motivo es indistinguible de un
            # cobro que desapareció.
            models.CheckConstraint(
                condition=~models.Q(estado=EstadoRenta.CANCELADA)
                | (models.Q(cancelado_en__isnull=False) & ~models.Q(motivo_cancelacion="")),
                name="ck_renta_locker_cancelacion_documentada",
            ),
        ]
        indexes = [
            models.Index(fields=["turno", "estado"], name="idx_renta_locker_turno"),
            models.Index(fields=["estado", "salida_en"], name="idx_renta_locker_salida"),
        ]

    def __str__(self) -> str:
        return f"Renta {self.uuid} · locker {self.locker.numero}"

    @property
    def codigo(self) -> str:
        """Código corto que se le dicta o enseña al cliente."""
        return str(self.uuid)[:8].upper()

    @property
    def telefono_legible(self) -> str:
        """El teléfono completo, como se dicta. Solo para pantallas con sesión."""
        return lockers_dominio.telefono_legible(self.telefono)

    @property
    def telefono_oculto(self) -> str:
        """Los últimos cuatro dígitos, para el comprobante que ve el cliente."""
        return lockers_dominio.telefono_oculto(self.telefono)
