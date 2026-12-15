"""
Correcciones del repaso final.

* `sembrar_demo` abortaba con un IntegrityError si ya existía un precio de
  automóvil en uso: creaba «General» de todos modos y la base admite un solo
  precio activo por tipo.
* Cotizar un boleto cancelado devolvía un importe que crecía con el tiempo,
  aunque ese boleto ya no puede cobrarse.
"""
from decimal import Decimal
from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command

from apps.estacionamiento import services
from apps.estacionamiento.domain.exceptions import FolioYaCerrado
from apps.estacionamiento.domain.tarifas import ParametrosTarifa
from apps.estacionamiento.models import Cajon, Tarifa, TipoVehiculo

pytestmark = pytest.mark.django_db

AUTO = TipoVehiculo.AUTOMOVIL


def _sembrar(**opciones) -> str:
    salida = StringIO()
    call_command("sembrar_demo", stdout=salida, **opciones)
    return salida.getvalue()


def _activos_de_auto():
    return Tarifa.objects.filter(tipo_vehiculo=AUTO, activa=True)


class TestSembrarDemo:
    @pytest.fixture(autouse=True)
    def sin_precio_de_auto(self):
        Tarifa.objects.filter(tipo_vehiculo=AUTO).update(activa=False)

    def test_deja_el_sistema_operable(self):
        salida = _sembrar()

        assert "Siembra completada." in salida
        assert _activos_de_auto().get().nombre == "General"
        assert Cajon.objects.count() == 27
        operador = get_user_model().objects.get(username="operador")
        assert operador.is_staff is False
        # Con lo sembrado se puede registrar una entrada.
        assert services.registrar_entrada(placa="ABC123", operador=operador)

    def test_es_idempotente(self):
        _sembrar()
        salida = _sembrar()

        assert "Tarifa existente" in salida
        assert "ya existía" in salida
        assert _activos_de_auto().count() == 1
        assert Cajon.objects.count() == 27

    def test_respeta_el_precio_que_ya_esta_en_uso(self):
        # Defecto corregido: antes abortaba con IntegrityError.
        propio = services.cambiar_precio(
            parametros=ParametrosTarifa(cuota_hora=Decimal("40.00"))
        )

        salida = _sembrar()

        assert "Tarifa existente" in salida
        assert _activos_de_auto().get().pk == propio.pk
        assert not Tarifa.objects.filter(nombre="General").exists()

    def test_reactiva_general_si_quedo_desactivada(self):
        _sembrar()
        _activos_de_auto().update(activa=False)

        _sembrar()

        assert _activos_de_auto().get().nombre == "General"

    def test_acepta_otro_inventario_y_otro_precio(self):
        _sembrar(automoviles=3, motocicletas=1, accesibles=0, cuota_hora=Decimal("45.00"))

        assert Cajon.objects.count() == 4
        assert _activos_de_auto().get().cuota_hora == Decimal("45.00")


class TestCotizarUnBoletoCancelado:
    def test_se_rechaza_en_lugar_de_dar_un_importe(self):
        operador = get_user_model().objects.create_user(username="cajero", password="x" * 12)
        Tarifa.objects.filter(tipo_vehiculo=AUTO).update(activa=False)
        Tarifa.objects.create(nombre="Auto de prueba", cuota_hora=Decimal("30.00"))
        folio = services.registrar_entrada(placa="ABC123", operador=operador)
        folio = services.cancelar_folio(
            uuid_folio=folio.uuid, motivo="Placa mal tecleada", operador=operador
        )

        with pytest.raises(FolioYaCerrado, match="está cancelado"):
            services.cotizar_folio(folio)
