"""
Pantallas de la pensión que no recorre `test_pensiones_web`: la ficha, la
corrección de datos, la baja y la cancelación de pagos desde la web, y los
caminos de error de la lista, el cobro y el precio.

Lo que se fija: que cada error llegue al operador como mensaje y no como
página rota, que lo administrativo siga reservado al perfil administrativo
con su contraseña, y que ningún envío inválido mueva dinero ni datos.
"""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone

from apps.estacionamiento import services, services_caja, services_pensiones as sp
from apps.estacionamiento.domain.pensiones import MAXIMO_DIAS
from apps.estacionamiento.models import (
    EstadoPagoPension,
    EstadoPension,
    PagoPension,
    Pension,
    PlanPension,
    Tarifa,
    TipoVehiculo,
)
from apps.estacionamiento.web import views_pensiones

pytestmark = pytest.mark.django_db

CLAVE = "clave-de-prueba-1234"


@pytest.fixture(autouse=True)
def tarifa():
    return Tarifa.objects.create(
        nombre="Auto",
        tipo_vehiculo=TipoVehiculo.AUTOMOVIL,
        cuota_hora=Decimal("30.00"),
        minutos_cortesia=15,
        fraccion_minutos=1,
        vigente_desde=timezone.now() - timedelta(days=30),
    )


@pytest.fixture
def cajero():
    return get_user_model().objects.create_user(username="cajero", password=CLAVE)


@pytest.fixture
def duena():
    return get_user_model().objects.create_user(username="duena", password=CLAVE, is_staff=True)


@pytest.fixture
def sesion(client, cajero):
    client.force_login(cajero)
    return client


@pytest.fixture
def admin(client, duena):
    client.force_login(duena)
    return client


@pytest.fixture
def turno(cajero):
    return services_caja.abrir_turno(operador=cajero, fondo_inicial=Decimal("0"))


def _alta(operador, placa="ABC123"):
    return sp.registrar_pension(
        placa=placa, tipo_vehiculo=TipoVehiculo.AUTOMOVIL,
        nombre_cliente="Sara Ibarra", telefono="5512345678", operador=operador,
    )


def _cobrar(pension, operador, dias=1):
    return sp.cobrar_pension(
        pension_id=pension.pk, dias=dias, pago_recibido=None, operador=operador
    )


def _mensajes(respuesta) -> list[str]:
    return [str(m) for m in get_messages(respuesta.wsgi_request)]


class TestLista:
    def test_un_filtro_desconocido_se_ignora(self, sesion, cajero):
        _alta(cajero)
        respuesta = sesion.get(reverse("web:pensiones"), {"estado": "<script>"})
        assert respuesta.status_code == 200
        assert respuesta.context["filtro"] == ""
        assert "ABC123" in respuesta.content.decode()

    @pytest.mark.parametrize("pagina", ["abc", "0", "-3", ""])
    def test_una_pagina_invalida_es_la_primera(self, sesion, pagina):
        respuesta = sesion.get(reverse("web:pensiones"), {"pagina": pagina})
        assert respuesta.status_code == 200
        assert respuesta.context["pagina"] == 1

    def test_pagina_de_a_por_pagina(self, sesion, cajero, monkeypatch):
        monkeypatch.setattr(views_pensiones, "POR_PAGINA", 2)
        for placa in ("AAA111", "BBB222", "CCC333"):
            _alta(cajero, placa=placa)

        primera = sesion.get(reverse("web:pensiones"))
        assert primera.context["total"] == 3
        assert len(primera.context["filas"]) == 2
        assert primera.context["hay_siguiente"]
        assert "pagina=2" in primera.content.decode()

        segunda = sesion.get(reverse("web:pensiones"), {"pagina": "2"})
        assert len(segunda.context["filas"]) == 1
        assert not segunda.context["hay_siguiente"]
        assert "pagina=1" in segunda.content.decode()

    def test_el_filtro_de_bajas_muestra_solo_las_bajas(self, sesion, cajero):
        _alta(cajero)
        baja = _alta(cajero, placa="XYZ987")
        sp.dar_de_baja(pension_id=baja.pk, motivo="Se mudó", operador=cajero)

        contenido = sesion.get(reverse("web:pensiones"), {"estado": "BAJA"}).content.decode()
        assert "XYZ987" in contenido
        assert "ABC123" not in contenido
        # Sin filtro, la baja no estorba en la lista del día.
        contenido = sesion.get(reverse("web:pensiones")).content.decode()
        assert "XYZ987" not in contenido


class TestAlta:
    def test_la_placa_de_la_direccion_llega_precargada(self, sesion):
        contenido = sesion.get(reverse("web:pension_nueva"), {"placa": "VGH3120"}).content.decode()
        assert 'value="VGH3120"' in contenido

    def test_sin_precio_vigente_no_da_de_alta(self, sesion):
        PlanPension.objects.update(activo=False)
        respuesta = sesion.post(
            reverse("web:pension_nueva"),
            {"placa": "ABC123", "tipo_vehiculo": "AUTO", "nombre_cliente": "Ana"},
        )
        assert respuesta.status_code == 400
        assert "No hay precio de pensión configurado" in respuesta.content.decode()
        assert not Pension.objects.exists()


class TestFicha:
    def test_no_existe(self, sesion):
        assert sesion.get(reverse("web:pension", args=[999])).status_code == 404

    def test_el_operador_ve_la_ficha_sin_acciones_administrativas(self, sesion, cajero):
        pension = _alta(cajero)
        contenido = sesion.get(reverse("web:pension", args=[pension.pk])).content.decode()
        assert "Pensión ABC123" in contenido
        assert "Sara Ibarra" in contenido
        assert "Nunca se ha cobrado" in contenido
        assert "Sin pagos todavía" in contenido
        assert reverse("web:pension_cobrar", args=[pension.pk]) in contenido
        assert "Administración" not in contenido
        assert reverse("web:pension_baja", args=[pension.pk]) not in contenido

    def test_la_ficha_muestra_pagos_estancia_y_el_pago_cancelable(
        self, admin, cajero, turno
    ):
        pension = _alta(cajero)
        _cobrar(pension, cajero)
        segundo = _cobrar(pension, cajero, dias=2)
        services.registrar_entrada(placa="ABC123", operador=cajero)

        respuesta = admin.get(reverse("web:pension", args=[pension.pk]))
        contenido = respuesta.content.decode()
        assert len(respuesta.context["pagos"]) == 2
        # Solo el último pago vigente se ofrece para cancelar.
        assert respuesta.context["cancelable"] == segundo
        assert reverse("web:pension_cancelar_pago", args=[segundo.pk]) in contenido
        assert "Cancelar el último pago ($360.00)" in contenido
        assert respuesta.context["dentro"] is not None
        assert "Dentro" in contenido
        assert reverse("web:pension_recibo", args=[segundo.uuid]) in contenido
        # Los dos formularios de motivo no comparten identificadores.
        assert 'id="cancelar_motivo"' in contenido
        assert 'id="baja_motivo"' in contenido

    def test_con_el_turno_cortado_ya_no_se_ofrece_cancelar(self, admin, cajero, turno):
        pension = _alta(cajero)
        _cobrar(pension, cajero)
        services_caja.cerrar_turno(turno_id=turno.pk, efectivo_declarado=Decimal("180.00"))

        respuesta = admin.get(reverse("web:pension", args=[pension.pk]))
        assert respuesta.context["cancelable"] is None
        assert "Cancelar el último pago" not in respuesta.content.decode()

    def test_vencida_avisa_que_el_excedente_se_cobra(self, sesion, cajero):
        pension = _alta(cajero)
        Pension.objects.filter(pk=pension.pk).update(
            vigente_hasta=timezone.now() - timedelta(hours=1)
        )
        contenido = sesion.get(reverse("web:pension", args=[pension.pk])).content.decode()
        assert "venció" in contenido
        assert "Renovar con el vehículo dentro cubre ese tiempo." in contenido

    def test_de_baja_muestra_el_motivo_y_no_ofrece_cobrar(self, admin, cajero, duena):
        pension = _alta(cajero)
        sp.dar_de_baja(pension_id=pension.pk, motivo="Se mudó", operador=duena)
        contenido = admin.get(reverse("web:pension", args=[pension.pk])).content.decode()
        assert "Dada de baja" in contenido
        assert "Motivo: Se mudó" in contenido
        assert reverse("web:pension_cobrar", args=[pension.pk]) not in contenido
        assert "Administración" not in contenido


class TestCorreccionDeDatos:
    def _datos(self, **cambios):
        datos = {
            "nombre_cliente": "  Sara Ibarra López ",
            "telefono": "55 1234 0000",
            "descripcion_vehiculo": " Versa gris ",
            "notas": "Llega de noche",
        }
        datos.update(cambios)
        return datos

    def test_el_operador_no_corrige(self, sesion, cajero):
        pension = _alta(cajero)
        respuesta = sesion.post(reverse("web:pension", args=[pension.pk]), self._datos())
        assert respuesta["Location"] == reverse("web:pension", args=[pension.pk])
        assert "Solo el perfil administrativo corrige los datos." in _mensajes(respuesta)
        pension.refresh_from_db()
        assert pension.nombre_cliente == "Sara Ibarra"

    def test_la_duena_corrige_y_se_normaliza(self, admin, cajero):
        pension = _alta(cajero)
        respuesta = admin.post(reverse("web:pension", args=[pension.pk]), self._datos())
        assert respuesta["Location"] == reverse("web:pension", args=[pension.pk])
        assert "Datos de la pensión corregidos." in _mensajes(respuesta)
        pension.refresh_from_db()
        assert pension.nombre_cliente == "Sara Ibarra López"
        assert pension.telefono == "5512340000"
        assert pension.descripcion_vehiculo == "Versa gris"
        assert pension.notas == "Llega de noche"
        # La placa no se toca desde aquí.
        assert pension.placa == "ABC123"

    def test_un_envio_invalido_muestra_el_error_y_no_cambia_nada(self, admin, cajero):
        pension = _alta(cajero)
        respuesta = admin.post(
            reverse("web:pension", args=[pension.pk]), self._datos(nombre_cliente="")
        )
        assert respuesta.status_code == 200
        assert respuesta.context["form_datos"].errors
        pension.refresh_from_db()
        assert pension.nombre_cliente == "Sara Ibarra"

    def test_una_pension_de_baja_no_se_corrige(self, admin, cajero, duena):
        pension = _alta(cajero)
        sp.dar_de_baja(pension_id=pension.pk, motivo="Se mudó", operador=duena)
        respuesta = admin.post(reverse("web:pension", args=[pension.pk]), self._datos())
        assert respuesta.status_code == 200
        assert "La pensión de ABC123 está dada de baja." in _mensajes(respuesta)
        pension.refresh_from_db()
        assert pension.nombre_cliente == "Sara Ibarra"


class TestBaja:
    def test_sin_motivo_no_hay_baja(self, admin, cajero):
        pension = _alta(cajero)
        respuesta = admin.post(reverse("web:pension_baja", args=[pension.pk]), {"clave": CLAVE})
        assert "La baja requiere el motivo y su contraseña." in _mensajes(respuesta)
        pension.refresh_from_db()
        assert pension.estado == EstadoPension.ACTIVA

    def test_una_segunda_baja_avisa_y_no_rompe(self, admin, cajero, duena):
        pension = _alta(cajero)
        sp.dar_de_baja(pension_id=pension.pk, motivo="Se mudó", operador=duena)
        respuesta = admin.post(
            reverse("web:pension_baja", args=[pension.pk]), {"motivo": "Otra", "clave": CLAVE}
        )
        assert respuesta["Location"] == reverse("web:pension", args=[pension.pk])
        assert "La pensión de ABC123 ya estaba dada de baja." in _mensajes(respuesta)
        pension.refresh_from_db()
        assert pension.motivo_baja == "Se mudó"

    def test_una_pension_inexistente_avisa(self, admin):
        respuesta = admin.post(
            reverse("web:pension_baja", args=[999]), {"motivo": "x", "clave": CLAVE}
        )
        assert "No existe la pensión 999." in _mensajes(respuesta)

    def test_la_baja_avisa_que_no_hay_reembolso(self, admin, cajero):
        pension = _alta(cajero)
        respuesta = admin.post(
            reverse("web:pension_baja", args=[pension.pk]), {"motivo": "Se mudó", "clave": CLAVE}
        )
        assert any("No se reembolsa nada" in m for m in _mensajes(respuesta))

    def test_solo_por_post(self, admin, cajero):
        pension = _alta(cajero)
        assert admin.get(reverse("web:pension_baja", args=[pension.pk])).status_code == 405


class TestCancelarPago:
    def _url(self, pago):
        return reverse("web:pension_cancelar_pago", args=[pago.pk])

    def test_la_duena_cancela_el_ultimo_pago_y_la_vigencia_retrocede(
        self, admin, cajero, turno
    ):
        pension = _alta(cajero)
        primero = _cobrar(pension, cajero)
        segundo = _cobrar(pension, cajero)

        respuesta = admin.post(self._url(segundo), {"motivo": "Cobro doble", "clave": CLAVE})
        assert respuesta["Location"] == reverse("web:pension", args=[pension.pk])
        assert any("Pago de $180.00 cancelado" in m for m in _mensajes(respuesta))
        segundo.refresh_from_db()
        assert segundo.estado == EstadoPagoPension.CANCELADO
        assert segundo.motivo_cancelacion == "Cobro doble"
        pension.refresh_from_db()
        assert pension.vigente_hasta == primero.periodo_hasta

    def test_un_pago_anterior_no_se_cancela(self, admin, cajero, turno):
        pension = _alta(cajero)
        primero = _cobrar(pension, cajero)
        _cobrar(pension, cajero)
        respuesta = admin.post(self._url(primero), {"motivo": "Error", "clave": CLAVE})
        assert any("Solo se cancela el último pago" in m for m in _mensajes(respuesta))
        primero.refresh_from_db()
        assert primero.estado == EstadoPagoPension.VIGENTE

    @pytest.mark.parametrize(
        "datos, aviso",
        [
            ({"clave": CLAVE}, "La cancelación requiere el motivo y su contraseña."),
            ({"motivo": "Error"}, "La cancelación requiere el motivo y su contraseña."),
            ({"motivo": "Error", "clave": "mal"}, "Contraseña incorrecta. El pago sigue vigente."),
        ],
    )
    def test_sin_motivo_o_sin_contrasena_no_cancela(self, admin, cajero, turno, datos, aviso):
        pago = _cobrar(_alta(cajero), cajero)
        respuesta = admin.post(self._url(pago), datos)
        assert aviso in _mensajes(respuesta)
        pago.refresh_from_db()
        assert pago.estado == EstadoPagoPension.VIGENTE

    def test_el_operador_no_cancela(self, sesion, cajero, turno):
        pago = _cobrar(_alta(cajero), cajero)
        respuesta = sesion.post(self._url(pago), {"motivo": "Error", "clave": CLAVE})
        assert respuesta.status_code == 302
        pago.refresh_from_db()
        assert pago.estado == EstadoPagoPension.VIGENTE

    def test_un_pago_inexistente_es_404(self, admin):
        respuesta = admin.post(
            reverse("web:pension_cancelar_pago", args=[999]), {"motivo": "x", "clave": CLAVE}
        )
        assert respuesta.status_code == 404


class TestCobro:
    def test_una_pension_de_baja_no_se_cobra(self, sesion, cajero, duena, turno):
        pension = _alta(cajero)
        sp.dar_de_baja(pension_id=pension.pk, motivo="Se mudó", operador=duena)
        for respuesta in (
            sesion.get(reverse("web:pension_cobrar", args=[pension.pk])),
            sesion.post(reverse("web:pension_cobrar", args=[pension.pk]), {"dias": "1"}),
        ):
            assert respuesta["Location"] == reverse("web:pension", args=[pension.pk])
            assert "La pensión de ABC123 está dada de baja." in _mensajes(respuesta)
        assert not PagoPension.objects.exists()

    @pytest.mark.parametrize(
        "pedido, esperado", [("abc", 1), ("0", 1), ("-2", 1), ("7", 7), ("999", MAXIMO_DIAS)]
    )
    def test_los_dias_de_la_direccion_se_acotan(self, sesion, cajero, turno, pedido, esperado):
        pension = _alta(cajero)
        respuesta = sesion.get(reverse("web:pension_cobrar", args=[pension.pk]), {"dias": pedido})
        assert respuesta.status_code == 200
        assert respuesta.context["dias"] == esperado
        assert respuesta.context["cotizacion"]["monto"] == Decimal("180.00") * esperado

    def test_un_envio_invalido_avisa_y_no_cobra(self, sesion, cajero, turno):
        pension = _alta(cajero)
        respuesta = sesion.post(
            reverse("web:pension_cobrar", args=[pension.pk]), {"dias": "40"}
        )
        assert respuesta.status_code == 200
        assert "Revise los días y el pago capturado." in _mensajes(respuesta)
        # La pantalla vuelve con el tope, no con lo que se tecleó.
        assert respuesta.context["dias"] == MAXIMO_DIAS
        assert not PagoPension.objects.exists()

    def test_un_pago_insuficiente_avisa_y_no_cobra(self, sesion, cajero, turno):
        pension = _alta(cajero)
        respuesta = sesion.post(
            reverse("web:pension_cobrar", args=[pension.pk]),
            {"dias": "1", "pago_recibido": "100.00"},
        )
        assert respuesta.status_code == 200
        assert any("es menor al monto de la pensión" in m for m in _mensajes(respuesta))
        assert not PagoPension.objects.exists()

    def test_sin_precio_vigente_vuelve_a_la_ficha(self, sesion, cajero):
        pension = _alta(cajero)
        PlanPension.objects.update(activo=False)
        respuesta = sesion.get(reverse("web:pension_cobrar", args=[pension.pk]))
        assert respuesta["Location"] == reverse("web:pension", args=[pension.pk])
        assert any("No hay precio de pensión configurado" in m for m in _mensajes(respuesta))

    def test_no_existe(self, sesion):
        assert sesion.get(reverse("web:pension_cobrar", args=[999])).status_code == 404


class TestPrecio:
    def test_la_pantalla_muestra_el_precio_actual(self, admin):
        respuesta = admin.get(reverse("web:pension_precio"))
        assert respuesta.status_code == 200
        assert respuesta.context["form"].initial["precio_diario"] == Decimal("180.00")

    @pytest.mark.parametrize(
        "datos, aviso",
        [
            ({"precio_diario": "0", "clave": CLAVE}, "Revise el precio capturado."),
            ({"precio_diario": "abc", "clave": CLAVE}, "Revise el precio capturado."),
            ({"precio_diario": "200.00", "clave": "mal"}, "Contraseña incorrecta. El precio no cambió."),
            ({"precio_diario": "200.00"}, "Contraseña incorrecta. El precio no cambió."),
        ],
    )
    def test_un_envio_invalido_no_cambia_el_precio(self, admin, datos, aviso):
        respuesta = admin.post(reverse("web:pension_precio"), datos)
        assert respuesta.status_code == 200
        assert aviso in _mensajes(respuesta)
        assert PlanPension.objects.get(activo=True).precio_diario == Decimal("180.00")
        # La contraseña nunca vuelve escrita en la página.
        assert CLAVE not in respuesta.content.decode()

    def test_el_cambio_lleva_a_la_tarifa_y_avisa(self, admin):
        respuesta = admin.post(
            reverse("web:pension_precio"), {"precio_diario": "200.00", "clave": CLAVE}
        )
        assert respuesta["Location"] == reverse("web:tarifa")
        assert any("$200.00 por día" in m for m in _mensajes(respuesta))
        assert PlanPension.objects.filter(activo=True).count() == 1
