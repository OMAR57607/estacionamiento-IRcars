"""
Caja, turno y corte: lo que no recorren las demás pruebas de la caja.

Lo que se fija:

* Cancelar un boleto desde la caja, que no tenía ninguna prueba: la pantalla
  de confirmación (un enlace a un boleto inexistente terminaba en error
  500), el envío con motivo, sin motivo y sobre un boleto ya cobrado.
* Abrir turno desde la pantalla, que tampoco la tenía: fondo válido,
  inválido y un segundo turno.
* Los caminos de error del cierre propio, del cierre de un turno ajeno, del
  comprobante del corte y de sus dos correcciones administrativas.
* Que la caja siga dibujándose si falla una pieza accesoria: el resumen de
  lockers o el código QR del boleto.
"""
import uuid as uuidlib
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.db import DatabaseError
from django.urls import reverse
from django.utils import timezone

from apps.estacionamiento import services, services_caja, services_pensiones
from apps.estacionamiento.domain.exceptions import (
    AjusteNoAplicable,
    ErrorConfiguracion,
    ErrorDominio,
    FolioNoEncontrado,
    FolioYaCerrado,
    VehiculoYaDentro,
)
from apps.estacionamiento.models import (
    Cajon,
    EstadoFolio,
    EstadoTurno,
    MotivoAjuste,
    Pension,
    Tarifa,
    TipoCajon,
    TipoVehiculo,
    Turno,
)
from apps.estacionamiento.web import views

pytestmark = pytest.mark.django_db

CLAVE = "clave-de-prueba-1234"
JUSTIFICACION = "Se localizó un cobro de $140 que no se había registrado."


@pytest.fixture(autouse=True)
def tarifa():
    Tarifa.objects.filter(tipo_vehiculo=TipoVehiculo.AUTOMOVIL).update(activa=False)
    return Tarifa.objects.create(
        nombre="Auto", tipo_vehiculo=TipoVehiculo.AUTOMOVIL,
        cuota_hora=Decimal("30.00"), minutos_cortesia=0, fraccion_minutos=1,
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
    return services_caja.abrir_turno(operador=cajero, fondo_inicial=Decimal("200.00"))


def _dentro(placa="ABC123", minutos=90, operador=None):
    return services.registrar_entrada(
        placa=placa, operador=operador, momento=timezone.now() - timedelta(minutes=minutos)
    )


def _mensajes(respuesta) -> list[str]:
    return [str(m) for m in get_messages(respuesta.wsgi_request)]


def _turno_cerrado(operador, *, faltante=Decimal("140.00")) -> Turno:
    """Un turno con un cobro de $60, cerrado declarando de menos."""
    abierto = services_caja.abrir_turno(operador=operador, fondo_inicial=Decimal("500.00"))
    folio = _dentro(minutos=120, operador=operador)
    services.registrar_salida(uuid_folio=folio.uuid, pago_recibido=None, operador=operador)
    esperado = services_caja.calcular_resumen(abierto).efectivo_esperado
    cerrado, _ = services_caja.cerrar_turno(
        turno_id=abierto.pk, efectivo_declarado=esperado - faltante
    )
    return cerrado


# --- Cancelación de boletos --------------------------------------------------


class TestPantallaDeCancelacion:
    def _url(self, folio_uuid):
        return reverse("web:cancelar", args=[folio_uuid])

    def test_muestra_el_boleto_abierto(self, sesion):
        folio = _dentro()
        respuesta = sesion.get(self._url(folio.uuid))
        assert respuesta.status_code == 200
        assert "ABC123" in respuesta.content.decode()

    def test_un_boleto_que_no_existe_vuelve_a_la_caja(self, sesion):
        # Antes terminaba en un error 500.
        uuid = uuidlib.uuid4()
        respuesta = sesion.get(self._url(uuid))
        assert respuesta["Location"] == reverse("web:caja")
        assert f"No existe el boleto {uuid}." in _mensajes(respuesta)

    def test_un_boleto_cobrado_no_ofrece_cancelarlo(self, sesion, cajero, turno):
        folio = _dentro(operador=cajero)
        services.registrar_salida(uuid_folio=folio.uuid, pago_recibido=None, operador=cajero)
        respuesta = sesion.get(self._url(folio.uuid))
        assert respuesta["Location"] == reverse("web:caja")
        assert any("ya está cerrado y liquidado" in m for m in _mensajes(respuesta))

    def test_un_boleto_cancelado_tampoco(self, sesion, cajero):
        folio = _dentro()
        services.cancelar_folio(uuid_folio=folio.uuid, motivo="Placa mal tecleada", operador=cajero)
        respuesta = sesion.get(self._url(folio.uuid))
        assert respuesta["Location"] == reverse("web:caja")
        assert any("ya está cancelado" in m for m in _mensajes(respuesta))

    def test_solo_se_consulta(self, sesion):
        folio = _dentro()
        assert sesion.post(self._url(folio.uuid), {}).status_code == 405

    def test_exige_sesion(self, client):
        folio = _dentro()
        assert client.get(self._url(folio.uuid)).status_code == 302


class TestCancelacionDesdeLaCaja:
    def _cancelar(self, sesion, folio_uuid, motivo="Placa mal tecleada"):
        return sesion.post(
            reverse("web:caja"),
            {"accion": "cancelar", "folio": str(folio_uuid), "motivo": motivo},
        )

    def test_cancela_con_motivo(self, sesion, cajero):
        folio = _dentro()
        respuesta = self._cancelar(sesion, folio.uuid)
        assert respuesta["Location"] == reverse("web:caja")
        assert "Boleto de ABC123 cancelado." in _mensajes(respuesta)
        folio.refresh_from_db()
        assert folio.estado == EstadoFolio.CANCELADO
        assert "Placa mal tecleada" in folio.observaciones
        assert folio.operador_salida == cajero

    def test_sin_motivo_no_cancela(self, sesion):
        folio = _dentro()
        respuesta = self._cancelar(sesion, folio.uuid, motivo="")
        assert "La cancelación requiere un motivo documentado." in _mensajes(respuesta)
        folio.refresh_from_db()
        assert folio.estado == EstadoFolio.ABIERTO

    def test_un_boleto_cobrado_no_se_cancela(self, sesion, cajero, turno):
        folio = _dentro(operador=cajero)
        services.registrar_salida(uuid_folio=folio.uuid, pago_recibido=None, operador=cajero)
        respuesta = self._cancelar(sesion, folio.uuid)
        assert respuesta.status_code == 200
        assert any("Solo se cancelan boletos abiertos" in m for m in _mensajes(respuesta))
        folio.refresh_from_db()
        assert folio.estado == EstadoFolio.CERRADO

    def test_un_boleto_inexistente_se_avisa(self, sesion):
        uuid = uuidlib.uuid4()
        respuesta = self._cancelar(sesion, uuid)
        assert respuesta.status_code == 200
        assert f"No existe el boleto {uuid}." in _mensajes(respuesta)


# --- Captura de la caja -------------------------------------------------------


class TestCaja:
    def test_una_accion_desconocida_se_avisa(self, sesion):
        respuesta = sesion.post(reverse("web:caja"), {"accion": "borrar", "placa": "ABC123"})
        assert respuesta.status_code == 200
        assert "Acción no reconocida." in _mensajes(respuesta)

    def test_cotizar_sin_placa_responde_400(self, sesion):
        respuesta = sesion.post(reverse("web:caja"), {"accion": "cotizar", "placa": ""})
        assert respuesta.status_code == 400

    def test_un_pago_que_no_es_cantidad_no_cobra(self, sesion, turno):
        folio = _dentro()
        respuesta = sesion.post(
            reverse("web:caja"),
            {"accion": "cobrar", "folio": str(folio.uuid), "pago_recibido": "cien"},
        )
        assert respuesta["Location"] == reverse("web:caja")
        assert "El pago capturado no es una cantidad válida." in _mensajes(respuesta)
        folio.refresh_from_db()
        assert folio.estado == EstadoFolio.ABIERTO

    def test_si_el_resumen_de_lockers_falla_la_caja_se_dibuja(self, sesion, monkeypatch):
        def falla():
            raise DatabaseError("sin conexión")

        monkeypatch.setattr(views.services_lockers, "para_caja", falla)
        respuesta = sesion.get(reverse("web:caja"))
        assert respuesta.status_code == 200
        assert 'name="placa"' in respuesta.content.decode()

    def test_si_el_vehiculo_sale_mientras_se_registra_su_entrada(self, sesion, monkeypatch):
        # Carrera: la entrada choca con un boleto abierto que, al buscarlo para
        # ofrecer su cobro, ya se cobró en otra caja. Se informa el error.
        def ya_dentro(**kwargs):
            raise VehiculoYaDentro("ABC123 ya está dentro.")

        monkeypatch.setattr(views.services, "registrar_entrada", ya_dentro)
        monkeypatch.setattr(views.services, "buscar_folio_abierto_por_placa", lambda placa: None)
        respuesta = sesion.post(reverse("web:caja"), {"accion": "entrada", "placa": "ABC123"})
        assert respuesta.status_code == 200
        assert "ABC123 ya está dentro." in _mensajes(respuesta)

    def test_sin_qr_el_boleto_se_muestra_igual(self, sesion, monkeypatch):
        from apps.boletos import qr

        def sin_qr(*args, **kwargs):
            raise qr.QRNoDisponible("sin segno")

        monkeypatch.setattr(qr, "svg_qr", sin_qr)
        folio = _dentro()
        respuesta = sesion.get(reverse("web:boleto", args=[folio.uuid]))
        assert respuesta.status_code == 200
        assert respuesta.context["qr"] is None
        assert "ABC123" in respuesta.content.decode()


# --- Turno --------------------------------------------------------------------


class TestAbrirTurno:
    def test_abre_con_el_fondo_capturado(self, sesion, cajero):
        respuesta = sesion.post(reverse("web:turno"), {"accion": "abrir", "fondo_inicial": "350.50"})
        assert respuesta["Location"] == reverse("web:turno")
        turno = Turno.objects.get(operador=cajero)
        assert turno.estado == EstadoTurno.ABIERTO
        assert turno.fondo_inicial == Decimal("350.50")
        assert f"Turno {turno.pk} abierto con fondo de $350.50. Ya puede cobrar salidas." in (
            _mensajes(respuesta)
        )

    @pytest.mark.parametrize("fondo", ["-1", "abc", ""])
    def test_un_fondo_invalido_no_abre(self, sesion, cajero, fondo):
        respuesta = sesion.post(reverse("web:turno"), {"accion": "abrir", "fondo_inicial": fondo})
        assert respuesta.status_code == 200
        assert "Capture un fondo inicial válido." in _mensajes(respuesta)
        assert not Turno.objects.filter(operador=cajero).exists()

    def test_un_segundo_turno_no_se_abre(self, sesion, cajero, turno):
        respuesta = sesion.post(reverse("web:turno"), {"accion": "abrir", "fondo_inicial": "100"})
        assert respuesta.status_code == 200
        assert _mensajes(respuesta)
        assert Turno.objects.filter(operador=cajero).count() == 1


class TestCierrePropio:
    def test_cerrar_sin_turno_lo_dice(self, sesion):
        respuesta = sesion.post(
            reverse("web:turno"), {"accion": "cerrar", "efectivo_declarado": "100"}
        )
        assert respuesta["Location"] == reverse("web:turno")
        assert "No tiene un turno abierto que cortar." in _mensajes(respuesta)

    def test_una_cifra_invalida_vuelve_con_el_error(self, sesion, turno):
        respuesta = sesion.post(
            reverse("web:turno"), {"accion": "cerrar", "efectivo_declarado": "mucho"}
        )
        assert respuesta.status_code == 200
        assert "Capture el efectivo contado." in _mensajes(respuesta)
        assert respuesta.context["form_cerrar"].errors
        turno.refresh_from_db()
        assert turno.estado == EstadoTurno.ABIERTO

    def test_confirmar_sin_turno_lo_dice(self, sesion):
        respuesta = sesion.post(
            reverse("web:turno"),
            {"accion": "confirmar", "turno": "999", "efectivo_declarado": "100"},
        )
        assert respuesta["Location"] == reverse("web:turno")
        assert "No tiene un turno abierto que cortar." in _mensajes(respuesta)

    def test_un_error_del_servicio_al_confirmar_se_avisa(self, sesion, turno, monkeypatch):
        def falla(**kwargs):
            raise ErrorDominio("No se pudo cerrar el turno.")

        monkeypatch.setattr(views.services_caja, "cerrar_turno", falla)
        respuesta = sesion.post(
            reverse("web:turno"),
            {"accion": "confirmar", "turno": str(turno.pk), "efectivo_declarado": "200"},
        )
        assert respuesta["Location"] == reverse("web:turno")
        assert "No se pudo cerrar el turno." in _mensajes(respuesta)


class TestCierreDeTurnoAjeno:
    def _url(self, turno_id):
        return reverse("web:cerrar_turno_de_otro", args=[turno_id])

    def test_un_turno_que_no_existe(self, admin):
        respuesta = admin.get(self._url(999))
        assert respuesta["Location"] == reverse("web:turno")
        assert "No existe el turno 999." in _mensajes(respuesta)

    def test_corregir_vuelve_a_capturar_con_lo_escrito(self, admin, turno):
        respuesta = admin.post(
            self._url(turno.pk),
            {"accion": "corregir", "efectivo_declarado": "180", "motivo": "Se fue sin cortar"},
        )
        assert respuesta.status_code == 200
        assert respuesta.context["paso"] == "capturar"
        assert respuesta.context["form"].data["efectivo_declarado"] == "180"

    def test_un_error_del_servicio_se_avisa(self, admin, turno, monkeypatch):
        def falla(**kwargs):
            raise ErrorDominio("El turno cambió.")

        monkeypatch.setattr(views.services_caja, "cerrar_turno", falla)
        respuesta = admin.post(
            self._url(turno.pk),
            {
                "accion": "confirmar", "efectivo_declarado": "200",
                "motivo": "Se fue sin cortar y no contesta", "clave": CLAVE,
            },
        )
        assert respuesta["Location"] == reverse("web:turno")
        assert "El turno cambió." in _mensajes(respuesta)
        turno.refresh_from_db()
        assert turno.estado == EstadoTurno.ABIERTO


class TestComprobanteDelCorte:
    def test_un_turno_que_no_existe(self, sesion):
        respuesta = sesion.get(reverse("web:corte", args=[999]))
        assert respuesta["Location"] == reverse("web:turno")
        assert "No existe el turno 999." in _mensajes(respuesta)

    def test_un_cajero_no_ve_el_corte_de_otro(self, client, cajero):
        otro = get_user_model().objects.create_user(username="otro", password=CLAVE)
        cerrado = _turno_cerrado(otro)
        client.force_login(cajero)
        respuesta = client.get(reverse("web:corte", args=[cerrado.pk]))
        assert respuesta["Location"] == reverse("web:turno")
        assert "No tiene permiso para consultar ese corte." in _mensajes(respuesta)


# --- Correcciones administrativas del corte -----------------------------------


class TestAjusteDelCorte:
    def _url(self, turno_id):
        return reverse("web:ajustar_corte", kwargs={"turno_id": turno_id})

    def test_un_turno_que_no_existe(self, admin):
        respuesta = admin.get(self._url(999))
        assert respuesta["Location"] == reverse("web:turno")
        assert "No existe el turno 999." in _mensajes(respuesta)

    def test_un_envio_invalido_no_ajusta(self, admin, cajero):
        cerrado = _turno_cerrado(cajero)
        respuesta = admin.post(
            self._url(cerrado.pk),
            {"efectivo_real": "-5", "motivo": MotivoAjuste.NO_REGISTRADO,
             "justificacion": JUSTIFICACION, "clave": CLAVE},
        )
        assert respuesta.status_code == 200
        assert "Revise los datos de la corrección." in _mensajes(respuesta)
        cerrado.refresh_from_db()
        assert cerrado.diferencia_vigente == Decimal("-140.00")

    def test_un_ajuste_sin_efecto_se_avisa(self, admin, cajero):
        cerrado = _turno_cerrado(cajero)
        respuesta = admin.post(
            self._url(cerrado.pk),
            {"efectivo_real": str(cerrado.efectivo_vigente), "motivo": MotivoAjuste.NO_REGISTRADO,
             "justificacion": JUSTIFICACION, "clave": CLAVE},
        )
        assert respuesta.status_code == 200
        assert _mensajes(respuesta)
        cerrado.refresh_from_db()
        assert cerrado.diferencia_vigente == Decimal("-140.00")


    def test_un_ajuste_parcial_dice_como_queda_la_diferencia(self, admin, cajero):
        cerrado = _turno_cerrado(cajero)
        real = cerrado.efectivo_vigente + Decimal("100.00")
        respuesta = admin.post(
            self._url(cerrado.pk),
            {"efectivo_real": str(real), "motivo": MotivoAjuste.NO_REGISTRADO,
             "justificacion": JUSTIFICACION, "clave": CLAVE},
        )
        assert respuesta["Location"] == reverse("web:corte", args=[cerrado.pk])
        assert (
            f"Corte {cerrado.pk} corregido en +100.00. La diferencia pasa de "
            "-140.00 a -40.00."
        ) in _mensajes(respuesta)


class TestCorreccionDelCambio:
    def _url(self, turno_id):
        return reverse("web:corregir_cambio", kwargs={"turno_id": turno_id})

    def test_la_pantalla_muestra_el_corte(self, admin, cajero):
        cerrado = _turno_cerrado(cajero)
        respuesta = admin.get(self._url(cerrado.pk))
        assert respuesta.status_code == 200
        assert respuesta.context["turno_corte"] == cerrado

    def test_una_correccion_que_no_cuadra_dice_como_queda(self, admin, cajero):
        # Abrió con $500 declarados; si en realidad abrió con $450, lo que
        # debería haber baja $50 y el faltante de $140 queda en $90.
        cerrado = _turno_cerrado(cajero)
        respuesta = admin.post(
            self._url(cerrado.pk),
            {"cambio_real": "450.00", "justificacion": JUSTIFICACION, "clave": CLAVE},
        )
        assert respuesta["Location"] == reverse("web:corte", args=[cerrado.pk])
        aviso = _mensajes(respuesta)[0]
        assert "el cambio de apertura pasa de $500.00 a $450.00" in aviso
        assert "La diferencia pasa de -140.00 a -90.00" in aviso
        cerrado.refresh_from_db()
        assert cerrado.diferencia_vigente == Decimal("-90.00")

    def test_un_turno_que_no_existe(self, admin):
        respuesta = admin.get(self._url(999))
        assert respuesta["Location"] == reverse("web:turno")
        assert "No existe el turno 999." in _mensajes(respuesta)

    def test_un_envio_invalido_no_corrige(self, admin, cajero):
        cerrado = _turno_cerrado(cajero)
        respuesta = admin.post(
            self._url(cerrado.pk),
            {"cambio_real": "abc", "justificacion": JUSTIFICACION, "clave": CLAVE},
        )
        assert respuesta.status_code == 200
        assert "Revise los datos de la corrección." in _mensajes(respuesta)

    def test_el_mismo_cambio_se_avisa(self, admin, cajero):
        cerrado = _turno_cerrado(cajero)
        respuesta = admin.post(
            self._url(cerrado.pk),
            {"cambio_real": str(cerrado.fondo_inicial), "justificacion": JUSTIFICACION,
             "clave": CLAVE},
        )
        assert respuesta.status_code == 200
        assert _mensajes(respuesta)
        cerrado.refresh_from_db()
        assert cerrado.diferencia_vigente == Decimal("-140.00")


# --- Servicios ------------------------------------------------------------------


class TestServiciosCasosDeError:
    def test_boletos_inexistentes(self, cajero):
        uuid = uuidlib.uuid4()
        with pytest.raises(FolioNoEncontrado):
            services.obtener_folio(uuid)
        with pytest.raises(FolioNoEncontrado):
            services.cancelar_folio(uuid_folio=uuid, motivo="Error", operador=cajero)

    def test_un_boleto_cobrado_no_se_cotiza(self, cajero, turno):
        folio = _dentro(operador=cajero)
        services.registrar_salida(uuid_folio=folio.uuid, pago_recibido=None, operador=cajero)
        folio.refresh_from_db()
        with pytest.raises(FolioYaCerrado):
            services.cotizar_folio(folio)

    def test_sin_operador_identificado_no_hay_turno(self):
        from django.contrib.auth.models import AnonymousUser

        assert services.obtener_turno_abierto(None) is None
        assert services.obtener_turno_abierto(AnonymousUser()) is None

    def test_el_pensionado_conserva_el_cajon_accesible(self, cajero):
        Cajon.objects.create(codigo="X-01", tipo=TipoCajon.ACCESIBLE)
        pension = services_pensiones.registrar_pension(
            placa="PEN001", tipo_vehiculo=TipoVehiculo.AUTOMOVIL,
            nombre_cliente="Sara", operador=cajero,
        )
        Pension.objects.filter(pk=pension.pk).update(
            vigente_hasta=timezone.now() + timedelta(days=1)
        )
        folio = services.registrar_entrada(
            placa="PEN001", tipo_cajon=TipoCajon.ACCESIBLE, operador=cajero
        )
        assert folio.cajon.codigo == "X-01"
        # Paga, en su caso, como automóvil: el cajón no cambia el precio.
        assert folio.tarifa.tipo_vehiculo == TipoVehiculo.AUTOMOVIL

    def test_cerrar_un_turno_inexistente(self):
        with pytest.raises(ErrorConfiguracion, match="No existe el turno 999"):
            services_caja.cerrar_turno(turno_id=999, efectivo_declarado=Decimal("0"))

    def test_ajustar_rechaza(self, duena, cajero):
        cerrado = _turno_cerrado(cajero)
        base = {"motivo": MotivoAjuste.NO_REGISTRADO, "justificacion": JUSTIFICACION, "autorizo": duena}
        with pytest.raises(ErrorConfiguracion, match="efectivo real"):
            services_caja.ajustar_corte(turno_id=cerrado.pk, efectivo_corregido=None, **base)
        with pytest.raises(ErrorConfiguracion, match="No existe el turno 999"):
            services_caja.ajustar_corte(turno_id=999, efectivo_corregido=Decimal("1"), **base)

    def test_corregir_el_cambio_rechaza(self, duena, cajero):
        cerrado = _turno_cerrado(cajero)
        base = {"justificacion": JUSTIFICACION, "autorizo": duena}
        with pytest.raises(ErrorConfiguracion, match="cambio"):
            services_caja.corregir_fondo(turno_id=cerrado.pk, fondo_corregido=None, **base)
        with pytest.raises(ErrorConfiguracion, match="No existe el turno 999"):
            services_caja.corregir_fondo(turno_id=999, fondo_corregido=Decimal("1"), **base)

    def test_un_turno_cerrado_sin_corte_grabado_no_se_corrige(self, duena, cajero):
        # Un cierre que no grabó sus cifras —un dato importado o una base
        # alterada a mano— no tiene contra qué comparar.
        sin_corte = Turno.objects.create(
            operador=cajero, estado=EstadoTurno.CERRADO, fondo_inicial=Decimal("0"),
            abierto_en=timezone.now() - timedelta(hours=5), cerrado_en=timezone.now(),
            efectivo_declarado=Decimal("100.00"),
        )
        with pytest.raises(AjusteNoAplicable, match="no tiene corte grabado"):
            services_caja.ajustar_corte(
                turno_id=sin_corte.pk, efectivo_corregido=Decimal("10"),
                motivo=MotivoAjuste.NO_REGISTRADO, justificacion=JUSTIFICACION, autorizo=duena,
            )
        with pytest.raises(AjusteNoAplicable, match="no tiene corte grabado"):
            services_caja.corregir_fondo(
                turno_id=sin_corte.pk, fondo_corregido=Decimal("10"),
                justificacion=JUSTIFICACION, autorizo=duena,
            )
