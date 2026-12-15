"""
Los lockers en Métricas y en el PDF que se manda.

Lo que se fija: el ingreso por lockers se cuenta por fecha de cobro y sin las
devoluciones de $0, las cancelaciones se cuentan como indicador de control, y
el PDF dice lo mismo que la pantalla.
"""
from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest
import reportlab.rl_config
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.estacionamiento import (
    reportes_pdf,
    services_caja,
    services_lockers as sl,
    services_metricas,
)

pytestmark = pytest.mark.django_db

# Datos del cliente, obligatorios al rentar.
CLIENTE = {"nombre": "Cliente", "telefono": "5512345678"}

CLAVE = "clave-de-prueba-1234"


@pytest.fixture
def duena():
    return get_user_model().objects.create_user(username="duena", password=CLAVE, is_staff=True)


@pytest.fixture
def turno(duena):
    return services_caja.abrir_turno(operador=duena, fondo_inicial=Decimal("0"))


def _rango():
    zona = timezone.get_current_timezone()
    hoy = timezone.localtime().date()
    return (
        timezone.make_aware(datetime.combine(hoy - timedelta(days=7), time.min), zona),
        timezone.make_aware(datetime.combine(hoy, time.max), zona),
    )


def _cobrar_tras(minutos, numero, operador):
    renta = sl.rentar(
        **CLIENTE,
        numero=numero, operador=operador, momento=timezone.now() - timedelta(minutes=minutos)
    )
    return sl.cobrar(uuid=renta.uuid, pago_recibido=None, operador=operador)


@pytest.fixture
def escenario(duena, turno):
    _cobrar_tras(30, 1, duena)        # $10
    _cobrar_tras(61, 2, duena)        # $20
    _cobrar_tras(9 * 60, 3, duena)    # $25, todo el día
    sl.cobrar(uuid=sl.rentar(**CLIENTE, numero=4, operador=duena).uuid, pago_recibido=None, operador=duena)  # $0
    sl.cancelar(uuid=sl.rentar(**CLIENTE, numero=5, operador=duena).uuid, motivo="Registro por error", operador=duena)
    sl.rentar(**CLIENTE, numero=6, operador=duena)  # sigue en uso


class TestMetricas:
    def test_resume_el_periodo(self, escenario):
        lk = services_metricas.metricas_por_rango(*_rango())["lockers"]
        assert lk["ingreso"] == Decimal("55.00")
        assert lk["rentas"] == 3                      # la de $0 no es un cobro
        assert lk["ticket"] == Decimal("18.33")
        assert lk["dia_completo"] == 1
        assert lk["cancelaciones"] == 1
        assert (lk["en_uso"], lk["total"]) == (1, 28)

    def test_un_periodo_sin_lockers_no_inventa_cifras(self):
        lk = services_metricas.metricas_por_rango(*_rango())["lockers"]
        assert (lk["ingreso"], lk["rentas"], lk["ticket"]) == (Decimal("0.00"), 0, Decimal("0.00"))

    def test_la_pantalla_muestra_la_seccion(self, client, duena, escenario):
        client.force_login(duena)
        html = client.get(reverse("web:metricas")).content.decode()
        assert "Ingreso por lockers" in html
        assert "$55.00" in html
        assert "Canceladas sin cobro" in html


class TestPDF:
    def test_el_pdf_lleva_la_seccion_de_lockers(self, escenario, monkeypatch):
        monkeypatch.setattr(reportlab.rl_config, "pageCompression", 0)
        desde, hasta = _rango()
        pdf = reportes_pdf.construir_reporte(
            services_metricas.metricas_por_rango(desde, hasta),
            resumen=services_caja.reporte_por_rango(desde, hasta),
            solicitado_por="duena",
        )
        assert pdf.startswith(b"%PDF-")
        assert b"Ingreso por lockers" in pdf
        assert b"$55.00" in pdf
        assert b"Canceladas sin cobro" in pdf

    def test_sin_lockers_el_pdf_no_gana_una_seccion_vacia(self, monkeypatch):
        monkeypatch.setattr(reportlab.rl_config, "pageCompression", 0)
        desde, hasta = _rango()
        pdf = reportes_pdf.construir_reporte(
            services_metricas.metricas_por_rango(desde, hasta),
            resumen=services_caja.reporte_por_rango(desde, hasta),
            solicitado_por="duena",
        )
        assert b"Ingreso por lockers" not in pdf
