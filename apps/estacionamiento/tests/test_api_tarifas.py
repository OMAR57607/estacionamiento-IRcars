"""
Pruebas de la API del cuadro tarifario.

Era un `ModelViewSet` completo y permitía lo que la pantalla de Precio
impide: editar el precio vigente en su propio registro —con lo que los
vehículos que ya estaban dentro pasaban a pagar otro precio, sin histórico ni
bitácora— y borrarlo. Además, dar de alta un segundo precio activo terminaba
en un error 500.

Ahora solo consulta y da de alta, y el alta pasa por el mismo caso de uso que
la pantalla.
"""
import logging
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.estacionamiento import services
from apps.estacionamiento.models import Tarifa, TipoVehiculo

pytestmark = pytest.mark.django_db

AUTO = TipoVehiculo.AUTOMOVIL
MOTO = TipoVehiculo.MOTOCICLETA
LISTA = reverse("tarifa-list")


@pytest.fixture
def vigente():
    Tarifa.objects.filter(tipo_vehiculo=AUTO).update(activa=False)
    return Tarifa.objects.create(
        nombre="General",
        cuota_hora=Decimal("30.00"),
        minutos_cortesia=15,
        vigente_desde=timezone.now() - timedelta(days=30),
    )


@pytest.fixture
def jefe():
    return get_user_model().objects.create_user(
        username="dueno", password="clave-de-prueba-1234", is_staff=True
    )


@pytest.fixture
def api(jefe):
    cliente = APIClient()
    cliente.force_authenticate(user=jefe)
    return cliente


def detalle(tarifa) -> str:
    return reverse("tarifa-detail", kwargs={"pk": tarifa.pk})


def _activa(tipo=AUTO) -> Tarifa:
    return Tarifa.objects.get(tipo_vehiculo=tipo, activa=True)


class TestUnPrecioNoSeEditaNiSeBorra:
    @pytest.mark.parametrize("metodo", ["put", "patch"])
    def test_no_se_edita(self, api, vigente, metodo):
        respuesta = getattr(api, metodo)(
            detalle(vigente), {"nombre": "General", "cuota_hora": "999.00"}, format="json"
        )

        assert respuesta.status_code == 405
        vigente.refresh_from_db()
        assert vigente.cuota_hora == Decimal("30.00")

    def test_el_vehiculo_que_ya_esta_dentro_conserva_su_precio(self, api, jefe, vigente):
        # El daño concreto que se evita: el folio abierto apunta a la tarifa
        # con que entró, y editarla cambiaba lo que iba a pagar.
        folio = services.registrar_entrada(placa="ABC123", operador=jefe)

        api.patch(detalle(vigente), {"cuota_hora": "999.00"}, format="json")
        api.post(LISTA, {"cuota_hora": "999.00"}, format="json")

        folio.refresh_from_db()
        assert folio.tarifa.cuota_hora == Decimal("30.00")

    def test_no_se_borra(self, api, vigente):
        assert api.delete(detalle(vigente)).status_code == 405
        assert Tarifa.objects.filter(pk=vigente.pk).exists()


class TestAlta:
    def test_pone_el_precio_en_vigencia_y_guarda_el_anterior(self, api, vigente):
        respuesta = api.post(
            LISTA,
            {
                "cuota_hora": "35.00",
                "minutos_cortesia": 10,
                "minutos_tolerancia": 15,
                "tope_diario": "200.00",
            },
            format="json",
        )

        assert respuesta.status_code == 201
        nueva = _activa()
        assert respuesta.json()["id"] == nueva.pk
        assert respuesta.json()["tipo_vehiculo"] == AUTO
        assert nueva.cuota_hora == Decimal("35.00")
        assert nueva.minutos_cortesia == 10
        assert nueva.minutos_tolerancia == 15
        assert nueva.tope_diario == Decimal("200.00")
        # El anterior pasa al histórico; no se pierde.
        vigente.refresh_from_db()
        assert vigente.activa is False
        assert Tarifa.objects.filter(tipo_vehiculo=AUTO, activa=True).count() == 1

    def test_un_segundo_precio_ya_no_es_un_error_500(self, api, vigente):
        # Antes: IntegrityError, porque la base admite un solo activo por tipo.
        primera = api.post(LISTA, {"cuota_hora": "35.00"}, format="json")
        segunda = api.post(LISTA, {"cuota_hora": "36.00"}, format="json")

        assert primera.status_code == segunda.status_code == 201
        assert _activa().cuota_hora == Decimal("36.00")

    def test_dos_cambios_en_el_mismo_segundo_no_chocan(self, api, vigente, monkeypatch):
        # Defecto corregido: el nombre lleva la hora al segundo y es único.
        instante = timezone.now()
        monkeypatch.setattr(services.timezone, "now", lambda: instante)

        codigos = [
            api.post(LISTA, {"cuota_hora": cuota}, format="json").status_code
            for cuota in ("35.00", "36.00", "37.00")
        ]

        assert codigos == [201, 201, 201]
        assert _activa().cuota_hora == Decimal("37.00")
        assert _activa().nombre.endswith("(3)")

    def test_el_precio_de_moto_no_toca_el_de_auto(self, api, vigente):
        respuesta = api.post(LISTA, {"tipo_vehiculo": MOTO, "cuota_hora": "12.00"}, format="json")

        assert respuesta.status_code == 201
        assert _activa(MOTO).cuota_hora == Decimal("12.00")
        assert _activa().pk == vigente.pk

    def test_no_se_puede_fijar_el_nombre_ni_dejarlo_inactivo(self, api, vigente):
        respuesta = api.post(
            LISTA, {"nombre": "Pirata", "activa": False, "cuota_hora": "35.00"}, format="json"
        )

        assert respuesta.status_code == 201
        nueva = _activa()
        assert nueva.nombre != "Pirata"
        assert nueva.activa is True

    @pytest.mark.parametrize(
        "datos",
        [
            {},
            {"cuota_hora": "-1"},
            {"cuota_hora": "abc"},
            {"cuota_hora": "30", "fraccion_minutos": 0},
            {"cuota_hora": "30", "fraccion_minutos": 61},
            {"cuota_hora": "30", "minutos_tolerancia": 60},
            {"cuota_hora": "30", "minutos_cortesia": -1},
            {"cuota_hora": "30", "cobro_minimo": "-0.01"},
            {"cuota_hora": "30", "tope_diario": "-5"},
            {"cuota_hora": "30", "tipo_vehiculo": "CAMION"},
        ],
    )
    def test_un_precio_invalido_responde_400_y_no_cambia_nada(self, api, vigente, datos):
        respuesta = api.post(LISTA, datos, format="json")

        assert respuesta.status_code == 400
        assert _activa().pk == vigente.pk

    def test_queda_en_la_bitacora_a_nombre_de_quien_lo_cambio(self, api, vigente, caplog):
        with caplog.at_level(logging.WARNING, logger="apps.estacionamiento"):
            api.post(LISTA, {"cuota_hora": "35.00"}, format="json")

        assert "Precio cambiado" in caplog.text
        assert "operador=dueno" in caplog.text


class TestConsultaYPermisos:
    def test_lista_del_mas_reciente_al_mas_viejo(self, api, vigente):
        api.post(LISTA, {"cuota_hora": "35.00"}, format="json")

        filas = api.get(LISTA).json()["results"]

        fechas = [f["vigente_desde"] for f in filas]
        assert fechas == sorted(fechas, reverse=True)
        assert filas[0]["id"] == _activa().pk

    def test_consulta_un_precio(self, api, vigente):
        respuesta = api.get(detalle(vigente))

        assert respuesta.status_code == 200
        assert respuesta.json()["cuota_hora"] == "30.00"

    def test_un_cajero_no_consulta_ni_da_de_alta(self, vigente):
        cajero = get_user_model().objects.create_user(username="cajero", password="x" * 12)
        cliente = APIClient()
        cliente.force_authenticate(user=cajero)

        assert cliente.get(LISTA).status_code == 403
        assert cliente.post(LISTA, {"cuota_hora": "1.00"}, format="json").status_code == 403
        assert _activa().pk == vigente.pk

    def test_sin_credenciales_no_se_llega(self, vigente):
        assert APIClient().get(LISTA).status_code in (401, 403)
