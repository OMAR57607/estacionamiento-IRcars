"""
Pantallas y casos de error de los lockers que no recorre `test_lockers`.

Lo que se fija: sacar un locker de servicio y devolverlo desde su detalle,
que cada error del cobro, la cancelación, el comprobante y el precio llegue
como mensaje y no como página rota, que nada inválido mueva dinero ni el
estado de un locker, y que lo administrativo siga reservado al perfil
administrativo.
"""
import uuid as uuidlib
from datetime import timedelta
from decimal import Decimal

import pytest
from django import forms
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone

from apps.estacionamiento import services_caja, services_lockers as sl
from apps.estacionamiento.domain.exceptions import (
    ErrorConfiguracion,
    LockerNoEncontrado,
    RentaNoEncontrada,
    SinTurnoAbierto,
    TarifaLockerNoConfigurada,
)
from apps.estacionamiento.models import EstadoRenta, Locker, RentaLocker, TarifaLocker, Turno
from apps.estacionamiento.web import views_lockers

pytestmark = pytest.mark.django_db

CLAVE = "clave-de-prueba-1234"
CLIENTE = {"nombre": "Laura", "telefono": "5512345678"}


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
    return services_caja.abrir_turno(operador=cajero, fondo_inicial=Decimal("100"))


def _rentar_hace(minutos: int, numero: int = 1, operador=None) -> RentaLocker:
    return sl.rentar(
        **CLIENTE,
        numero=numero,
        operador=operador,
        momento=timezone.now() - timedelta(minutes=minutos),
    )


def _mensajes(respuesta) -> list[str]:
    return [str(m) for m in get_messages(respuesta.wsgi_request)]


def _sin_tarifa():
    TarifaLocker.objects.update(activa=False)


class TestServicio:
    """Sacar un locker de servicio y devolverlo: no tenía ninguna prueba."""

    def _url(self, numero):
        return reverse("web:locker_servicio", args=[numero])

    def test_la_duena_lo_saca_y_lo_devuelve(self, admin):
        respuesta = admin.post(self._url(4), {"activo": "0"})
        assert respuesta["Location"] == reverse("web:locker", args=[4])
        assert "Locker 4 fuera de servicio." in _mensajes(respuesta)
        assert not Locker.objects.get(numero=4).activo

        contenido = admin.get(reverse("web:locker", args=[4])).content.decode()
        assert "Fuera de servicio" in contenido
        assert "Volver a poner en servicio" in contenido

        respuesta = admin.post(self._url(4), {"activo": "1"})
        assert "Locker 4 de vuelta en servicio." in _mensajes(respuesta)
        assert Locker.objects.get(numero=4).activo

    @pytest.mark.parametrize("datos", [{}, {"activo": "si"}, {"activo": ""}])
    def test_un_envio_sin_valor_reconocido_no_toca_el_locker(self, admin, datos):
        respuesta = admin.post(self._url(4), datos)
        assert respuesta["Location"] == reverse("web:locker", args=[4])
        assert "Acción no reconocida." in _mensajes(respuesta)
        assert Locker.objects.get(numero=4).activo

    def test_uno_ocupado_no_se_saca(self, admin, cajero):
        sl.rentar(**CLIENTE, numero=4, operador=cajero)
        respuesta = admin.post(self._url(4), {"activo": "0"})
        assert respuesta["Location"] == reverse("web:locker", args=[4])
        assert any("Cóbrelo antes de sacarlo de servicio" in m for m in _mensajes(respuesta))
        assert Locker.objects.get(numero=4).activo

    def test_un_numero_que_no_existe_avisa(self, admin):
        respuesta = admin.post(self._url(99), {"activo": "0"})
        assert "No existe el locker 99." in _mensajes(respuesta)

    def test_el_cajero_no_lo_saca(self, sesion):
        respuesta = sesion.post(self._url(4), {"activo": "0"})
        assert respuesta.status_code == 302
        assert Locker.objects.get(numero=4).activo

    def test_solo_por_post(self, admin):
        assert admin.get(self._url(4)).status_code == 405

    def test_el_detalle_ofrece_sacarlo_solo_a_la_duena(self, client, cajero, duena):
        client.force_login(cajero)
        assert "Sacar de servicio" not in client.get(reverse("web:locker", args=[4])).content.decode()
        client.force_login(duena)
        assert "Sacar de servicio" in client.get(reverse("web:locker", args=[4])).content.decode()

    def test_el_cajero_ve_fuera_de_servicio_sin_poder_devolverlo(self, sesion, duena):
        sl.cambiar_servicio(numero=4, activo=False, operador=duena)
        contenido = sesion.get(reverse("web:locker", args=[4])).content.decode()
        assert "No se puede rentar hasta que vuelva a servicio." in contenido
        assert "Volver a poner en servicio" not in contenido


class TestDetalle:
    def test_un_numero_que_no_existe_vuelve_al_tablero(self, sesion):
        respuesta = sesion.get(reverse("web:locker", args=[99]))
        assert respuesta["Location"] == reverse("web:lockers")
        assert "No existe el locker 99." in _mensajes(respuesta)

    def test_sin_precio_no_ofrece_rentar(self, sesion):
        _sin_tarifa()
        contenido = sesion.get(reverse("web:locker", args=[1])).content.decode()
        assert "No hay precio de locker configurado: no se puede rentar." in contenido
        assert reverse("web:locker_rentar", args=[1]) not in contenido

    def test_en_uso_muestra_el_importe_de_este_instante(self, sesion, cajero, turno):
        _rentar_hace(61, numero=2, operador=cajero)
        respuesta = sesion.get(reverse("web:locker", args=[2]))
        assert respuesta.context["cobro"].importe == Decimal("20.00")
        assert respuesta.context["puede_cobrar"]
        assert 'data-importe="20.00"' in respuesta.content.decode()

    def test_con_turno_de_otra_jornada_no_ofrece_cobrar(self, sesion, cajero):
        Turno.objects.create(operador=cajero, abierto_en=timezone.now() - timedelta(days=2))
        _rentar_hace(30, numero=2, operador=cajero)
        assert not sesion.get(reverse("web:locker", args=[2])).context["puede_cobrar"]


class TestRentarDesdeElDetalle:
    def test_un_numero_que_no_existe_avisa(self, sesion):
        respuesta = sesion.post(reverse("web:locker_rentar", args=[99]), CLIENTE)
        assert respuesta["Location"] == reverse("web:locker", args=[99])
        assert "No existe el locker 99." in _mensajes(respuesta)
        assert not RentaLocker.objects.exists()

    def test_sin_precio_no_renta(self, sesion):
        _sin_tarifa()
        respuesta = sesion.post(reverse("web:locker_rentar", args=[1]), CLIENTE)
        assert respuesta["Location"] == reverse("web:locker", args=[1])
        assert any("No hay precio de locker configurado" in m for m in _mensajes(respuesta))
        assert not RentaLocker.objects.exists()

    def test_uno_ocupado_no_se_renta_otra_vez(self, sesion, cajero):
        sl.rentar(**CLIENTE, numero=1, operador=cajero)
        respuesta = sesion.post(reverse("web:locker_rentar", args=[1]), CLIENTE)
        assert respuesta["Location"] == reverse("web:locker", args=[1])
        assert _mensajes(respuesta)
        assert RentaLocker.objects.count() == 1


class TestCapturaDefensiva:
    def test_si_el_locker_desaparece_entre_la_lista_y_el_envio(
        self, sesion, monkeypatch
    ):
        # La lista de la caja se arma con el inventario de ese momento; si el
        # locker ya no existe al recibir el envío, se avisa en la caja.
        def no_existe(numero):
            raise LockerNoEncontrado(f"No existe el locker {numero}.")

        monkeypatch.setattr(views_lockers.services_lockers, "obtener_locker", no_existe)
        respuesta = sesion.post(
            reverse("web:locker_captura"), {"numero": 5, "accion": "cobrar", **CLIENTE}
        )
        assert respuesta["Location"] == reverse("web:caja")
        assert "No existe el locker 5." in _mensajes(respuesta)
        assert not RentaLocker.objects.exists()

    def test_el_primer_error_sin_campo_usa_el_aviso_general(self):
        class Formulario(forms.Form):
            campo = forms.CharField(required=False)

            def clean(self):
                raise forms.ValidationError("Error general")

        form = Formulario({})
        assert not form.is_valid()
        assert views_lockers._primer_error(form, "Revise la captura.") == "Revise la captura."


class TestCobroDesdeLaWeb:
    def _url(self, renta):
        return reverse("web:locker_cobrar", args=[renta.uuid])

    def test_una_renta_que_no_existe_vuelve_al_tablero(self, sesion, turno):
        respuesta = sesion.post(reverse("web:locker_cobrar", args=[uuidlib.uuid4()]), {})
        assert respuesta["Location"] == reverse("web:lockers")
        assert "No existe esa renta de locker." in _mensajes(respuesta)

    def test_un_pago_invalido_no_cobra(self, sesion, cajero, turno):
        renta = _rentar_hace(30, numero=3, operador=cajero)
        respuesta = sesion.post(self._url(renta), {"pago_recibido": "abc"})
        assert respuesta["Location"] == reverse("web:locker", args=[3])
        assert "Revise el pago capturado." in _mensajes(respuesta)
        renta.refresh_from_db()
        assert renta.estado == EstadoRenta.ABIERTA

    def test_un_pago_insuficiente_no_cobra(self, sesion, cajero, turno):
        renta = _rentar_hace(30, numero=3, operador=cajero)
        respuesta = sesion.post(self._url(renta), {"pago_recibido": "5.00"})
        assert respuesta["Location"] == reverse("web:locker", args=[3])
        assert _mensajes(respuesta)
        renta.refresh_from_db()
        assert renta.estado == EstadoRenta.ABIERTA

    def test_sin_turno_no_cobra(self, sesion, cajero):
        renta = _rentar_hace(30, numero=3, operador=cajero)
        respuesta = sesion.post(self._url(renta), {})
        assert any("No hay un turno de caja abierto" in m for m in _mensajes(respuesta))
        renta.refresh_from_db()
        assert renta.estado == EstadoRenta.ABIERTA

    def test_con_turno_de_otra_jornada_no_cobra(self, sesion, cajero):
        Turno.objects.create(operador=cajero, abierto_en=timezone.now() - timedelta(days=2))
        renta = _rentar_hace(30, numero=3, operador=cajero)
        respuesta = sesion.post(self._url(renta), {})
        assert any("Ciérrelo antes de cobrar" in m for m in _mensajes(respuesta))
        renta.refresh_from_db()
        assert renta.estado == EstadoRenta.ABIERTA

    def test_cobrar_dos_veces_avisa_y_no_duplica(self, sesion, cajero, turno):
        renta = _rentar_hace(30, numero=3, operador=cajero)
        sesion.post(self._url(renta), {})
        respuesta = sesion.post(self._url(renta), {})
        assert respuesta["Location"] == reverse("web:locker", args=[3])
        assert "La renta del locker 3 ya está cobrada." in _mensajes(respuesta)
        renta.refresh_from_db()
        assert renta.importe == Decimal("10.00")


class TestComprobante:
    def test_una_renta_que_no_existe_vuelve_al_tablero(self, sesion):
        respuesta = sesion.get(reverse("web:locker_renta", args=[uuidlib.uuid4()]))
        assert respuesta["Location"] == reverse("web:lockers")
        assert "No existe esa renta de locker." in _mensajes(respuesta)

    def test_abierta_muestra_lo_que_va_y_cerrada_lo_cobrado(self, sesion, cajero, turno):
        renta = _rentar_hace(61, numero=3, operador=cajero)
        abierta = sesion.get(reverse("web:locker_renta", args=[renta.uuid]))
        assert abierta.context["cobro"].importe == Decimal("20.00")

        sl.cobrar(uuid=renta.uuid, pago_recibido=None, operador=cajero)
        cerrada = sesion.get(reverse("web:locker_renta", args=[renta.uuid]))
        assert "cobro" not in cerrada.context
        assert "$20.00" in cerrada.content.decode()


class TestCancelacionDesdeLaWeb:
    def _url(self, renta):
        return reverse("web:locker_cancelar", args=[renta.uuid])

    def test_una_renta_que_no_existe_vuelve_al_tablero(self, admin):
        respuesta = admin.post(
            reverse("web:locker_cancelar", args=[uuidlib.uuid4()]),
            {"motivo": "x", "clave": CLAVE},
        )
        assert respuesta["Location"] == reverse("web:lockers")
        assert "No existe esa renta de locker." in _mensajes(respuesta)

    @pytest.mark.parametrize("datos", [{"clave": CLAVE}, {"motivo": "Error"}, {}])
    def test_sin_motivo_o_sin_contrasena_no_cancela(self, admin, cajero, datos):
        renta = sl.rentar(**CLIENTE, numero=2, operador=cajero)
        respuesta = admin.post(self._url(renta), datos)
        assert respuesta["Location"] == reverse("web:locker", args=[2])
        assert "La cancelación requiere el motivo y su contraseña." in _mensajes(respuesta)
        renta.refresh_from_db()
        assert renta.estado == EstadoRenta.ABIERTA

    def test_la_contrasena_incorrecta_lo_dice(self, admin, cajero):
        renta = sl.rentar(**CLIENTE, numero=2, operador=cajero)
        respuesta = admin.post(self._url(renta), {"motivo": "Error", "clave": "mal"})
        assert "Contraseña incorrecta. La renta sigue en uso." in _mensajes(respuesta)

    def test_una_cobrada_no_se_cancela_desde_la_web(self, admin, cajero, turno):
        renta = _rentar_hace(30, numero=2, operador=cajero)
        sl.cobrar(uuid=renta.uuid, pago_recibido=None, operador=cajero)
        respuesta = admin.post(self._url(renta), {"motivo": "Error", "clave": CLAVE})
        assert respuesta["Location"] == reverse("web:locker", args=[2])
        assert any("Solo se cancela una renta sin cobrar" in m for m in _mensajes(respuesta))
        renta.refresh_from_db()
        assert renta.estado == EstadoRenta.CERRADA

    def test_cancelar_avisa_y_vuelve_al_tablero(self, admin, cajero):
        renta = sl.rentar(**CLIENTE, numero=2, operador=cajero)
        respuesta = admin.post(self._url(renta), {"motivo": "Error", "clave": CLAVE})
        assert respuesta["Location"] == reverse("web:lockers")
        assert "Renta del locker 2 cancelada sin cobro." in _mensajes(respuesta)


class TestPrecioDesdeLaWeb:
    URL = "web:locker_precio"

    def _vigente(self):
        tarifa = TarifaLocker.objects.get(activa=True)
        return tarifa.cuota_hora, tarifa.tope_diario

    def test_la_pantalla_muestra_el_precio_actual(self, admin):
        respuesta = admin.get(reverse(self.URL))
        assert respuesta.status_code == 200
        assert respuesta.context["form"].initial == {
            "cuota_hora": Decimal("10.00"), "tope_diario": Decimal("25.00")
        }

    def test_sin_precio_la_pantalla_abre_vacia(self, admin):
        _sin_tarifa()
        respuesta = admin.get(reverse(self.URL))
        assert respuesta.status_code == 200
        assert respuesta.context["form"].initial == {}

    @pytest.mark.parametrize(
        "datos, aviso",
        [
            ({"cuota_hora": "0", "clave": CLAVE}, "Revise el precio capturado."),
            ({"cuota_hora": "abc", "clave": CLAVE}, "Revise el precio capturado."),
            ({"cuota_hora": "12", "tope_diario": "30", "clave": "mal"},
             "Contraseña incorrecta. El precio no cambió."),
            ({"cuota_hora": "12", "tope_diario": "30"},
             "Contraseña incorrecta. El precio no cambió."),
        ],
    )
    def test_un_envio_invalido_no_cambia_el_precio(self, admin, datos, aviso):
        respuesta = admin.post(reverse(self.URL), datos)
        assert respuesta.status_code == 200
        assert aviso in _mensajes(respuesta)
        assert self._vigente() == (Decimal("10.00"), Decimal("25.00"))
        assert CLAVE not in respuesta.content.decode()

    def test_el_dia_mas_barato_que_la_hora_se_rechaza_con_su_motivo(self, admin):
        # El formulario aplica la misma regla que el motor y dice el motivo
        # junto a los campos; el servicio la repite para la API y los scripts.
        respuesta = admin.post(
            reverse(self.URL), {"cuota_hora": "30", "tope_diario": "20", "clave": CLAVE}
        )
        assert respuesta.status_code == 200
        assert "Revise el precio capturado." in _mensajes(respuesta)
        assert (
            "El precio de todo el día no puede ser menor que el de una hora."
            in respuesta.content.decode()
        )
        assert self._vigente() == (Decimal("10.00"), Decimal("25.00"))
        assert TarifaLocker.objects.filter(activa=True).count() == 1

    def test_sin_tope_diario_queda_sin_maximo(self, admin):
        respuesta = admin.post(reverse(self.URL), {"cuota_hora": "12", "clave": CLAVE})
        assert respuesta["Location"] == reverse("web:tarifa")
        assert any("$12.00 la hora" in m for m in _mensajes(respuesta))
        assert self._vigente() == (Decimal("12.00"), None)


class TestServiciosCasosDeError:
    def test_sin_tarifa(self):
        _sin_tarifa()
        assert sl.tarifa_vigente_o_nada() is None
        with pytest.raises(TarifaLockerNoConfigurada):
            sl.tarifa_vigente()

    def test_inexistentes(self, cajero, duena):
        with pytest.raises(LockerNoEncontrado):
            sl.obtener_locker(99)
        with pytest.raises(LockerNoEncontrado):
            sl.rentar(**CLIENTE, numero=99, operador=cajero)
        with pytest.raises(LockerNoEncontrado):
            sl.cambiar_servicio(numero=99, activo=False, operador=duena)
        for caso in (
            lambda u: sl.obtener_renta(u),
            lambda u: sl.cancelar(uuid=u, motivo="x", operador=duena),
        ):
            with pytest.raises(RentaNoEncontrada):
                caso(uuidlib.uuid4())

    def test_cobrar_una_renta_inexistente(self, cajero, turno):
        with pytest.raises(RentaNoEncontrada):
            sl.cobrar(uuid=uuidlib.uuid4(), pago_recibido=None, operador=cajero)

    def test_el_turno_de_otra_jornada_frena_el_cobro(self, cajero):
        Turno.objects.create(operador=cajero, abierto_en=timezone.now() - timedelta(days=2))
        renta = _rentar_hace(30, operador=cajero)
        with pytest.raises(SinTurnoAbierto, match="Ciérrelo antes de cobrar"):
            sl.cobrar(uuid=renta.uuid, pago_recibido=None, operador=cajero)
        renta.refresh_from_db()
        assert renta.estado == EstadoRenta.ABIERTA

    @pytest.mark.parametrize(
        "cuota, tope", [(Decimal("0"), None), (None, None), (Decimal("30"), Decimal("20"))]
    )
    def test_un_precio_que_el_motor_rechaza_no_queda_vigente(self, cuota, tope):
        with pytest.raises(ErrorConfiguracion):
            sl.cambiar_precio(cuota_hora=cuota, tope_diario=tope)
        assert TarifaLocker.objects.filter(activa=True).count() == 1
        assert TarifaLocker.objects.get(activa=True).cuota_hora == Decimal("10.00")
