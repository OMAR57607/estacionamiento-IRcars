"""
Esquema de los lockers: inventario, precio con histórico, rentas y su renglón
en la fotografía del corte.

El inventario y el precio inicial se cargan en la migración siguiente.
"""

import django.core.validators
import django.db.models.deletion
import django.utils.timezone
import uuid
from decimal import Decimal
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("estacionamiento", "0011_corrige_el_cambio_de_apertura"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="turno",
            name="cobros_locker",
            field=models.PositiveIntegerField(
                blank=True, null=True, verbose_name="cobros de locker"
            ),
        ),
        migrations.AddField(
            model_name="turno",
            name="total_lockers",
            field=models.DecimalField(
                blank=True,
                decimal_places=2,
                max_digits=12,
                null=True,
                verbose_name="total de lockers cobrados",
            ),
        ),
        migrations.CreateModel(
            name="Locker",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "numero",
                    models.PositiveSmallIntegerField(
                        unique=True, verbose_name="número"
                    ),
                ),
                (
                    "activo",
                    models.BooleanField(
                        default=True,
                        help_text="Desactívelo si la puerta o la chapa no funcionan.",
                        verbose_name="en servicio",
                    ),
                ),
            ],
            options={
                "verbose_name": "locker",
                "verbose_name_plural": "lockers",
                "ordering": ["numero"],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("numero__gte", 1)),
                        name="ck_locker_numero_positivo",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="TarifaLocker",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("nombre", models.CharField(max_length=100, verbose_name="nombre")),
                (
                    "cuota_hora",
                    models.DecimalField(
                        decimal_places=2,
                        max_digits=10,
                        validators=[
                            django.core.validators.MinValueValidator(Decimal("0.01"))
                        ],
                        verbose_name="precio por hora",
                    ),
                ),
                (
                    "tope_diario",
                    models.DecimalField(
                        blank=True,
                        decimal_places=2,
                        help_text="Lo más que se cobra por cada día (24 horas) iniciado.",
                        max_digits=10,
                        null=True,
                        validators=[
                            django.core.validators.MinValueValidator(Decimal("0.01"))
                        ],
                        verbose_name="precio de todo el día",
                    ),
                ),
                ("activa", models.BooleanField(default=True, verbose_name="activa")),
                (
                    "vigente_desde",
                    models.DateTimeField(
                        default=django.utils.timezone.now, verbose_name="vigente desde"
                    ),
                ),
                (
                    "creada_en",
                    models.DateTimeField(auto_now_add=True, verbose_name="creada en"),
                ),
            ],
            options={
                "verbose_name": "precio de locker",
                "verbose_name_plural": "precios de locker",
                "ordering": ["-vigente_desde"],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("activa", True)),
                        fields=("activa",),
                        name="uq_tarifa_locker_una_activa",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("cuota_hora__gt", Decimal("0.00"))),
                        name="ck_tarifa_locker_cuota_positiva",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="RentaLocker",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "uuid",
                    models.UUIDField(
                        db_index=True,
                        default=uuid.uuid4,
                        editable=False,
                        unique=True,
                        verbose_name="renta",
                    ),
                ),
                (
                    "referencia",
                    models.CharField(
                        blank=True,
                        help_text="Nombre o placa para reconocer al cliente al recoger.",
                        max_length=60,
                        verbose_name="referencia del cliente",
                    ),
                ),
                (
                    "estado",
                    models.CharField(
                        choices=[
                            ("ABIERTA", "En uso"),
                            ("CERRADA", "Cobrada"),
                            ("CANCELADA", "Cancelada"),
                        ],
                        default="ABIERTA",
                        max_length=10,
                        verbose_name="estado",
                    ),
                ),
                (
                    "entrada_en",
                    models.DateTimeField(
                        default=django.utils.timezone.now, verbose_name="rentado en"
                    ),
                ),
                (
                    "salida_en",
                    models.DateTimeField(
                        blank=True, null=True, verbose_name="liberado en"
                    ),
                ),
                (
                    "minutos",
                    models.PositiveIntegerField(
                        blank=True, null=True, verbose_name="minutos de uso"
                    ),
                ),
                (
                    "importe",
                    models.DecimalField(
                        blank=True,
                        decimal_places=2,
                        max_digits=10,
                        null=True,
                        verbose_name="importe cobrado",
                    ),
                ),
                (
                    "pago_recibido",
                    models.DecimalField(
                        blank=True,
                        decimal_places=2,
                        max_digits=10,
                        null=True,
                        verbose_name="pago recibido",
                    ),
                ),
                (
                    "cambio",
                    models.DecimalField(
                        blank=True,
                        decimal_places=2,
                        max_digits=10,
                        null=True,
                        verbose_name="cambio entregado",
                    ),
                ),
                (
                    "tarifa_cuota_hora",
                    models.DecimalField(
                        blank=True,
                        decimal_places=2,
                        max_digits=10,
                        null=True,
                        verbose_name="precio por hora aplicado",
                    ),
                ),
                (
                    "tarifa_tope_diario",
                    models.DecimalField(
                        blank=True,
                        decimal_places=2,
                        max_digits=10,
                        null=True,
                        verbose_name="precio de todo el día aplicado",
                    ),
                ),
                (
                    "desglose",
                    models.JSONField(
                        blank=True, null=True, verbose_name="desglose del cálculo"
                    ),
                ),
                (
                    "cancelado_en",
                    models.DateTimeField(
                        blank=True, null=True, verbose_name="cancelada en"
                    ),
                ),
                (
                    "motivo_cancelacion",
                    models.TextField(
                        blank=True, verbose_name="motivo de la cancelación"
                    ),
                ),
                (
                    "cancelado_por",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="rentas_locker_canceladas",
                        to=settings.AUTH_USER_MODEL,
                        verbose_name="canceló",
                    ),
                ),
                (
                    "locker",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="rentas",
                        to="estacionamiento.locker",
                        verbose_name="locker",
                    ),
                ),
                (
                    "operador_entrada",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="rentas_locker_entregadas",
                        to=settings.AUTH_USER_MODEL,
                        verbose_name="rentó",
                    ),
                ),
                (
                    "operador_salida",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="rentas_locker_cobradas",
                        to=settings.AUTH_USER_MODEL,
                        verbose_name="cobró",
                    ),
                ),
                (
                    "turno",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="rentas_locker",
                        to="estacionamiento.turno",
                        verbose_name="turno de cobro",
                    ),
                ),
                (
                    "tarifa",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="rentas",
                        to="estacionamiento.tarifalocker",
                        verbose_name="precio",
                    ),
                ),
            ],
            options={
                "verbose_name": "renta de locker",
                "verbose_name_plural": "rentas de locker",
                "ordering": ["-entrada_en"],
                "indexes": [
                    models.Index(
                        fields=["turno", "estado"], name="idx_renta_locker_turno"
                    ),
                    models.Index(
                        fields=["estado", "salida_en"], name="idx_renta_locker_salida"
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("estado", "ABIERTA")),
                        fields=("locker",),
                        name="uq_locker_una_renta_abierta",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("estado", "CERRADA"), _negated=True),
                            models.Q(
                                ("importe__isnull", False),
                                ("salida_en__isnull", False),
                                ("turno__isnull", False),
                            ),
                            _connector="OR",
                        ),
                        name="ck_renta_locker_cobrada_completa",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("estado", "CANCELADA"), _negated=True),
                            models.Q(
                                ("cancelado_en__isnull", False),
                                models.Q(("motivo_cancelacion", ""), _negated=True),
                            ),
                            _connector="OR",
                        ),
                        name="ck_renta_locker_cancelacion_documentada",
                    ),
                ],
            },
        ),
    ]
