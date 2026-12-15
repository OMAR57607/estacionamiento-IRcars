"""
Pruebas complementarias del precio de los vehículos.

`test_tarifas.py` cubre el motor de cobro, `test_web_precio.py` el bloqueo con
contraseña y `test_tarifa_por_tipo.py` la separación entre automóvil y
motocicleta. Aquí se cierra lo que quedaba al aire, con tres defectos
corregidos:

* **La primera configuración desbloqueaba los demás precios.** Abrir el
  precio de un tipo sin configurar grababa el desbloqueo en la sesión, y el
  desbloqueo no distingue tipos: durante cinco minutos se podía cambiar el
  precio del automóvil sin contraseña.
* **El cambio no era atómico.** Se desactivaba el precio anterior y luego se
  creaba el nuevo, sin transacción: si lo segundo fallaba, ese tipo de
  vehículo se quedaba sin precio y la caseta no podía cobrarlo.
* **El cambio no dejaba rastro en la bitácora**, siendo el parámetro más
  sensible del sistema. Los precios de locker y de pensión sí lo dejaban.
"""
import logging
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.db import DatabaseError
from django.urls import reverse
from django.utils import timezone

from apps.estacionamiento import services
from apps.estacionamiento.domain.exceptions import ErrorConfiguracion
from apps.estacionamiento.domain.tarifas import ParametrosTarifa
from apps.estacionamiento.models import Tarifa, TipoVehiculo
from apps.estacionamiento.web import views

pytestmark = pytest.mark.django_db

CLAVE = "clave-de-prueba-1234"
CAMBIAR = reverse("web:tarifa_cambiar")
CONSULTA = reverse("web:tarifa")

AUTO = TipoVehiculo.AUTOMOVIL
MOTO = TipoVehiculo.MOTOCICLETA

DATOS = {
    "accion": "guardar",
    "cuota_hora": "35.00",
    "minutos_cortesia": "10",
    "minutos_tolerancia": "0",
    "fraccion_minutos": "1",
    "cobro_minimo": "0.00",
    "tope_diario": "200.00",
}


@pytest.fixture
def vigente():
    """Un único precio de automóvil activo, con valores reconocibles."""
    Tarifa.objects.filter(tipo_vehiculo=AUTO).update(activa=False)
    return Tarifa.objects.create(
        nombre="Precio de prueba",
        cuota_hora=Decimal("42.00"),
        minutos_cortesia=20,
        fraccion_minutos=15,
        cobro_minimo=Decimal("12.00"),
        tope_diario=Decimal("180.00"),
        activa=True,
        vigente_desde=timezone.now() - timedelta(days=30),
    )


@pytest.fixture
def sin_precio_de_moto():
    Tarifa.objects.filter(tipo_vehiculo=MOTO).update(activa=False)


@pytest.fixture
def administrativo():
    return get_user_model().objects.create_user(username="dueno", password=CLAVE, is_staff=True)


@pytest.fixture
def sesion(client, administrativo):
    client.force_login(administrativo)
    return client


def _mensajes(respuesta) -> list[str]:
    return [str(m) for m in get_messages(respuesta.wsgi_request)]


def _activo(tipo=AUTO) -> Tarifa:
    return Tarifa.objects.get(tipo_vehiculo=tipo, activa=True)


def _desbloquear(client, clave=CLAVE):
    return client.post(CAMBIAR, {"accion": "desbloquear", "clave": clave})


class TestLaPrimeraConfiguracionNoDesbloqueaLasDemas:
    """Defecto corregido: la excepción sin contraseña es solo de su tipo."""

    def test_abrir_la_moto_sin_precio_no_abre_el_auto(
        self, sesion, vigente, sin_precio_de_moto
    ):
        sesion.get(f"{CAMBIAR}?tipo={MOTO}")
        respuesta = sesion.post(f"{CAMBIAR}?tipo={AUTO}", DATOS)

        assert respuesta.status_code == 200
        assert "form_clave" in respuesta.context, "Debe seguir pidiendo la contraseña"
        assert _activo().pk == vigente.pk
        assert _activo().cuota_hora == Decimal("42.00")

    def test_no_queda_desbloqueo_grabado_en_la_sesion(
        self, sesion, vigente, sin_precio_de_moto
    ):
        sesion.get(f"{CAMBIAR}?tipo={MOTO}")

        assert views.CLAVE_DESBLOQUEO not in sesion.session

    def test_la_moto_sin_precio_se_configura_sin_contrasena(
        self, sesion, vigente, sin_precio_de_moto
    ):
        respuesta = sesion.post(f"{CAMBIAR}?tipo={MOTO}", DATOS)

        assert respuesta.status_code == 302
        moto = _activo(MOTO)
        assert moto.cuota_hora == Decimal("35.00")
        # Y el automóvil no se tocó.
        assert _activo().pk == vigente.pk


class TestCambioAtomico:
    """Defecto corregido: un fallo al crear no deja el tipo sin precio."""

    def test_si_falla_la_creacion_el_anterior_sigue_vigente(self, vigente, monkeypatch):
        def falla(**_):
            raise DatabaseError("se cayó la conexión")

        monkeypatch.setattr(Tarifa.objects, "create", falla)

        with pytest.raises(DatabaseError):
            services.cambiar_precio(
                parametros=ParametrosTarifa(cuota_hora=Decimal("50.00")), tipo_vehiculo=AUTO
            )

        assert _activo().pk == vigente.pk
        # La caseta sigue pudiendo cobrar.
        assert services.obtener_tarifa_vigente().pk == vigente.pk

    def test_el_cambio_deja_un_solo_precio_activo_por_tipo(self, vigente):
        moto_antes = _activo(MOTO)

        nueva = services.cambiar_precio(
            parametros=ParametrosTarifa(cuota_hora=Decimal("50.00")), tipo_vehiculo=AUTO
        )

        assert Tarifa.objects.filter(tipo_vehiculo=AUTO, activa=True).count() == 1
        assert _activo().pk == nueva.pk
        assert _activo(MOTO).pk == moto_antes.pk
        vigente.refresh_from_db()
        assert vigente.activa is False


class TestBitacoraDelCambio:
    """Defecto corregido: el cambio queda atribuido a quien lo hizo."""

    def test_el_servicio_registra_quien_y_que(self, administrativo, vigente, caplog):
        with caplog.at_level(logging.WARNING, logger="apps.estacionamiento"):
            nueva = services.cambiar_precio(
                parametros=ParametrosTarifa(
                    cuota_hora=Decimal("50.00"),
                    minutos_cortesia=10,
                    tope_diario=Decimal("300.00"),
                ),
                tipo_vehiculo=AUTO,
                operador=administrativo,
            )

        registros = [r for r in caplog.records if "Precio cambiado" in r.getMessage()]
        assert len(registros) == 1
        mensaje = registros[0].getMessage()
        assert registros[0].levelno == logging.WARNING
        assert f"tarifa={nueva.pk}" in mensaje
        assert "tipo=AUTO" in mensaje
        assert "hora=50.00" in mensaje
        assert "cortesia=10" in mensaje
        assert "tope=300.00" in mensaje
        assert "operador=dueno" in mensaje

    def test_sin_operador_queda_como_sistema(self, vigente, caplog):
        with caplog.at_level(logging.WARNING, logger="apps.estacionamiento"):
            services.cambiar_precio(parametros=ParametrosTarifa(cuota_hora=Decimal("1")))

        assert "operador=sistema" in caplog.text

    def test_la_pantalla_lo_registra_a_nombre_de_la_sesion(self, sesion, vigente, caplog):
        _desbloquear(sesion)
        with caplog.at_level(logging.WARNING, logger="apps.estacionamiento"):
            sesion.post(CAMBIAR, DATOS)

        assert "Precio cambiado" in caplog.text
        assert "operador=dueno" in caplog.text


class TestDesbloqueo:
    def test_una_marca_corrupta_en_la_sesion_no_desbloquea(self, sesion, vigente):
        sesion_django = sesion.session
        sesion_django[views.CLAVE_DESBLOQUEO] = "no-es-una-fecha"
        sesion_django.save()

        respuesta = sesion.post(CAMBIAR, DATOS)

        assert "form_clave" in respuesta.context
        assert _activo().pk == vigente.pk

    def test_la_contrasena_incorrecta_lo_dice(self, sesion, vigente):
        respuesta = _desbloquear(sesion, clave="no-es")

        assert _mensajes(respuesta) == ["Contraseña incorrecta. El precio sigue bloqueado."]
        assert "form_clave" in respuesta.context

    def test_la_contrasena_vacia_no_desbloquea(self, sesion, vigente):
        respuesta = _desbloquear(sesion, clave="")

        assert "form_clave" in respuesta.context
        assert views.CLAVE_DESBLOQUEO not in sesion.session

    def test_desbloqueado_sin_accion_muestra_el_formulario_sin_guardar(self, sesion, vigente):
        _desbloquear(sesion)
        respuesta = sesion.post(CAMBIAR, {"cuota_hora": "1.00"})

        assert respuesta.status_code == 200
        assert respuesta.context["form"].initial["cuota_hora"] == Decimal("42.00")
        assert _activo().pk == vigente.pk

    def test_sin_sesion_ambas_pantallas_mandan_al_acceso(self, client, vigente):
        for url in (CONSULTA, CAMBIAR):
            respuesta = client.get(url)
            assert respuesta.status_code == 302
            assert respuesta["Location"].startswith(reverse("login"))

    @pytest.mark.parametrize("metodo", ["put", "delete", "patch"])
    def test_otros_metodos_no_se_aceptan(self, sesion, vigente, metodo):
        assert getattr(sesion, metodo)(CAMBIAR).status_code == 405


class TestGuardar:
    def test_el_mensaje_dice_el_precio_y_el_tipo(self, sesion, vigente):
        _desbloquear(sesion)
        respuesta = sesion.post(CAMBIAR, {**DATOS, "cuota_hora": "1234.50"})

        assert respuesta.status_code == 302
        assert respuesta["Location"] == CONSULTA
        assert _mensajes(respuesta)[-1] == (
            "El precio de automóvil quedó en $1,234.50 por hora y ya está en "
            "vigencia. El anterior se conserva en el histórico: los boletos ya "
            "cobrados mantienen el precio con que se calcularon."
        )

    def test_guarda_todos_los_parametros(self, sesion, vigente):
        _desbloquear(sesion)
        sesion.post(
            CAMBIAR,
            {
                **DATOS,
                "minutos_tolerancia": "15",
                "fraccion_minutos": "5",
                "cobro_minimo": "8.00",
            },
        )

        nueva = _activo()
        assert nueva.cuota_hora == Decimal("35.00")
        assert nueva.minutos_cortesia == 10
        assert nueva.minutos_tolerancia == 15
        assert nueva.fraccion_minutos == 5
        assert nueva.cobro_minimo == Decimal("8.00")
        assert nueva.tope_diario == Decimal("200.00")
        assert nueva.vigente_desde <= timezone.now()

    def test_sin_maximo_por_dia_se_guarda_vacio(self, sesion, vigente):
        _desbloquear(sesion)
        sesion.post(CAMBIAR, {**DATOS, "tope_diario": ""})

        assert _activo().tope_diario is None

    @pytest.mark.parametrize(
        "campo, valor",
        [
            ("cuota_hora", "-1"),
            ("minutos_cortesia", "-5"),
            ("minutos_tolerancia", "60"),
            ("fraccion_minutos", "0"),
            ("fraccion_minutos", "61"),
            ("cobro_minimo", "-0.01"),
            ("tope_diario", "-10"),
            ("cuota_hora", "abc"),
        ],
    )
    def test_un_valor_fuera_de_rango_no_se_guarda(self, sesion, vigente, campo, valor):
        _desbloquear(sesion)
        respuesta = sesion.post(CAMBIAR, {**DATOS, campo: valor})

        assert respuesta.status_code == 200
        assert _mensajes(respuesta)[-1] == "Revise los datos del precio."
        assert respuesta.context["form"].errors.get(campo)
        assert _activo().pk == vigente.pk

    def test_el_dominio_tiene_la_ultima_palabra(self, sesion, vigente, monkeypatch):
        # El formulario ya acota los rangos, pero la regla que manda es la del
        # motor de cobro. Si algún día divergen, lo que el motor rechace no
        # debe quedar vigente.
        def rechaza(**_):
            raise ErrorConfiguracion("La fracción de cobro no puede exceder 60 minutos.")

        monkeypatch.setattr(views, "ParametrosTarifa", rechaza)
        _desbloquear(sesion)
        respuesta = sesion.post(CAMBIAR, DATOS)

        assert respuesta.status_code == 200
        assert _mensajes(respuesta)[-1] == "La fracción de cobro no puede exceder 60 minutos."
        assert _activo().pk == vigente.pk

    def test_tras_un_error_el_desbloqueo_sigue_vigente(self, sesion, vigente):
        # Corregir un dato mal tecleado no debe obligar a teclear otra vez la
        # contraseña: el desbloqueo solo se consume al guardar.
        _desbloquear(sesion)
        sesion.post(CAMBIAR, {**DATOS, "cuota_hora": "-1"})

        respuesta = sesion.post(CAMBIAR, DATOS)
        assert respuesta.status_code == 302
        assert _activo().cuota_hora == Decimal("35.00")


class TestTipoPedido:
    def test_un_tipo_inventado_se_trata_como_automovil(self, sesion, vigente):
        respuesta = sesion.get(f"{CAMBIAR}?tipo=CAMION")

        assert respuesta.context["tipo"] == AUTO
        assert respuesta.context["tipo_etiqueta"] == "Automóvil"

    def test_la_moto_se_anuncia_como_moto(self, sesion, vigente):
        respuesta = sesion.get(f"{CAMBIAR}?tipo={MOTO}")

        assert respuesta.context["tipo"] == MOTO
        assert respuesta.context["tipo_etiqueta"] == TipoVehiculo(MOTO).label

    def test_el_tipo_tambien_llega_en_el_formulario(self, sesion, vigente):
        # Sin `?tipo=` en la dirección, el campo oculto del formulario manda.
        moto_antes = _activo(MOTO)
        _desbloquear(sesion)
        sesion.post(CAMBIAR, {**DATOS, "tipo": MOTO})

        assert _activo(MOTO).pk != moto_antes.pk
        assert _activo(MOTO).cuota_hora == Decimal("35.00")
        assert _activo().pk == vigente.pk


class TestConsulta:
    def test_sin_precio_de_auto_no_falla_y_lo_muestra_vacio(self, sesion):
        Tarifa.objects.filter(tipo_vehiculo=AUTO).update(activa=False)
        respuesta = sesion.get(CONSULTA)

        assert respuesta.status_code == 200
        auto = next(p for p in respuesta.context["precios"] if p["tipo"] == AUTO)
        assert auto["vigente"] is None
        assert auto["ejemplos"] == []
        assert auto["reglas"] == []

    def test_muestra_un_cuadro_por_tipo_con_sus_ejemplos(self, sesion, vigente):
        precios = sesion.get(CONSULTA).context["precios"]

        assert [p["tipo"] for p in precios] == list(TipoVehiculo.values)
        for precio in precios:
            assert len(precio["ejemplos"]) == len(views.EJEMPLOS_PERMANENCIA)
            assert precio["reglas"]

    def test_los_ejemplos_salen_del_motor_de_cobro(self, sesion, vigente):
        precios = sesion.get(CONSULTA).context["precios"]
        auto = next(p for p in precios if p["tipo"] == AUTO)
        una_hora = next(e for e in auto["ejemplos"] if e["etiqueta"] == "1 hora")

        assert una_hora["importe"] == Decimal("42.00")

    def test_incluye_el_precio_de_los_lockers(self, sesion, vigente):
        contexto = sesion.get(CONSULTA).context

        assert contexto["tarifa_locker"] is not None
        assert contexto["reglas_locker"]
        assert len(contexto["ejemplos_locker"]) == len(views.EJEMPLOS_PERMANENCIA)

    def test_el_historico_va_del_mas_reciente_al_mas_viejo(self, sesion, vigente):
        _desbloquear(sesion)
        sesion.post(CAMBIAR, DATOS)

        historico = list(sesion.get(CONSULTA).context["tarifas"])
        fechas = [t.vigente_desde for t in historico]
        assert fechas == sorted(fechas, reverse=True)
        assert historico[0] == _activo()

    def test_el_historico_se_limita_a_cincuenta(self, sesion, vigente):
        ahora = timezone.now()
        Tarifa.objects.bulk_create(
            Tarifa(
                nombre=f"Viejo {n}",
                cuota_hora=Decimal("10.00"),
                activa=False,
                vigente_desde=ahora - timedelta(days=100 + n),
            )
            for n in range(60)
        )

        assert len(sesion.get(CONSULTA).context["tarifas"]) == 50


class TestValidacionDelDominio:
    """Las tres validaciones del motor que no tenían prueba propia."""

    def test_rechaza_cortesia_negativa(self):
        with pytest.raises(ErrorConfiguracion, match="cortesía no pueden ser negativos"):
            ParametrosTarifa(cuota_hora=Decimal("30"), minutos_cortesia=-1)

    def test_rechaza_cobro_minimo_negativo(self):
        with pytest.raises(ErrorConfiguracion, match="cobro mínimo no puede ser negativo"):
            ParametrosTarifa(cuota_hora=Decimal("30"), cobro_minimo=Decimal("-0.01"))

    def test_rechaza_tope_diario_negativo(self):
        with pytest.raises(ErrorConfiguracion, match="tope diario no puede ser negativo"):
            ParametrosTarifa(cuota_hora=Decimal("30"), tope_diario=Decimal("-1"))

    def test_el_tope_en_cero_es_valido(self):
        # Cero no es «sin tope»: es un tope de cero. Se acepta porque es una
        # captura posible (estacionamiento gratuito por un día de promoción).
        assert ParametrosTarifa(cuota_hora=Decimal("30"), tope_diario=Decimal("0")).tope_diario == 0
