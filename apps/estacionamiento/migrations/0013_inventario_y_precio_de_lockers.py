"""
Alta de los 28 lockers de la caseta y de su precio: $10 la hora, $25 todo el
día, a petición del dueño.

Se crean aquí y no a mano por la misma razón que el precio de motocicleta: el
despliegue que introduce los lockers debe dejarlos operables. Sin inventario
la pantalla estaría vacía y sin precio la primera renta se detendría con un
error de configuración delante del cliente.

La numeración es la rotulada en las puertas: siete columnas de cuatro, por
renglones —1 a 7 arriba, 8 a 14 debajo—. Las cifras se copian aquí en lugar
de importarse del dominio porque una migración es una fotografía: si mañana
cambia la constante, esta migración debe seguir haciendo lo que hizo.
"""
from decimal import Decimal

from django.db import migrations
from django.utils import timezone

TOTAL_LOCKERS = 28
CUOTA_HORA = Decimal("10.00")
TOPE_DIARIO = Decimal("25.00")


def crear_lockers_y_precio(apps, schema_editor):
    Locker = apps.get_model("estacionamiento", "Locker")
    TarifaLocker = apps.get_model("estacionamiento", "TarifaLocker")

    # Idempotente: un número que ya existe no se toca, para no reactivar en
    # silencio un locker que alguien sacó de servicio.
    existentes = set(Locker.objects.values_list("numero", flat=True))
    Locker.objects.bulk_create(
        [
            Locker(numero=numero, activo=True)
            for numero in range(1, TOTAL_LOCKERS + 1)
            if numero not in existentes
        ]
    )

    # Un precio es dinero: nunca se pisa en silencio el que alguien capturó.
    if TarifaLocker.objects.exists():
        return
    ahora = timezone.now()
    TarifaLocker.objects.create(
        nombre=f"Locker {ahora:%Y-%m-%d %H:%M:%S}",
        cuota_hora=CUOTA_HORA,
        tope_diario=TOPE_DIARIO,
        activa=True,
        vigente_desde=ahora,
    )


def retirar_precio(apps, schema_editor):
    """
    Revertir desactiva el precio y deja el inventario.

    Un `delete` fallaría contra las rentas que los referencian —las claves
    foráneas son `PROTECT`— y debe fallar: una renta sin su locker ni su
    precio no puede explicar su propio importe.
    """
    TarifaLocker = apps.get_model("estacionamiento", "TarifaLocker")
    TarifaLocker.objects.update(activa=False)


class Migration(migrations.Migration):
    dependencies = [
        ("estacionamiento", "0012_lockers"),
    ]

    operations = [
        migrations.RunPython(crear_lockers_y_precio, retirar_precio),
    ]
