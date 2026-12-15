"""
Ramas del boleto público que no tenían prueba.

El boleto es la única página que se abre sin credenciales, desde el teléfono
del cliente. Lo que se verifica aquí son los casos raros que no deben
terminar en un error 500 en su pantalla: un reloj desincronizado entre la
caja y el servidor, una estancia de pensión y una carrera en el contador del
límite de consultas.
"""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from apps.boletos import limites
from apps.estacionamiento import services, services_caja, services_pensiones
from apps.estacionamiento.models import Folio

pytestmark = pytest.mark.django_db


def ruta_de(uuid_folio) -> str:
    return reverse("boletos:publico", kwargs={"uuid_folio": uuid_folio})


def _adelantar_entrada(folio, minutos=10):
    """Una entrada «en el futuro»: el reloj de la caja va adelantado."""
    Folio.objects.filter(pk=folio.pk).update(
        entrada_en=timezone.now() + timedelta(minutes=minutos)
    )


class TestRelojDesincronizado:
    def test_el_boleto_se_muestra_sin_importe_y_lo_registra(
        self, client, folio_abierto, servicio_configurado, caplog
    ):
        _adelantar_entrada(folio_abierto)

        respuesta = client.get(ruta_de(folio_abierto.uuid), secure=True)

        assert respuesta.status_code == 200
        assert respuesta.context["importe"] is None
        assert respuesta.context["minutos"] is None
        assert "No se pudo estimar el importe del boleto" in caplog.text


class TestBoletoDePension:
    @pytest.fixture
    def folio_de_pension(self, tarifa, cajones, operador):
        # La entrada solo se liga a la pensión mientras está pagada.
        services_caja.abrir_turno(operador=operador, fondo_inicial=Decimal("100"))
        pension = services_pensiones.registrar_pension(
            placa="PEN123",
            tipo_vehiculo="AUTO",
            nombre_cliente="Cliente",
            operador=operador,
        )
        services_pensiones.cobrar_pension(
            pension_id=pension.pk, dias=2, pago_recibido=None, operador=operador
        )
        folio = services.registrar_entrada(placa="PEN123", operador=operador)
        assert folio.pension_id is not None
        Folio.objects.filter(pk=folio.pk).update(
            entrada_en=timezone.now() - timedelta(hours=2)
        )
        return folio

    def test_no_muestra_importe_por_hora(self, client, folio_de_pension, servicio_configurado):
        respuesta = client.get(ruta_de(folio_de_pension.uuid), secure=True)

        assert respuesta.status_code == 200
        assert respuesta.context["importe"] is None
        assert respuesta.context["minutos"] == 120

    def test_con_el_reloj_desincronizado_tampoco_falla(
        self, client, folio_de_pension, servicio_configurado
    ):
        _adelantar_entrada(folio_de_pension)

        respuesta = client.get(ruta_de(folio_de_pension.uuid), secure=True)

        assert respuesta.status_code == 200
        assert respuesta.context["minutos"] is None
        assert respuesta.context["importe"] is None


class TestLimiteDeConsultas:
    def test_si_la_clave_expira_entre_add_e_incr_la_consulta_pasa(
        self, client, folio_abierto, servicio_configurado, monkeypatch
    ):
        # El contador expiró entre las dos operaciones: equivale a la primera
        # consulta de la ventana siguiente, no a un error.
        def expirada(*_args, **_kwargs):
            raise ValueError("la clave ya no existe")

        monkeypatch.setattr(cache, "incr", expirada)

        respuesta = client.get(ruta_de(folio_abierto.uuid), secure=True)

        assert respuesta.status_code == 200

    def test_la_respuesta_429_dice_cuando_volver(
        self, client, folio_abierto, servicio_configurado, monkeypatch
    ):
        monkeypatch.setattr(limites, "request_timestamp", lambda: 1_500_000_000.0)
        ruta = ruta_de(folio_abierto.uuid)
        for _ in range(60):
            client.get(ruta, secure=True)

        respuesta = client.get(ruta, secure=True)

        assert respuesta.status_code == 429
        assert respuesta["Retry-After"] == "60"
        assert "Demasiadas consultas" in respuesta.content.decode()
