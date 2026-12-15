"""
Pruebas complementarias del borrado de movimientos.

`test_mantenimiento.py` cubre lo esencial: qué se borra, qué se conserva y
que un cajero no llega. Aquí se cierra lo que quedaba al aire:

* **Las barreras de la pantalla, una por una**: sin sesión, la contraseña de
  otro administrador, una contraseña vacía, métodos que no son GET ni POST.
* **Lo que la pantalla dice antes y después de borrar**: cada aviso
  condicional y el mensaje final, que es lo único que le queda al dueño
  para saber qué se llevó el borrado.
* **El respaldo con nombre automático** y el registro en la bitácora, que
  son la evidencia de que el borrado ocurrió y de quién lo hizo.
* **Todo o nada**: un fallo a medio borrado no deja la base a medias.
"""
import logging
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.db import DatabaseError
from django.urls import reverse
from django.utils import timezone

from apps.estacionamiento import (
    services,
    services_caja,
    services_lockers,
    services_mantenimiento,
)
from apps.estacionamiento.domain.exceptions import ErrorConfiguracion
from apps.estacionamiento.models import (
    AjusteCorte,
    Folio,
    Locker,
    Pension,
    RentaLocker,
    Tarifa,
    Turno,
)

pytestmark = pytest.mark.django_db

CLAVE = "clave-de-prueba-1234"
CLIENTE = {"nombre": "Cliente", "telefono": "5512345678"}


@pytest.fixture
def tarifa():
    return Tarifa.objects.create(
        nombre="General",
        cuota_hora=Decimal("30.00"),
        minutos_cortesia=15,
        fraccion_minutos=1,
        vigente_desde=timezone.now() - timedelta(days=30),
    )


@pytest.fixture
def duena():
    return get_user_model().objects.create_user(
        username="duena", password=CLAVE, is_staff=True
    )


@pytest.fixture
def cajero():
    return get_user_model().objects.create_user(username="cajero", password="otra-clave-5678")


@pytest.fixture
def con_movimientos(tarifa, duena):
    """Un turno abierto, un cobro cerrado y un vehículo todavía dentro."""
    turno = services_caja.abrir_turno(operador=duena, fondo_inicial=Decimal("500.00"))
    folio = services.registrar_entrada(
        placa="ABC-123", operador=duena, momento=timezone.now() - timedelta(hours=2)
    )
    services.registrar_salida(
        uuid_folio=folio.uuid, pago_recibido=Decimal("100.00"), operador=duena
    )
    services.registrar_entrada(placa="XYZ-987", operador=duena)
    return turno


@pytest.fixture
def con_ajuste(tarifa, duena, cajero):
    """Un turno ajeno ya cerrado, con una corrección de corte autorizada."""
    turno = services_caja.abrir_turno(operador=cajero, fondo_inicial=Decimal("100"))
    services_caja.cerrar_turno(turno_id=turno.pk, efectivo_declarado=Decimal("90"))
    services_caja.ajustar_corte(
        turno_id=turno.pk,
        efectivo_corregido=Decimal("100"),
        motivo="RECUENTO",
        justificacion="Se recontó el efectivo completo",
        autorizo=duena,
    )
    return turno


def _mensajes(respuesta) -> list[str]:
    return [str(m) for m in get_messages(respuesta.wsgi_request)]


def _borrar(client, **datos):
    return client.post(reverse("web:mantenimiento"), {"clave": CLAVE, **datos})


class TestBarrerasDeLaPantalla:
    def test_sin_sesion_manda_a_iniciarla(self, client, con_movimientos):
        respuesta = client.get(reverse("web:mantenimiento"))

        assert respuesta.status_code == 302
        assert respuesta["Location"].startswith(reverse("login"))

    def test_sin_sesion_un_envio_no_borra(self, client, con_movimientos):
        respuesta = _borrar(client)

        assert respuesta.status_code == 302
        assert Folio.objects.count() == 2

    def test_la_contrasena_de_otro_no_sirve(self, client, duena, cajero, con_movimientos):
        # La contraseña confirma a quien tiene la sesión abierta. La de otro
        # usuario, por válida que sea, no lo autoriza: el borrado quedaría
        # firmado por quien no lo decidió.
        client.force_login(duena)
        respuesta = client.post(reverse("web:mantenimiento"), {"clave": "otra-clave-5678"})

        assert respuesta.status_code == 200
        assert _mensajes(respuesta) == ["Contraseña incorrecta. No se borró nada."]
        assert Folio.objects.count() == 2
        assert Turno.objects.count() == 1

    def test_la_contrasena_vacia_no_borra(self, client, duena, con_movimientos):
        client.force_login(duena)
        respuesta = client.post(reverse("web:mantenimiento"), {"clave": ""})

        assert respuesta.status_code == 200
        assert _mensajes(respuesta) == ["Contraseña incorrecta. No se borró nada."]
        assert Folio.objects.count() == 2

    def test_tras_el_rechazo_sigue_mostrando_las_cifras(self, client, duena, con_movimientos):
        # Quien tecleó mal la contraseña vuelve a ver lo que se va a borrar,
        # no una pantalla vacía que lo obligue a empezar de nuevo.
        client.force_login(duena)
        respuesta = client.post(reverse("web:mantenimiento"), {"clave": "mal"})

        assert respuesta.context["resumen"]["folios"] == 2
        assert "Se va a borrar" in respuesta.content.decode()

    @pytest.mark.parametrize("metodo", ["put", "delete", "patch"])
    def test_otros_metodos_no_se_aceptan(self, client, duena, con_movimientos, metodo):
        client.force_login(duena)
        respuesta = getattr(client, metodo)(reverse("web:mantenimiento"))

        assert respuesta.status_code == 405
        assert Folio.objects.count() == 2

    def test_un_error_del_servicio_se_explica_y_no_borra(
        self, client, duena, con_movimientos, monkeypatch
    ):
        def falla(**_):
            raise ErrorConfiguracion("El borrado requiere un operador identificado.")

        monkeypatch.setattr(services_mantenimiento, "purgar_movimientos", falla)
        client.force_login(duena)
        respuesta = _borrar(client)

        assert respuesta.status_code == 200
        assert _mensajes(respuesta) == ["El borrado requiere un operador identificado."]
        assert Folio.objects.count() == 2


class TestLoQueLaPantallaAvisa:
    def test_con_la_base_vacia_no_hay_avisos(self, client, duena, tarifa):
        client.force_login(duena)
        contenido = client.get(reverse("web:mantenimiento")).content.decode()

        assert "todavía dentro" not in contenido
        assert "El turno abierto desaparecerá" not in contenido
        assert "quedarán sin pagar" not in contenido
        assert "Rentas de locker" not in contenido
        assert "Correcciones de corte" not in contenido

    def test_avisa_del_turno_abierto(self, client, duena, con_movimientos):
        client.force_login(duena)
        contenido = client.get(reverse("web:mantenimiento")).content.decode()

        assert "El turno abierto desaparecerá" in contenido

    def test_muestra_rentas_y_correcciones_cuando_las_hay(
        self, client, duena, con_movimientos, con_ajuste
    ):
        services_lockers.rentar(**CLIENTE, numero=3, operador=duena)
        client.force_login(duena)
        respuesta = client.get(reverse("web:mantenimiento"))
        contenido = respuesta.content.decode()

        assert "Rentas de locker" in contenido
        assert "Correcciones de corte" in contenido
        assert respuesta.context["resumen"]["rentas_locker"] == 1
        assert respuesta.context["resumen"]["ajustes"] == 1

    def test_la_casilla_del_historico_solo_aparece_si_hay_historico(
        self, client, duena, tarifa
    ):
        client.force_login(duena)
        url = reverse("web:mantenimiento")
        Tarifa.objects.filter(activa=False).delete()

        assert 'name="historico_precios"' not in client.get(url).content.decode()

        Tarifa.objects.create(nombre="Viejo", cuota_hora=Decimal("20.00"), activa=False)
        contenido = client.get(url).content.decode()
        assert 'name="historico_precios"' in contenido
        assert "Borrar también 1 precio(s) viejo(s)" in contenido


class TestMensajeFinal:
    def test_sin_extras_solo_cuenta_boletos_y_turnos(self, client, duena, con_movimientos):
        client.force_login(duena)
        respuesta = _borrar(client)

        assert respuesta.status_code == 302
        assert respuesta["Location"] == reverse("web:mantenimiento")
        assert _mensajes(respuesta) == [
            "Se borraron 2 registro(s) de boletos y 1 turno(s)."
            " La caja queda lista para operar."
        ]

    def test_enumera_todo_lo_demas_que_se_llevo(
        self, client, duena, con_movimientos, con_ajuste
    ):
        services_lockers.rentar(**CLIENTE, numero=3, operador=duena)
        Tarifa.objects.filter(activa=False).delete()
        Tarifa.objects.create(nombre="Viejo", cuota_hora=Decimal("20.00"), activa=False)
        Tarifa.objects.create(nombre="Más viejo", cuota_hora=Decimal("10.00"), activa=False)

        client.force_login(duena)
        respuesta = _borrar(client, historico_precios="1")

        assert _mensajes(respuesta) == [
            "Se borraron 2 registro(s) de boletos y 2 turno(s)."
            " También 1 renta(s) de locker, 1 corrección(es) de corte,"
            " 2 precio(s) del histórico."
            " La caja queda lista para operar."
        ]
        assert not RentaLocker.objects.exists()
        assert not AjusteCorte.objects.exists()
        assert not Tarifa.objects.filter(activa=False).exists()

    def test_sin_la_casilla_el_historico_se_queda(self, client, duena, con_movimientos):
        Tarifa.objects.create(nombre="Viejo", cuota_hora=Decimal("20.00"), activa=False)
        historicos = Tarifa.objects.filter(activa=False).count()

        client.force_login(duena)
        respuesta = _borrar(client)

        assert "precio(s) del histórico" not in _mensajes(respuesta)[0]
        assert Tarifa.objects.filter(activa=False).count() == historicos

    def test_tras_borrar_la_pantalla_queda_en_ceros(self, client, duena, con_movimientos):
        client.force_login(duena)
        respuesta = client.post(
            reverse("web:mantenimiento"), {"clave": CLAVE}, follow=True
        )

        resumen = respuesta.context["resumen"]
        assert resumen["folios"] == 0
        assert resumen["turnos"] == 0
        assert "El turno abierto desaparecerá" not in respuesta.content.decode()


class TestResumen:
    def test_cuenta_cada_rubro(self, duena, con_movimientos, con_ajuste):
        services_lockers.rentar(**CLIENTE, numero=5, operador=duena)
        Tarifa.objects.create(nombre="Viejo", cuota_hora=Decimal("20.00"), activa=False)

        resumen = services_mantenimiento.resumen_movimientos()

        assert resumen["folios"] == 2
        assert resumen["folios_abiertos"] == 1
        # El de la dueña sigue abierto; el del cajero ya se cerró.
        assert resumen["turnos"] == 2
        assert resumen["turnos_abiertos"] == 1
        assert resumen["rentas_locker"] == 1
        assert resumen["ajustes"] == 1
        assert resumen["pagos_pension"] == 0
        assert resumen["pensiones_pagadas"] == 0
        assert resumen["precios"] == Tarifa.objects.count()
        assert resumen["precios_historicos"] == Tarifa.objects.filter(activa=False).count()
        assert resumen["precios_historicos"] >= 1

    def test_con_la_base_vacia_todo_es_cero(self, tarifa):
        resumen = services_mantenimiento.resumen_movimientos()

        for rubro in (
            "folios",
            "folios_abiertos",
            "turnos",
            "turnos_abiertos",
            "rentas_locker",
            "pagos_pension",
            "ajustes",
            "pensiones_pagadas",
        ):
            assert resumen[rubro] == 0, rubro


class TestPurgaCasosLimite:
    def test_un_operador_sin_guardar_no_puede_borrar(self, con_movimientos):
        # Un usuario que no existe en la base no deja rastro en la bitácora:
        # el borrado quedaría sin dueño.
        fantasma = get_user_model()(username="fantasma")

        with pytest.raises(ErrorConfiguracion):
            services_mantenimiento.purgar_movimientos(operador=fantasma, respaldar=False)
        assert Folio.objects.count() == 2

    def test_con_la_base_vacia_no_falla(self, duena, tarifa):
        resultado = services_mantenimiento.purgar_movimientos(operador=duena, respaldar=False)

        assert resultado == {
            "folios_borrados": 0,
            "turnos_borrados": 0,
            "rentas_locker_borradas": 0,
            "pagos_pension_borrados": 0,
            "ajustes_borrados": 0,
            "pensiones_sin_pago": 0,
            "precios_borrados": 0,
            "respaldo": None,
        }

    def test_borrar_dos_veces_no_falla(self, duena, con_movimientos):
        services_mantenimiento.purgar_movimientos(operador=duena, respaldar=False)
        segunda = services_mantenimiento.purgar_movimientos(operador=duena, respaldar=False)

        assert segunda["folios_borrados"] == 0
        assert segunda["turnos_borrados"] == 0

    def test_un_fallo_a_medio_borrado_no_deja_la_base_a_medias(
        self, duena, con_movimientos, monkeypatch
    ):
        # Las vigencias se vacían después de borrar folios y turnos. Si eso
        # falla, lo ya borrado tiene que volver: una base con pagos de más o
        # turnos de menos es peor que no haber borrado nada.
        def falla(*_, **__):
            raise DatabaseError("se cayó la conexión")

        monkeypatch.setattr(Pension.objects, "filter", falla)

        with pytest.raises(DatabaseError):
            services_mantenimiento.purgar_movimientos(operador=duena, respaldar=False)

        assert Folio.objects.count() == 2
        assert Turno.objects.count() == 1

    def test_un_locker_rentado_vuelve_a_quedar_libre(self, duena, con_movimientos):
        # La ocupación se deduce de las rentas: sin ellas, el locker que se
        # usó en las pruebas se puede volver a entregar.
        services_lockers.rentar(**CLIENTE, numero=7, operador=duena)
        services_mantenimiento.purgar_movimientos(operador=duena, respaldar=False)

        services_caja.abrir_turno(operador=duena, fondo_inicial=Decimal("100"))
        renta = services_lockers.rentar(**CLIENTE, numero=7, operador=duena)
        assert renta.locker == Locker.objects.get(numero=7)

    def test_conserva_a_todos_los_operadores(self, duena, cajero, con_movimientos, con_ajuste):
        services_mantenimiento.purgar_movimientos(operador=duena, respaldar=False)

        assert set(get_user_model().objects.values_list("username", flat=True)) >= {
            "duena",
            "cajero",
        }

    def test_queda_en_la_bitacora_a_nombre_de_quien_borra(
        self, duena, con_movimientos, caplog
    ):
        with caplog.at_level(logging.WARNING, logger="apps.estacionamiento"):
            services_mantenimiento.purgar_movimientos(operador=duena, respaldar=False)

        registros = [r for r in caplog.records if "Movimientos borrados" in r.getMessage()]
        assert len(registros) == 1
        assert registros[0].levelno == logging.WARNING
        assert "operador=duena" in registros[0].getMessage()
        assert "folios=2" in registros[0].getMessage()
        assert "turnos=1" in registros[0].getMessage()


class TestRespaldoAutomatico:
    """
    El respaldo con nombre automático, que es el que usa la caja de
    escritorio: se escribe junto a la base, con fecha y hora en el nombre
    para que dos borrados no se pisen.
    """

    @pytest.fixture
    def base_en_tmp(self, monkeypatch, tmp_path):
        # El respaldo se escribe junto al archivo de la base. Se finge que la
        # base vive en un directorio temporal para no dejar copias sueltas en
        # el del proyecto.
        monkeypatch.setattr(
            services_mantenimiento,
            "settings",
            SimpleNamespace(DATABASES={"default": {"NAME": str(tmp_path / "base.sqlite3")}}),
        )
        return tmp_path

    @pytest.mark.django_db(transaction=True)
    def test_el_nombre_lleva_fecha_y_queda_junto_a_la_base(self, base_en_tmp, tarifa):
        from django.db import connection

        destino = services_mantenimiento.respaldar_base()
        if connection.vendor != "sqlite":
            assert destino is None
            return

        assert destino.parent == base_en_tmp
        assert destino.name.startswith("respaldo-antes-de-borrar-")
        assert destino.suffix == ".sqlite3"
        assert destino.exists()

    @pytest.mark.django_db(transaction=True)
    def test_la_purga_respalda_por_omision(self, base_en_tmp, duena, con_movimientos):
        import sqlite3

        from django.db import connection

        resultado = services_mantenimiento.purgar_movimientos(operador=duena)
        assert Folio.objects.count() == 0

        if connection.vendor != "sqlite":
            # En el servidor el respaldo es de la infraestructura.
            assert resultado["respaldo"] is None
            return

        respaldos = list(base_en_tmp.glob("respaldo-antes-de-borrar-*.sqlite3"))
        assert [str(r) for r in respaldos] == [resultado["respaldo"]]
        copia = sqlite3.connect(resultado["respaldo"])
        try:
            guardados = copia.execute("select count(*) from estacionamiento_folio").fetchone()[0]
        finally:
            copia.close()
        # La copia guarda lo de antes de borrar, no la base ya vacía.
        assert guardados == 2
