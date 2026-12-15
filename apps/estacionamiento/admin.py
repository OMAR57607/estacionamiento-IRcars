"""
Panel de administración.

Se usa para el inventario de cajones. Los folios y el cuadro tarifario se
exponen en **modo solo lectura**: editar un folio destruiría la trazabilidad
contable, y editar un precio en su propio registro cambiaría lo que pagan los
vehículos que ya están dentro. Las correcciones se hacen por el endpoint de
cancelación, y el precio se cambia en la pantalla de Precio, que pide la
contraseña, crea un precio nuevo y deja constancia en la bitácora.
"""
from django.contrib import admin

from .models import (
    Cajon,
    Folio,
    Locker,
    PagoPension,
    Pension,
    PlanPension,
    RentaLocker,
    Tarifa,
    TarifaLocker,
)


@admin.register(Cajon)
class CajonAdmin(admin.ModelAdmin):
    list_display = ("codigo", "zona", "tipo", "activo")
    list_filter = ("tipo", "activo", "zona")
    search_fields = ("codigo", "zona")


@admin.register(Folio)
class FolioAdmin(admin.ModelAdmin):
    list_display = (
        "uuid",
        "placa",
        "cajon",
        "estado",
        "entrada_en",
        "salida_en",
        "minutos",
        "importe",
    )
    list_filter = ("estado", "cajon__tipo")
    search_fields = ("placa", "uuid")
    date_hierarchy = "entrada_en"
    # Solo lectura íntegra: ni siquiera el administrador edita un folio.
    readonly_fields = [campo.name for campo in Folio._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class _SoloLectura(admin.ModelAdmin):
    """
    Pensiones, pagos y planes, en solo lectura.

    Se operan desde la caja, donde cada cambio pasa por su caso de uso: alta,
    cobro con turno, baja con motivo, precio con contraseña. Editarlos aquí
    saltaría esos controles y dejaría `vigente_hasta` desalineado de los pagos.
    """

    def get_readonly_fields(self, request, obj=None):
        return [campo.name for campo in self.model._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Tarifa)
class TarifaAdmin(_SoloLectura):
    list_display = (
        "nombre",
        "tipo_vehiculo",
        "cuota_hora",
        "fraccion_minutos",
        "minutos_cortesia",
        "minutos_tolerancia",
        "cobro_minimo",
        "tope_diario",
        "activa",
        "vigente_desde",
    )
    list_filter = ("activa", "tipo_vehiculo")
    search_fields = ("nombre",)


@admin.register(PlanPension)
class PlanPensionAdmin(_SoloLectura):
    list_display = ("nombre", "precio_diario", "activo", "vigente_desde")


@admin.register(Pension)
class PensionAdmin(_SoloLectura):
    list_display = ("placa", "tipo_vehiculo", "estado", "vigente_hasta", "alta_en")
    list_filter = ("estado", "tipo_vehiculo")
    search_fields = ("placa",)


@admin.register(PagoPension)
class PagoPensionAdmin(_SoloLectura):
    list_display = ("uuid", "pension", "dias", "monto", "estado", "turno", "creado_en")
    list_filter = ("estado",)
    search_fields = ("pension__placa", "uuid")


# Lockers: también se operan desde la caja —renta, cobro con turno, cancelación
# con contraseña, precio con histórico—, así que aquí solo se consultan.


@admin.register(Locker)
class LockerAdmin(_SoloLectura):
    list_display = ("numero", "activo")
    list_filter = ("activo",)


@admin.register(TarifaLocker)
class TarifaLockerAdmin(_SoloLectura):
    list_display = ("nombre", "cuota_hora", "tope_diario", "activa", "vigente_desde")


@admin.register(RentaLocker)
class RentaLockerAdmin(_SoloLectura):
    list_display = ("uuid", "locker", "estado", "entrada_en", "salida_en", "importe", "turno")
    list_filter = ("estado",)
    search_fields = ("uuid", "nombre", "telefono", "referencia")
