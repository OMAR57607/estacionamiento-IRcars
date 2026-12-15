"""
Métricas y reportes: lo que no recorren `test_metricas` ni `test_reportes_pdf`.

Lo que se fija:

* La exportación a CSV del reporte, que no tenía ninguna prueba: una sola
  marca de orden de bytes al inicio (con `utf-8-sig` salía una por
  renglón), sus columnas, la salida de pensión distinguible de la cortesía,
  y que ningún texto llegue a la hoja de cálculo como fórmula.
* Los caminos de error de la pantalla de métricas y del reporte.
* La lista de clientes frecuentes truncada a uno se dice en singular, en la
  pantalla y en el PDF.
* Los parámetros del aviso de cliente frecuente se validan y una consulta
  sin placas no toca la base.
"""
import csv
import io
from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest
import reportlab.rl_config
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone

from apps.estacionamiento import (
    reportes_pdf,
    services_caja,
    services_metricas,
    services_pensiones,
)
from apps.estacionamiento.domain.exceptions import ErrorConfiguracion, ErrorDominio
from apps.estacionamiento.models import EstadoFolio, Folio, Tarifa, TipoVehiculo
from apps.estacionamiento.web import views

pytestmark = pytest.mark.django_db

CLAVE = "clave-de-prueba-1234"
BOM = "﻿"


@pytest.fixture
def tarifa():
    Tarifa.objects.update(activa=False)
    return Tarifa.objects.create(
        nombre="Prueba", tipo_vehiculo=TipoVehiculo.AUTOMOVIL,
        cuota_hora=Decimal("30.00"), minutos_cortesia=0, fraccion_minutos=1,
        vigente_desde=timezone.now() - timedelta(days=60),
    )


@pytest.fixture
def cajero(tarifa):
    return get_user_model().objects.create_user(username="cajero", password=CLAVE)


@pytest.fixture
def duena(tarifa):
    return get_user_model().objects.create_user(username="duena", password=CLAVE, is_staff=True)


@pytest.fixture
def admin(client, duena):
    client.force_login(duena)
    return client


def _ayer(hora: int) -> datetime:
    zona = timezone.get_current_timezone()
    fecha = timezone.localtime().date() - timedelta(days=1)
    return timezone.make_aware(datetime.combine(fecha, time(hora, 0)), zona)


def _folio(placa, *, tarifa, operador, hora=9, importe="30.00", pension=None):
    entrada = _ayer(hora)
    importe = Decimal(importe)
    return Folio.objects.create(
        placa=placa, tarifa=tarifa, estado=EstadoFolio.CERRADO,
        entrada_en=entrada, salida_en=entrada + timedelta(hours=1), minutos=60,
        importe=importe, pago_recibido=importe if importe else None,
        cambio=Decimal("0.00") if importe else None,
        tarifa_cuota_hora=tarifa.cuota_hora, pension=pension,
        operador_entrada=operador, operador_salida=operador,
    )


def _periodo() -> dict:
    hoy = timezone.localtime().date()
    return {"desde": (hoy - timedelta(days=7)).isoformat(), "hasta": hoy.isoformat()}


def _mensajes(respuesta) -> list[str]:
    return [str(m) for m in get_messages(respuesta.wsgi_request)]


def _csv(respuesta) -> tuple[str, list[list[str]]]:
    texto = respuesta.content.decode("utf-8")
    return texto, list(csv.reader(io.StringIO(texto.removeprefix(BOM))))


class TestExportacionCSV:
    def test_lleva_una_sola_marca_de_orden_de_bytes(self, admin, tarifa, cajero):
        for hora, placa in enumerate(["AAA111", "BBB222", "CCC333"], start=8):
            _folio(placa, tarifa=tarifa, operador=cajero, hora=hora)

        respuesta = admin.get(reverse("web:reportes"), {**_periodo(), "formato": "csv"})

        assert respuesta.status_code == 200
        assert respuesta.content.startswith(b"\xef\xbb\xbf")
        # Antes: tres al inicio y una pegada al folio de cada renglón.
        assert respuesta.content.count(b"\xef\xbb\xbf") == 1
        texto, filas = _csv(respuesta)
        assert BOM not in texto.removeprefix(BOM)
        assert filas[0][0] == "folio"

    def test_columnas_y_un_renglon_por_folio(self, admin, tarifa, cajero):
        folio = _folio("AAA111", tarifa=tarifa, operador=cajero)

        respuesta = admin.get(reverse("web:reportes"), {**_periodo(), "formato": "csv"})

        assert respuesta["Content-Type"] == "text/csv; charset=utf-8"
        assert respuesta["Content-Disposition"].startswith('attachment; filename="folios_')
        _, filas = _csv(respuesta)
        assert filas[0] == [
            "folio", "placa", "entrada", "salida", "minutos", "importe",
            "pago_recibido", "cambio", "cuota_hora_aplicada", "operador_salida",
            "turno", "pension",
        ]
        assert len(filas) == 2
        renglon = dict(zip(filas[0], filas[1], strict=True))
        assert renglon["folio"] == str(folio.uuid)
        assert renglon["placa"] == "AAA111"
        assert renglon["importe"] == "30.00"
        assert renglon["operador_salida"] == "cajero"
        assert renglon["entrada"] == timezone.localtime(folio.entrada_en).strftime("%d/%m/%Y %H:%M")
        assert renglon["pension"] == "no"

    def test_la_pension_se_distingue_de_la_cortesia(self, admin, tarifa, cajero):
        pension = services_pensiones.registrar_pension(
            placa="PEN001", tipo_vehiculo=TipoVehiculo.AUTOMOVIL,
            nombre_cliente="Sara", operador=cajero,
        )
        _folio("PEN001", tarifa=tarifa, operador=cajero, hora=9, importe="0", pension=pension)
        _folio("CORT01", tarifa=tarifa, operador=cajero, hora=10, importe="0")

        _, filas = _csv(admin.get(reverse("web:reportes"), {**_periodo(), "formato": "csv"}))

        por_placa = {f[1]: dict(zip(filas[0], f, strict=True)) for f in filas[1:]}
        assert por_placa["PEN001"]["pension"] == "sí"
        assert por_placa["CORT01"]["pension"] == "no"
        # Las dos valen cero y sin pago capturado: la columna es lo único que
        # las separa.
        for placa in ("PEN001", "CORT01"):
            assert por_placa[placa]["importe"] == "0.00"
            assert por_placa[placa]["pago_recibido"] == ""

    @pytest.mark.parametrize("usuario", ["-2+3", "+cmd", "@SUMA", "=HYPERLINK"])
    def test_un_operador_con_forma_de_formula_no_se_calcula(
        self, admin, tarifa, usuario
    ):
        operador = get_user_model().objects.create_user(username=usuario, password=CLAVE)
        _folio("AAA111", tarifa=tarifa, operador=operador)

        _, filas = _csv(admin.get(reverse("web:reportes"), {**_periodo(), "formato": "csv"}))

        assert dict(zip(filas[0], filas[1], strict=True))["operador_salida"] == "'" + usuario

    @pytest.mark.parametrize(
        "valor, esperado",
        [
            ("cajero", "cajero"),
            ("=1+1", "'=1+1"),
            ("\tTAB", "'\tTAB"),
            ("", ""),
            (Decimal("-5.00"), Decimal("-5.00")),
            (None, None),
        ],
    )
    def test_celda_csv(self, valor, esperado):
        assert views._celda_csv(valor) == esperado

    def test_el_cajero_no_exporta(self, client, cajero):
        client.force_login(cajero)
        respuesta = client.get(reverse("web:reportes"), {**_periodo(), "formato": "csv"})
        assert respuesta.status_code == 302


class TestPantallaDeReportes:
    def test_un_rango_invertido_dice_el_motivo(self, admin):
        hoy = timezone.localtime().date()
        respuesta = admin.get(
            reverse("web:reportes"),
            {"desde": hoy.isoformat(), "hasta": (hoy - timedelta(days=3)).isoformat()},
        )
        assert respuesta.status_code == 200
        assert "datos" not in respuesta.context
        assert "El rango está invertido" in respuesta.content.decode()

    def test_un_rango_invertido_no_exporta(self, admin):
        hoy = timezone.localtime().date()
        respuesta = admin.get(
            reverse("web:reportes"),
            {"desde": hoy.isoformat(), "hasta": (hoy - timedelta(days=3)).isoformat(),
             "formato": "csv"},
        )
        assert respuesta["Content-Type"].startswith("text/html")

    def test_un_error_del_servicio_se_muestra(self, admin, monkeypatch):
        def falla(desde, hasta):
            raise ErrorDominio("El rango de fechas está invertido.")

        monkeypatch.setattr(views.services_caja, "reporte_por_rango", falla)
        respuesta = admin.get(reverse("web:reportes"), _periodo())
        assert respuesta.status_code == 200
        assert "El rango de fechas está invertido." in _mensajes(respuesta)
        assert "datos" not in respuesta.context

    def test_lista_truncada_lo_avisa(self, admin, tarifa, cajero, monkeypatch):
        monkeypatch.setattr(views, "MAXIMO_FILAS", 2)
        for hora, placa in enumerate(["AAA111", "BBB222", "CCC333"], start=8):
            _folio(placa, tarifa=tarifa, operador=cajero, hora=hora)

        respuesta = admin.get(reverse("web:reportes"), _periodo())

        assert respuesta.context["total_folios"] == 3
        assert len(respuesta.context["folios"]) == 2
        assert respuesta.context["truncado"]
        assert "Se muestran los 2 más recientes de 3." in " ".join(
            respuesta.content.decode().split()
        )


class TestPantallaDeMetricas:
    def test_un_rango_invertido_no_calcula(self, admin):
        hoy = timezone.localtime().date()
        respuesta = admin.get(
            reverse("web:metricas"),
            {"desde": hoy.isoformat(), "hasta": (hoy - timedelta(days=3)).isoformat()},
        )
        assert respuesta.status_code == 200
        assert "metricas" not in respuesta.context
        assert "El rango está invertido" in respuesta.content.decode()

    def test_un_umbral_fuera_de_rango_no_calcula(self, admin):
        respuesta = admin.get(reverse("web:metricas"), {**_periodo(), "minimo_visitas": "1"})
        assert "metricas" not in respuesta.context
        assert respuesta.context["form"].errors["minimo_visitas"]

    def test_los_parametros_vacios_toman_el_valor_por_omision(self, admin):
        respuesta = admin.get(
            reverse("web:metricas"), {**_periodo(), "minimo_visitas": "", "top_clientes": ""}
        )
        datos = respuesta.context["form"].cleaned_data
        assert datos["minimo_visitas"] == services_metricas.MINIMO_VISITAS
        assert datos["top_clientes"] == services_metricas.TOP_CLIENTES
        # El enlace al PDF lleva los mismos parámetros con que se calculó.
        assert f"minimo_visitas={services_metricas.MINIMO_VISITAS}" in respuesta.context["parametros"]


class TestListaDeFrecuentesEnSingular:
    def _dos_frecuentes(self, tarifa, cajero):
        for hora, placa in enumerate(["VUELVE1", "VUELVE1", "VUELVE2", "VUELVE2"], start=8):
            _folio(placa, tarifa=tarifa, operador=cajero, hora=hora)

    def test_la_pantalla(self, admin, tarifa, cajero):
        self._dos_frecuentes(tarifa, cajero)

        contenido = " ".join(
            admin.get(reverse("web:metricas"), {**_periodo(), "top_clientes": 1})
            .content.decode().split()
        )

        assert "Se lista el de mayor frecuencia, de 2 en total." in contenido
        assert "Se listan los 1" not in contenido

    def test_la_pantalla_en_plural(self, admin, tarifa, cajero):
        for hora, placa in enumerate(
            ["VUELVE1", "VUELVE1", "VUELVE2", "VUELVE2", "VUELVE3", "VUELVE3"], start=8
        ):
            _folio(placa, tarifa=tarifa, operador=cajero, hora=hora)

        contenido = " ".join(
            admin.get(reverse("web:metricas"), {**_periodo(), "top_clientes": 2})
            .content.decode().split()
        )

        assert "Se listan los 2 de mayor frecuencia, de 3 en total." in contenido

    def test_el_pdf(self, tarifa, cajero, monkeypatch):
        monkeypatch.setattr(reportlab.rl_config, "pageCompression", 0)
        self._dos_frecuentes(tarifa, cajero)
        zona = timezone.get_current_timezone()
        hoy = timezone.localtime().date()
        desde = timezone.make_aware(datetime.combine(hoy - timedelta(days=7), time.min), zona)
        hasta = timezone.make_aware(datetime.combine(hoy, time.max), zona)

        pdf = reportes_pdf.construir_reporte(
            services_metricas.metricas_por_rango(desde, hasta, top_clientes=1),
            resumen=services_caja.reporte_por_rango(desde, hasta),
        )

        assert b"Se lista el de mayor frecuencia; hay 2 en total." in pdf
        assert b"Se listan los 1" not in pdf


class TestGraficoDeClientesSinDatos:
    def test_dice_que_no_hay_clientes_en_lugar_de_un_eje_vacio(self):
        dibujo = reportes_pdf.grafico_barras([])
        textos = [getattr(e, "text", "") for e in dibujo.contents]
        assert "Sin clientes con visitas repetidas" in textos


class TestServiciosCasosDeError:
    def test_la_lista_debe_tener_al_menos_uno(self, tarifa):
        zona = timezone.get_current_timezone()
        hoy = timezone.localtime().date()
        desde = timezone.make_aware(datetime.combine(hoy, time.min), zona)
        hasta = timezone.make_aware(datetime.combine(hoy, time.max), zona)
        with pytest.raises(ErrorConfiguracion, match="al menos 1"):
            services_metricas.clientes_frecuentes(desde, hasta, top=0)

    @pytest.mark.parametrize(
        "ajuste, aviso",
        [
            ({"IRCARS_FRECUENTE_DIAS": 0}, "IRCARS_FRECUENTE_DIAS"),
            ({"IRCARS_FRECUENTE_VISITAS": 1}, "IRCARS_FRECUENTE_VISITAS"),
        ],
    )
    def test_el_aviso_de_frecuente_valida_su_configuracion(self, settings, ajuste, aviso):
        for nombre, valor in ajuste.items():
            setattr(settings, nombre, valor)
        with pytest.raises(ErrorConfiguracion, match=aviso):
            services_metricas.placas_frecuentes(["ABC123"])

    @pytest.mark.parametrize("placas", [[], ["", None], set()])
    def test_sin_placas_no_consulta_la_base(self, placas, django_assert_num_queries):
        with django_assert_num_queries(0):
            assert services_metricas.placas_frecuentes(placas) == {}
