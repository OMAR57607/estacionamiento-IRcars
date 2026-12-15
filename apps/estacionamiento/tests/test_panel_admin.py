"""
Pruebas del panel de administración de Django.

El panel solo se monta si se configura `IRCARS_RUTA_ADMIN`, pero cuando se
monta se salta las salvaguardas de las pantallas. El cuadro tarifario era
editable ahí: cambiar un precio en su propio registro altera lo que pagan los
vehículos que ya están dentro, sin contraseña, histórico ni bitácora. Ahora
se consulta, como los folios, las pensiones y los lockers.

Se prueba contra las clases registradas, sin montar la ruta: lo que importa
es qué permisos concede cada una, incluso a un superusuario.
"""
import pytest
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.test import RequestFactory

from apps.estacionamiento.models import (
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

pytestmark = pytest.mark.django_db

SOLO_LECTURA = [Tarifa, Folio, PlanPension, Pension, PagoPension, Locker, TarifaLocker, RentaLocker]


@pytest.fixture
def peticion():
    peticion = RequestFactory().get("/")
    peticion.user = get_user_model().objects.create_superuser(
        username="super", password="clave-de-prueba-1234"
    )
    return peticion


class TestTarifasEnSoloLectura:
    def test_ni_un_superusuario_da_de_alta_ni_borra(self, peticion):
        panel = admin.site._registry[Tarifa]

        assert panel.has_add_permission(peticion) is False
        assert panel.has_delete_permission(peticion) is False

    def test_todos_los_campos_son_de_solo_lectura(self, peticion):
        panel = admin.site._registry[Tarifa]
        campos = {campo.name for campo in Tarifa._meta.fields}

        assert set(panel.get_readonly_fields(peticion)) == campos
        # Incluidos los que deciden cuánto se cobra.
        assert {"cuota_hora", "activa", "tope_diario", "minutos_tolerancia"} <= campos

    def test_el_listado_distingue_el_tipo_de_vehiculo(self):
        panel = admin.site._registry[Tarifa]

        assert "tipo_vehiculo" in panel.list_display
        assert "tipo_vehiculo" in panel.list_filter


class TestElRestoDelPanel:
    @pytest.mark.parametrize("modelo", SOLO_LECTURA, ids=lambda m: m.__name__)
    def test_lo_que_tiene_efecto_economico_solo_se_consulta(self, peticion, modelo):
        panel = admin.site._registry[modelo]

        assert panel.has_add_permission(peticion) is False
        assert panel.has_delete_permission(peticion) is False
        assert set(panel.get_readonly_fields(peticion)) == {
            campo.name for campo in modelo._meta.fields
        }

    def test_el_inventario_de_cajones_si_se_administra(self, peticion):
        panel = admin.site._registry[Cajon]

        assert panel.has_add_permission(peticion) is True
        assert panel.get_readonly_fields(peticion) == ()
