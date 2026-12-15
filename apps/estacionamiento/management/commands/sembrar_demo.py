"""
Comando de siembra para desarrollo y pruebas de aceptación.

Deja el sistema operable de inmediato: una tarifa vigente, un inventario de
cajones y un usuario operador. Es idempotente —puede ejecutarse varias veces
sin duplicar datos— para que pueda usarse sin temor en un entorno local.

Uso:
    python manage.py sembrar_demo
    python manage.py sembrar_demo --automoviles 40 --motocicletas 10

Solo corre con `DJANGO_DEBUG=True`. Crea un usuario con una contraseña que
está escrita en este archivo y en el README: ejecutado por error contra la
base de producción, dejaría una puerta abierta a la caja. Para usarlo a
propósito sin modo de depuración existe `--permitir-sin-debug`.
"""
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.estacionamiento.models import Cajon, PlanPension, Tarifa, TipoCajon, TipoVehiculo


class Command(BaseCommand):
    help = "Siembra una tarifa vigente, cajones y un usuario operador de prueba."

    def add_arguments(self, parser):
        parser.add_argument("--automoviles", type=int, default=20)
        parser.add_argument("--motocicletas", type=int, default=5)
        parser.add_argument("--accesibles", type=int, default=2)
        parser.add_argument("--cuota-hora", type=Decimal, default=Decimal("30.00"))
        parser.add_argument("--cortesia", type=int, default=15)
        parser.add_argument("--tope-diario", type=Decimal, default=Decimal("250.00"))
        parser.add_argument(
            "--permitir-sin-debug",
            action="store_true",
            help="Siembra aunque DJANGO_DEBUG esté apagado. Nunca en producción.",
        )

    @transaction.atomic
    def handle(self, *args, **opciones):
        if not settings.DEBUG and not opciones["permitir_sin_debug"]:
            raise CommandError(
                "sembrar_demo crea un usuario con contraseña conocida y solo "
                "corre con DJANGO_DEBUG=True. Si de verdad lo quiere aquí, "
                "use --permitir-sin-debug."
            )

        # --- Tarifa ---------------------------------------------------------
        # Si ya hay un precio de automóvil en uso —lo fijó la dueña, o una
        # siembra anterior—, se respeta. Antes se creaba «General» de todos
        # modos y la base, que admite un solo precio activo por tipo, abortaba
        # la siembra con un IntegrityError.
        tarifa = Tarifa.objects.filter(
            activa=True, tipo_vehiculo=TipoVehiculo.AUTOMOVIL
        ).first()
        creada = False
        if tarifa is None:
            tarifa, creada = self._tarifa_general(opciones)
        self.stdout.write(
            self.style.SUCCESS(f"Tarifa {'creada' if creada else 'existente'}: {tarifa}")
        )

        # --- Pensión diaria -------------------------------------------------
        # El precio lo siembra la migración 0009. Aquí solo se repone si alguien
        # lo desactivó en una base de pruebas, para que la demostración de
        # pensiones no falle al primer cobro.
        plan_pension = PlanPension.objects.filter(activo=True).first()
        if plan_pension is None:
            plan_pension = PlanPension.objects.create(
                nombre="Pensión diaria", precio_diario=Decimal("180.00"), activo=True
            )
        self.stdout.write(self.style.SUCCESS(f"Pensión: {plan_pension}"))

        # --- Inventario de cajones -----------------------------------------
        plan = [
            ("A", TipoCajon.AUTOMOVIL, opciones["automoviles"]),
            ("M", TipoCajon.MOTOCICLETA, opciones["motocicletas"]),
            ("D", TipoCajon.ACCESIBLE, opciones["accesibles"]),
        ]
        for prefijo, tipo, cantidad in plan:
            nuevos = 0
            for n in range(1, cantidad + 1):
                _, creado = Cajon.objects.get_or_create(
                    codigo=f"{prefijo}-{n:02d}",
                    defaults={"tipo": tipo, "zona": "Planta baja"},
                )
                nuevos += int(creado)
            self.stdout.write(f"  {tipo}: {cantidad} cajones ({nuevos} nuevos)")

        # --- Usuario operador ----------------------------------------------
        # Credencial de desarrollo únicamente. En el equipo instalado en sitio
        # cada operador debe tener su propio usuario con contraseña propia:
        # la trazabilidad del cobro depende de ello.
        Usuario = get_user_model()
        operador, creado = Usuario.objects.get_or_create(
            username="operador",
            defaults={"is_staff": False, "is_superuser": False},
        )
        if creado:
            operador.set_password("operador-demo-1234")
            operador.save()
            self.stdout.write(
                self.style.WARNING(
                    "Usuario 'operador' creado con contraseña 'operador-demo-1234'. "
                    "Cámbiela antes de usar el sistema en operación real."
                )
            )
        else:
            self.stdout.write("Usuario 'operador' ya existía.")

        self.stdout.write(self.style.SUCCESS("Siembra completada."))

    @staticmethod
    def _tarifa_general(opciones) -> tuple[Tarifa, bool]:
        """
        El precio de demostración, si no hay ninguno de automóvil en uso.

        La vigencia se fija un día atrás para que ampare cualquier folio que se
        registre de inmediato en las pruebas. Si «General» quedó desactivada
        por un cambio de precio posterior, se vuelve a poner en uso: sin precio
        activo la demostración no puede registrar ni una entrada.
        """
        tarifa, creada = Tarifa.objects.get_or_create(
            nombre="General",
            defaults={
                "tipo_vehiculo": TipoVehiculo.AUTOMOVIL,
                "cuota_hora": opciones["cuota_hora"],
                "minutos_cortesia": opciones["cortesia"],
                "fraccion_minutos": 1,  # cobro proporcional por minuto real
                "cobro_minimo": Decimal("0.00"),
                "tope_diario": opciones["tope_diario"],
                "activa": True,
                "vigente_desde": timezone.now() - timezone.timedelta(days=1),
            },
        )
        if not tarifa.activa:
            tarifa.activa = True
            tarifa.save(update_fields=["activa"])
        return tarifa, creada
