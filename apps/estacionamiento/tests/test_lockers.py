"""
Renta de lockers: casos de uso, corte de caja y pantallas.

Lo que se fija:

* El inventario y el precio llegan con la migración: 28 lockers y $10/$25.
* Un locker no se renta dos veces ni fuera de servicio.
* El cobro exige turno, usa el precio con que se rentó y entra al corte en
  su propio renglón.
* Cancelar solo una renta sin cobrar, y solo el perfil administrativo con su
  contraseña: es el movimiento con que se taparía un cobro embolsado.
* La rejilla se dibuja con los 28 números y las siete columnas del mueble.
"""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.estacionamiento import services_caja, services_lockers as sl
from apps.estacionamiento.domain.exceptions import (
    ErrorConfiguracion,
    LockerNoDisponible,
    PagoInsuficiente,
    RentaYaCerrada,
    SinTurnoAbierto,
)
from apps.estacionamiento.models import (
    EstadoRenta,
    Locker,
    RentaLocker,
    TarifaLocker,
)

pytestmark = pytest.mark.django_db

CLAVE = "clave-de-prueba-1234"

# Datos del cliente, obligatorios al rentar.
CLIENTE = {"nombre": "Cliente", "telefono": "5512345678"}


@pytest.fixture
def cajero():
    return get_user_model().objects.create_user(username="cajero", password=CLAVE)


@pytest.fixture
def duena():
    return get_user_model().objects.create_user(username="duena", password=CLAVE, is_staff=True)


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


class TestInventarioInicial:
    def test_la_migracion_deja_28_lockers_numerados(self):
        assert list(Locker.objects.values_list("numero", flat=True)) == list(range(1, 29))

    def test_la_migracion_deja_el_precio_pedido(self):
        tarifa = TarifaLocker.objects.get(activa=True)
        assert tarifa.cuota_hora == Decimal("10.00")
        assert tarifa.tope_diario == Decimal("25.00")


class TestRenta:
    def test_rentar_ocupa_el_locker(self, cajero):
        renta = sl.rentar(**CLIENTE, numero=5, referencia="  Laura  ", operador=cajero)
        assert renta.estado == EstadoRenta.ABIERTA
        assert renta.referencia == "Laura"
        assert sl.conteos(sl.tablero())["ocupado"] == 1

    def test_no_se_renta_dos_veces(self, cajero):
        sl.rentar(**CLIENTE, numero=5, operador=cajero)
        with pytest.raises(LockerNoDisponible):
            sl.rentar(**CLIENTE, numero=5, operador=cajero)

    def test_no_se_renta_uno_fuera_de_servicio(self, cajero, duena):
        sl.cambiar_servicio(numero=3, activo=False, operador=duena)
        with pytest.raises(LockerNoDisponible):
            sl.rentar(**CLIENTE, numero=3, operador=cajero)

    def test_no_se_saca_de_servicio_uno_ocupado(self, cajero, duena):
        sl.rentar(**CLIENTE, numero=3, operador=cajero)
        with pytest.raises(LockerNoDisponible):
            sl.cambiar_servicio(numero=3, activo=False, operador=duena)

    def test_rentar_no_exige_turno(self, cajero):
        """No mueve efectivo hasta que se cobra."""
        assert sl.rentar(**CLIENTE, numero=1, operador=cajero).turno is None


class TestCobro:
    def test_exige_turno_abierto(self, cajero):
        renta = _rentar_hace(30, operador=cajero)
        with pytest.raises(SinTurnoAbierto):
            sl.cobrar(uuid=renta.uuid, pago_recibido=None, operador=cajero)

    def test_cobra_por_tiempo_y_libera(self, cajero, turno):
        renta = _rentar_hace(76, operador=cajero)
        renta = sl.cobrar(uuid=renta.uuid, pago_recibido=Decimal("50"), operador=cajero)
        assert renta.estado == EstadoRenta.CERRADA
        assert renta.importe == Decimal("20.00")
        assert renta.cambio == Decimal("30.00")
        assert renta.turno == turno
        assert renta.tarifa_cuota_hora == Decimal("10.00")
        assert renta.tarifa_tope_diario == Decimal("25.00")
        # El locker queda libre para otro cliente.
        assert sl.rentar(**CLIENTE, numero=1, operador=cajero).estado == EstadoRenta.ABIERTA

    def test_una_hora_y_un_minuto_cuesta_20(self, cajero, turno):
        renta = _rentar_hace(61, operador=cajero)
        renta = sl.cobrar(uuid=renta.uuid, pago_recibido=None, operador=cajero)
        assert renta.importe == Decimal("20.00")

    def test_todo_el_dia_cuesta_25(self, cajero, turno):
        renta = _rentar_hace(9 * 60, operador=cajero)
        renta = sl.cobrar(uuid=renta.uuid, pago_recibido=None, operador=cajero)
        assert renta.importe == Decimal("25.00")

    def test_devuelto_en_el_primer_minuto_no_cuesta_ni_cuenta(self, cajero, turno):
        renta = sl.rentar(**CLIENTE, numero=6, operador=cajero)
        renta = sl.cobrar(uuid=renta.uuid, pago_recibido=None, operador=cajero)
        assert renta.importe == Decimal("0.00")
        assert services_caja.resumen_operativo(turno)["cobros_locker"] == 0
        assert services_caja.calcular_resumen(turno).cobros_locker == 0

    def test_pago_insuficiente(self, cajero, turno):
        renta = _rentar_hace(30, operador=cajero)
        with pytest.raises(PagoInsuficiente):
            sl.cobrar(uuid=renta.uuid, pago_recibido=Decimal("5"), operador=cajero)

    def test_no_se_cobra_dos_veces(self, cajero, turno):
        renta = _rentar_hace(30, operador=cajero)
        sl.cobrar(uuid=renta.uuid, pago_recibido=None, operador=cajero)
        with pytest.raises(RentaYaCerrada):
            sl.cobrar(uuid=renta.uuid, pago_recibido=None, operador=cajero)

    def test_se_cobra_con_el_precio_con_que_se_rento(self, cajero, duena, turno):
        renta = _rentar_hace(30, operador=cajero)
        sl.cambiar_precio(cuota_hora=Decimal("15"), tope_diario=Decimal("40"), operador=duena)
        renta = sl.cobrar(uuid=renta.uuid, pago_recibido=None, operador=cajero)
        assert renta.importe == Decimal("10.00")


class TestCorte:
    def test_el_cobro_entra_al_corte_en_su_renglon(self, cajero, turno):
        sl.cobrar(uuid=_rentar_hace(30, 1, cajero).uuid, pago_recibido=None, operador=cajero)
        sl.cobrar(uuid=_rentar_hace(600, 2, cajero).uuid, pago_recibido=None, operador=cajero)
        # Una renta abierta no suma nada.
        _rentar_hace(30, 3, cajero)

        turno_cerrado, resumen = services_caja.cerrar_turno(
            turno_id=turno.pk, efectivo_declarado=Decimal("135")
        )
        assert resumen.total_lockers == Decimal("35.00")
        assert resumen.cobros_locker == 2
        assert resumen.efectivo_esperado == Decimal("135.00")
        assert resumen.cuadra
        # Fotografía del cierre: el comprobante no se recalcula.
        turno_cerrado.refresh_from_db()
        assert turno_cerrado.total_lockers == Decimal("35.00")
        assert services_caja.calcular_resumen(turno_cerrado).total_lockers == Decimal("35.00")

    def test_el_avance_dice_cuantos_y_no_cuanto(self, cajero, turno):
        sl.cobrar(uuid=_rentar_hace(30, operador=cajero).uuid, pago_recibido=None, operador=cajero)
        avance = services_caja.resumen_operativo(turno)
        assert avance["cobros_locker"] == 1

    def test_el_reporte_suma_los_lockers_al_ingreso(self, cajero, turno):
        sl.cobrar(uuid=_rentar_hace(30, operador=cajero).uuid, pago_recibido=None, operador=cajero)
        ahora = timezone.now()
        datos = services_caja.reporte_por_rango(ahora - timedelta(days=1), ahora + timedelta(minutes=1))
        assert datos["lockers_cobrados"] == Decimal("10.00")
        assert datos["cobros_locker"] == 1
        assert datos["ingreso_total"] == Decimal("10.00")


class TestCancelacion:
    def test_cancela_una_renta_sin_cobrar(self, cajero, duena):
        renta = sl.rentar(**CLIENTE, numero=4, operador=cajero)
        renta = sl.cancelar(uuid=renta.uuid, motivo="Se registró por error", operador=duena)
        assert renta.estado == EstadoRenta.CANCELADA
        assert sl.rentar(**CLIENTE, numero=4, operador=cajero).estado == EstadoRenta.ABIERTA

    def test_exige_motivo(self, cajero, duena):
        renta = sl.rentar(**CLIENTE, numero=4, operador=cajero)
        with pytest.raises(ErrorConfiguracion):
            sl.cancelar(uuid=renta.uuid, motivo="  ", operador=duena)

    def test_una_cobrada_no_se_cancela(self, cajero, duena, turno):
        renta = _rentar_hace(30, operador=cajero)
        sl.cobrar(uuid=renta.uuid, pago_recibido=None, operador=cajero)
        with pytest.raises(RentaYaCerrada):
            sl.cancelar(uuid=renta.uuid, motivo="Intento de borrar", operador=duena)


class TestPantallas:
    def test_exigen_sesion(self, client):
        respuesta = client.get(reverse("web:lockers"))
        assert respuesta.status_code == 302

    def test_el_tablero_dibuja_los_28_numeros(self, client, cajero):
        client.force_login(cajero)
        sl.rentar(**CLIENTE, numero=10, operador=cajero)
        respuesta = client.get(reverse("web:lockers"))
        html = respuesta.content.decode()
        assert respuesta.status_code == 200
        assert "--columnas-lockers: 7" in html
        for numero in range(1, 29):
            assert reverse("web:locker", args=[numero]) in html
        assert 'class="puerta-locker ocupado"' in html

    def test_recorrido_completo_de_renta_a_cobro(self, client, cajero, turno):
        client.force_login(cajero)
        respuesta = client.post(
            reverse("web:locker_rentar", args=[7]), {"nombre": "Pedro", "telefono": "5512345678"}
        )
        renta = RentaLocker.objects.get(locker__numero=7, estado=EstadoRenta.ABIERTA)
        assert respuesta["Location"] == reverse("web:locker_renta", args=[renta.uuid])
        # Media hora después.
        renta.entrada_en -= timedelta(minutes=30)
        renta.save(update_fields=["entrada_en"])

        detalle = client.get(reverse("web:locker", args=[7])).content.decode()
        assert "Cobrar y liberar el locker 7" in detalle
        assert "$10.00" in detalle

        respuesta = client.post(
            reverse("web:locker_cobrar", args=[renta.uuid]), {"pago_recibido": "20"}
        )
        renta.refresh_from_db()
        assert renta.estado == EstadoRenta.CERRADA
        assert renta.cambio == Decimal("10.00")
        comprobante = client.get(respuesta["Location"]).content.decode()
        assert "Cambio $10.00" in comprobante

    def test_el_cajero_no_cancela(self, client, cajero):
        client.force_login(cajero)
        renta = sl.rentar(**CLIENTE, numero=2, operador=cajero)
        client.post(
            reverse("web:locker_cancelar", args=[renta.uuid]),
            {"motivo": "Lo quiero cancelar", "clave": CLAVE},
        )
        renta.refresh_from_db()
        assert renta.estado == EstadoRenta.ABIERTA

    def test_la_duena_cancela_con_su_clave(self, client, cajero, duena):
        renta = sl.rentar(**CLIENTE, numero=2, operador=cajero)
        client.force_login(duena)
        client.post(
            reverse("web:locker_cancelar", args=[renta.uuid]),
            {"motivo": "Registrado por error", "clave": "equivocada"},
        )
        renta.refresh_from_db()
        assert renta.estado == EstadoRenta.ABIERTA
        client.post(
            reverse("web:locker_cancelar", args=[renta.uuid]),
            {"motivo": "Registrado por error", "clave": CLAVE},
        )
        renta.refresh_from_db()
        assert renta.estado == EstadoRenta.CANCELADA

    def test_solo_la_duena_cambia_el_precio(self, client, cajero, duena):
        client.force_login(cajero)
        assert client.get(reverse("web:locker_precio")).status_code == 302
        client.force_login(duena)
        client.post(
            reverse("web:locker_precio"),
            {"cuota_hora": "12", "tope_diario": "30", "clave": CLAVE},
        )
        tarifa = TarifaLocker.objects.get(activa=True)
        assert (tarifa.cuota_hora, tarifa.tope_diario) == (Decimal("12.00"), Decimal("30.00"))
        # El anterior queda en el histórico.
        assert TarifaLocker.objects.filter(activa=False).exists()

    def test_la_caja_y_precio_muestran_los_lockers(self, client, cajero):
        client.force_login(cajero)
        caja = client.get(reverse("web:caja")).content.decode()
        assert reverse("web:lockers") in caja
        precio = client.get(reverse("web:tarifa")).content.decode()
        assert "Así se cobra · lockers" in precio

    def test_el_corte_muestra_el_renglon_de_lockers(self, client, cajero, duena, turno):
        sl.cobrar(uuid=_rentar_hace(30, operador=cajero).uuid, pago_recibido=None, operador=cajero)
        services_caja.cerrar_turno(turno_id=turno.pk, efectivo_declarado=Decimal("110"))
        client.force_login(duena)
        html = client.get(reverse("web:corte", args=[turno.pk])).content.decode()
        assert "Lockers cobrados (1)" in html


class TestCapturaEnCaja:
    """
    Rentar y cobrar desde la caja tecleando el número, con la misma lógica que
    la captura de placa: un campo, dos botones, y el servidor decide según el
    estado del locker.
    """

    def _capturar(self, client, numero, accion, nombre="Laura", telefono="5512345678"):
        return client.post(
            reverse("web:locker_captura"),
            {"numero": numero, "nombre": nombre, "telefono": telefono, "accion": accion},
        )

    def test_la_caja_muestra_la_captura_al_cajero(self, client, cajero):
        client.force_login(cajero)
        html = client.get(reverse("web:caja")).content.decode()
        assert reverse("web:locker_captura") in html
        assert 'name="numero"' in html
        assert 'value="rentar"' in html and 'value="cobrar"' in html

    def test_rentar_un_libre_lo_entrega(self, client, cajero):
        client.force_login(cajero)
        respuesta = self._capturar(client, 12, "rentar", "Laura", "55 1234 5678")
        renta = RentaLocker.objects.get(locker__numero=12, estado=EstadoRenta.ABIERTA)
        assert (renta.nombre, renta.telefono) == ("Laura", "5512345678")
        assert renta.operador_entrada == cajero
        assert respuesta["Location"] == reverse("web:locker_renta", args=[renta.uuid])

    def test_rentar_no_exige_turno(self, client, cajero):
        client.force_login(cajero)
        self._capturar(client, 3, "rentar")
        assert RentaLocker.objects.filter(locker__numero=3).exists()

    def test_rentar_uno_en_uso_abre_su_cobro_sin_rentar_otra_vez(self, client, cajero):
        sl.rentar(**CLIENTE, numero=4, operador=cajero)
        client.force_login(cajero)
        respuesta = self._capturar(client, 4, "rentar")
        assert respuesta["Location"] == reverse("web:locker", args=[4])
        assert RentaLocker.objects.filter(locker__numero=4).count() == 1

    def test_cobrar_uno_en_uso_abre_su_cobro(self, client, cajero, turno):
        _rentar_hace(30, numero=6, operador=cajero)
        client.force_login(cajero)
        respuesta = self._capturar(client, 6, "cobrar")
        assert respuesta["Location"] == reverse("web:locker", args=[6])
        detalle = client.get(respuesta["Location"]).content.decode()
        assert "Cobrar y liberar el locker 6" in detalle
        # Cobrar solo informa: la renta sigue abierta hasta recibir el pago.
        assert RentaLocker.objects.get(locker__numero=6).estado == EstadoRenta.ABIERTA

    def test_cobrar_uno_libre_avisa_y_vuelve_a_la_caja(self, client, cajero):
        client.force_login(cajero)
        respuesta = self._capturar(client, 9, "cobrar")
        assert respuesta["Location"] == reverse("web:caja")
        html = client.get(respuesta["Location"]).content.decode()
        assert "El locker 9 está libre: no hay renta que cobrar." in html

    def test_cobrar_uno_fuera_de_servicio_lo_dice(self, client, cajero, duena):
        sl.cambiar_servicio(numero=8, activo=False, operador=duena)
        client.force_login(cajero)
        respuesta = self._capturar(client, 8, "cobrar")
        html = client.get(respuesta["Location"]).content.decode()
        assert "El locker 8 está fuera de servicio" in html

    def test_rentar_uno_fuera_de_servicio_no_lo_entrega(self, client, cajero, duena):
        sl.cambiar_servicio(numero=8, activo=False, operador=duena)
        client.force_login(cajero)
        respuesta = self._capturar(client, 8, "rentar")
        assert respuesta["Location"] == reverse("web:caja")
        assert not RentaLocker.objects.filter(locker__numero=8).exists()

    @pytest.mark.parametrize("numero", ["", "0", "-3", "doce", "1.5"])
    def test_un_numero_invalido_no_renta_nada(self, client, cajero, numero):
        client.force_login(cajero)
        respuesta = self._capturar(client, numero, "rentar")
        assert respuesta["Location"] == reverse("web:caja")
        assert not RentaLocker.objects.exists()

    def test_un_numero_que_no_existe_lo_dice(self, client, cajero):
        client.force_login(cajero)
        respuesta = self._capturar(client, 99, "rentar")
        html = client.get(respuesta["Location"]).content.decode()
        assert "Elija un locker de la lista." in html
        assert not RentaLocker.objects.exists()

    def test_una_accion_desconocida_no_hace_nada(self, client, cajero):
        client.force_login(cajero)
        respuesta = self._capturar(client, 5, "cancelar")
        assert respuesta["Location"] == reverse("web:caja")
        assert not RentaLocker.objects.exists()

    def test_exige_sesion_y_post(self, client, cajero):
        assert self._capturar(client, 5, "rentar").status_code == 302
        assert not RentaLocker.objects.exists()
        client.force_login(cajero)
        assert client.get(reverse("web:locker_captura")).status_code == 405

    def test_la_lista_de_la_caja_muestra_los_rentados(self, client, cajero):
        sl.rentar(**CLIENTE, numero=15, referencia="Pedro", operador=cajero)
        sl.rentar(**CLIENTE, numero=2, operador=cajero)
        client.force_login(cajero)
        html = client.get(reverse("web:caja")).content.decode()
        assert "Lockers en uso (2)" in html
        assert "Pedro" in html
        # En orden de número, como el mueble.
        assert html.index(reverse("web:locker", args=[2])) < html.index(
            reverse("web:locker", args=[15])
        )

    def test_la_referencia_se_escapa_en_la_lista(self, client, cajero):
        sl.rentar(**CLIENTE, numero=1, referencia="<b>x</b>", operador=cajero)
        client.force_login(cajero)
        html = client.get(reverse("web:caja")).content.decode()
        assert "<b>x</b>" not in html
        assert "&lt;b&gt;x&lt;/b&gt;" in html

    def test_en_uso_lista_solo_las_abiertas_en_orden(self, cajero, turno):
        sl.rentar(**CLIENTE, numero=20, operador=cajero)
        sl.cobrar(uuid=_rentar_hace(30, numero=5, operador=cajero).uuid, pago_recibido=None, operador=cajero)
        sl.rentar(**CLIENTE, numero=3, referencia="Ana", operador=cajero)
        filas = sl.en_uso()
        assert [f["numero"] for f in filas] == [3, 20]
        assert filas[0]["referencia"] == "Ana"

    def test_el_comprobante_regresa_a_la_caja(self, client, cajero):
        client.force_login(cajero)
        respuesta = self._capturar(client, 11, "rentar")
        html = client.get(respuesta["Location"]).content.decode()
        assert reverse("web:caja") in html
        assert "Volver a la caja" in html


class TestNombreDePilaEnRenta:
    def test_el_servicio_guarda_nombre_y_sena_por_separado(self, cajero):
        renta = sl.rentar(numero=5, telefono="5512345678", nombre="  laura ", referencia="ABC123", operador=cajero)
        assert renta.nombre == "laura"
        assert renta.referencia == "ABC123"

    def test_el_servicio_exige_nombre_y_telefono(self, cajero):
        from apps.estacionamiento.domain.exceptions import (
            NombreDePilaNoValido,
            TelefonoNoValido,
        )

        with pytest.raises(NombreDePilaNoValido):
            sl.rentar(numero=5, nombre="", telefono="5512345678", operador=cajero)
        with pytest.raises(TelefonoNoValido):
            sl.rentar(numero=5, nombre="Laura", telefono="", operador=cajero)
        assert not RentaLocker.objects.exists()

    def test_un_locker_fuera_de_servicio_se_avisa_antes_que_los_datos(self, cajero, duena):
        sl.cambiar_servicio(numero=8, activo=False, operador=duena)
        with pytest.raises(LockerNoDisponible):
            sl.rentar(numero=8, nombre="", telefono="", operador=cajero)

    def test_el_servicio_rechaza_un_nombre_con_numeros(self, cajero):
        from apps.estacionamiento.domain.exceptions import NombreDePilaNoValido

        with pytest.raises(NombreDePilaNoValido):
            sl.rentar(numero=5, telefono="5512345678", nombre="ABC123", operador=cajero)
        assert not RentaLocker.objects.exists()

    def test_la_caja_renta_con_nombre_y_telefono(self, client, cajero):
        client.force_login(cajero)
        client.post(
            reverse("web:locker_captura"),
            {"numero": 14, "nombre": "Sofía", "telefono": "+52 (33) 9876-5432", "accion": "rentar"},
        )
        renta = RentaLocker.objects.get(locker__numero=14)
        assert (renta.nombre, renta.telefono) == ("Sofía", "3398765432")
        caja = client.get(reverse("web:caja")).content.decode()
        assert "Sofía" in caja
        # El teléfono no se exhibe en la caja; en el detalle, completo; en el
        # comprobante, solo los últimos cuatro dígitos.
        assert "3398765432" not in caja and "33 9876 5432" not in caja
        detalle = client.get(reverse("web:locker", args=[14])).content.decode()
        assert "33 9876 5432" in detalle and 'href="tel:3398765432"' in detalle
        comprobante = client.get(reverse("web:locker_renta", args=[renta.uuid])).content.decode()
        assert "Sofía" in comprobante
        assert "•• •••• 5432" in comprobante and "9876" not in comprobante

    def test_la_caja_rechaza_un_nombre_invalido_y_conserva_lo_capturado(self, client, cajero):
        client.force_login(cajero)
        respuesta = client.post(
            reverse("web:locker_captura"),
            {"numero": 14, "nombre": "Laura 55", "telefono": "5512345678", "accion": "rentar"},
        )
        assert respuesta.status_code == 400
        assert not RentaLocker.objects.exists()
        html = respuesta.content.decode()
        assert "El nombre de pila solo lleva letras" in html
        # Lo capturado sigue en los campos: no hay que teclearlo otra vez.
        assert 'value="Laura 55"' in html and 'value="5512345678"' in html
        assert '<option value="14" selected>' in html

    @pytest.mark.parametrize(
        "nombre, telefono, mensaje",
        [
            ("", "5512345678", "Anote el nombre de pila del cliente"),
            ("Laura", "", "Anote el teléfono del cliente"),
            ("Laura", "55 1234", "El teléfono debe tener 10 dígitos"),
            ("Laura", "55-uno-dos", "El teléfono solo lleva números"),
        ],
    )
    def test_rentar_exige_nombre_y_telefono(self, client, cajero, nombre, telefono, mensaje):
        client.force_login(cajero)
        respuesta = client.post(
            reverse("web:locker_captura"),
            {"numero": 14, "nombre": nombre, "telefono": telefono, "accion": "rentar"},
        )
        assert respuesta.status_code == 400
        assert mensaje in respuesta.content.decode()
        assert not RentaLocker.objects.exists()

    def test_cobrar_no_exige_nombre_ni_telefono(self, client, cajero, turno):
        _rentar_hace(30, numero=6, operador=cajero)
        client.force_login(cajero)
        respuesta = client.post(
            reverse("web:locker_captura"), {"numero": 6, "accion": "cobrar"}
        )
        assert respuesta["Location"] == reverse("web:locker", args=[6])

    def test_rentar_uno_en_uso_sin_datos_abre_su_cobro(self, client, cajero):
        # Elegido un locker ocupado, «Rentar» lleva a su cobro aunque no se
        # hayan anotado nombre ni teléfono: no se va a entregar nada.
        sl.rentar(**CLIENTE, numero=4, operador=cajero)
        client.force_login(cajero)
        respuesta = client.post(
            reverse("web:locker_captura"), {"numero": 4, "accion": "rentar"}
        )
        assert respuesta["Location"] == reverse("web:locker", args=[4])

    def test_el_selector_sugiere_el_primer_libre(self, client, cajero, duena):
        sl.rentar(**CLIENTE, numero=1, operador=cajero)
        sl.cambiar_servicio(numero=2, activo=False, operador=duena)
        client.force_login(cajero)
        html = client.get(reverse("web:caja")).content.decode()
        assert '<select name="numero"' in html
        # Los 28 lockers existentes, con su situación, y el 3 ya elegido.
        assert html.count('<option value="') >= 28
        assert '<option value="3" selected>3 · Libre</option>' in html
        assert ">1 · En uso · Cliente</option>" in html
        assert ">2 · Fuera de servicio</option>" in html

    def test_el_detalle_renta_con_nombre(self, client, cajero):
        client.force_login(cajero)
        detalle = client.get(reverse("web:locker", args=[3])).content.decode()
        assert 'name="nombre"' in detalle
        assert 'name="telefono"' in detalle and 'name="referencia"' not in detalle
        client.post(reverse("web:locker_rentar", args=[3]), {"nombre": "Pedro"})
        assert not RentaLocker.objects.exists(), "Sin teléfono no se entrega"
        client.post(
            reverse("web:locker_rentar", args=[3]), {"nombre": "Pedro", "telefono": "5512345678"}
        )
        assert RentaLocker.objects.get(locker__numero=3).nombre == "Pedro"

    def test_el_nombre_no_va_a_la_bitacora(self, cajero, caplog):
        import logging

        with caplog.at_level(logging.INFO):
            sl.rentar(numero=6, telefono="5598765432", nombre="Valentina", referencia="XYZ987", operador=cajero)
        assert "Valentina" not in caplog.text
        assert "5598765432" not in caplog.text
        assert "XYZ987" not in caplog.text

    def test_el_nombre_se_escapa_en_la_caja(self, client, cajero):
        # La regla del dominio ya impide signos; aun así, la plantilla escapa.
        renta = sl.rentar(**CLIENTE, numero=1, operador=cajero)
        RentaLocker.objects.filter(pk=renta.pk).update(nombre="<b>x</b>")
        client.force_login(cajero)
        html = client.get(reverse("web:caja")).content.decode()
        assert "<b>x</b>" not in html
