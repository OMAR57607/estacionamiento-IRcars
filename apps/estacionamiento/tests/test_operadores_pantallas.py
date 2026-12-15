"""
Pruebas complementarias de la pantalla de operadores.

`test_web_operadores.py` cubre las salvaguardas de gobierno: el último
administrativo, la desactivación de uno mismo y la de quien tiene caja
abierta. Aquí se cierra lo que quedaba al aire, con dos defectos corregidos:

* **Restablecer la propia contraseña desde la ficha.** No pedía la actual
  —a diferencia de «Cambiar contraseña»— y además cerraba la sesión en curso.
  Ahora se rechaza y la ficha remite a la pantalla correcta.
* **Un envío de «estado» sin un valor válido desactivaba al operador.**
  Cualquier cosa distinta de "1" contaba como «desactivar».

Lo demás son las barreras para quien no es administrativo, cada mensaje que
ve el administrador y lo que la bitácora deja registrado.
"""
import logging
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.urls import reverse

from apps.estacionamiento import services_caja

pytestmark = pytest.mark.django_db

CLAVE = "clave-de-prueba-1234"
CLAVE_NUEVA = "Clave-Nueva-Valida-2026"
LISTADO = reverse("web:operadores")


@pytest.fixture
def jefe():
    return get_user_model().objects.create_user(username="omar", password=CLAVE, is_staff=True)


@pytest.fixture
def ayudante():
    return get_user_model().objects.create_user(username="ayudante", password=CLAVE)


@pytest.fixture
def sesion(client, jefe):
    client.force_login(jefe)
    return client


def ficha(usuario) -> str:
    return reverse("web:operador", kwargs={"pk": usuario.pk})


def _mensajes(respuesta) -> list[str]:
    return [str(m) for m in get_messages(respuesta.wsgi_request)]


def _refrescado(usuario):
    usuario.refresh_from_db()
    return usuario


class TestRestablecerLaPropiaContrasena:
    """Defecto corregido: la ficha no debe servir para la contraseña propia."""

    def test_se_rechaza_y_la_contrasena_no_cambia(self, sesion, jefe):
        respuesta = sesion.post(
            ficha(jefe),
            {"accion": "clave", "clave": CLAVE_NUEVA, "clave_repetida": CLAVE_NUEVA},
        )

        assert respuesta.status_code == 302
        assert respuesta["Location"] == ficha(jefe)
        assert _mensajes(respuesta) == [
            "Su propia contraseña se cambia en «Cambiar contraseña», que pide "
            "la actual. Esta ficha es para restablecer la de otra persona."
        ]
        assert _refrescado(jefe).check_password(CLAVE)

    def test_la_sesion_sigue_abierta(self, sesion, jefe):
        # Antes, cambiar la contraseña invalidaba la sesión: la siguiente
        # pantalla mandaba al acceso sin explicación.
        sesion.post(
            ficha(jefe),
            {"accion": "clave", "clave": CLAVE_NUEVA, "clave_repetida": CLAVE_NUEVA},
        )

        assert sesion.get(LISTADO).status_code == 200

    def test_la_ficha_propia_remite_a_cambiar_contrasena(self, sesion, jefe):
        contenido = sesion.get(ficha(jefe)).content.decode()

        assert reverse("web:clave") in contenido
        assert 'value="clave"' not in contenido, "No debe ofrecer el formulario"

    def test_la_ficha_ajena_si_ofrece_el_formulario(self, sesion, ayudante):
        contenido = sesion.get(ficha(ayudante)).content.decode()

        assert 'value="clave"' in contenido
        assert "Restablecer contraseña" in contenido


class TestEstadoConValorInvalido:
    """Defecto corregido: solo "0" y "1" cambian el acceso."""

    @pytest.mark.parametrize("datos", [{}, {"activo": ""}, {"activo": "x"}, {"activo": "true"}])
    def test_no_desactiva_a_nadie(self, sesion, ayudante, datos):
        respuesta = sesion.post(ficha(ayudante), {"accion": "estado", **datos})

        assert respuesta.status_code == 302
        assert _mensajes(respuesta) == ["Acción no reconocida."]
        assert _refrescado(ayudante).is_active is True

    def test_tampoco_reactiva(self, sesion, ayudante):
        ayudante.is_active = False
        ayudante.save(update_fields=["is_active"])

        sesion.post(ficha(ayudante), {"accion": "estado", "activo": "si"})

        assert _refrescado(ayudante).is_active is False

    def test_el_cero_desactiva_y_el_uno_reactiva(self, sesion, ayudante):
        respuesta = sesion.post(ficha(ayudante), {"accion": "estado", "activo": "0"})
        assert _mensajes(respuesta) == ["«ayudante» ya no puede entrar."]
        assert _refrescado(ayudante).is_active is False

        respuesta = sesion.post(ficha(ayudante), {"accion": "estado", "activo": "1"})
        # Sin seguir la redirección, el aviso anterior sigue en cola.
        assert _mensajes(respuesta)[-1] == "«ayudante» puede volver a entrar."
        assert _refrescado(ayudante).is_active is True


class TestQuienNoEsAdministrativo:
    """La barrera no puede vivir solo en el enlace que no se le muestra."""

    def test_no_puede_darse_permisos(self, client, ayudante):
        client.force_login(ayudante)
        respuesta = client.post(
            ficha(ayudante), {"accion": "datos", "usuario": "ayudante", "administrativo": "on"}
        )

        assert respuesta.status_code == 302
        assert respuesta["Location"].startswith(reverse("login"))
        assert _refrescado(ayudante).is_staff is False

    def test_no_puede_restablecer_la_contrasena_de_otro(self, client, jefe, ayudante):
        client.force_login(ayudante)
        client.post(
            ficha(jefe),
            {"accion": "clave", "clave": CLAVE_NUEVA, "clave_repetida": CLAVE_NUEVA},
        )

        assert _refrescado(jefe).check_password(CLAVE)

    def test_no_puede_desactivar_a_otro(self, client, jefe, ayudante):
        client.force_login(ayudante)
        client.post(ficha(jefe), {"accion": "estado", "activo": "0"})

        assert _refrescado(jefe).is_active is True

    def test_no_puede_dar_de_alta(self, client, ayudante):
        client.force_login(ayudante)
        client.post(
            LISTADO,
            {"usuario": "intruso", "clave": CLAVE_NUEVA, "clave_repetida": CLAVE_NUEVA},
        )

        assert not get_user_model().objects.filter(username="intruso").exists()

    def test_sin_sesion_la_ficha_manda_al_acceso(self, client, ayudante):
        respuesta = client.get(ficha(ayudante))

        assert respuesta.status_code == 302
        assert respuesta["Location"].startswith(reverse("login"))


class TestFicha:
    def test_un_operador_inexistente_es_404(self, sesion):
        assert sesion.get(reverse("web:operador", kwargs={"pk": 99999})).status_code == 404

    def test_una_accion_desconocida_no_cambia_nada(self, sesion, ayudante):
        respuesta = sesion.post(ficha(ayudante), {"accion": "borrar"})

        assert respuesta.status_code == 302
        assert respuesta["Location"] == ficha(ayudante)
        assert _mensajes(respuesta) == ["Acción no reconocida."]
        assert get_user_model().objects.filter(pk=ayudante.pk, is_active=True).exists()

    @pytest.mark.parametrize("metodo", ["put", "delete", "patch"])
    def test_otros_metodos_no_se_aceptan(self, sesion, ayudante, metodo):
        assert getattr(sesion, metodo)(ficha(ayudante)).status_code == 405

    def test_avisa_del_turno_abierto_y_no_ofrece_desactivar(self, sesion, ayudante):
        turno = services_caja.abrir_turno(operador=ayudante, fondo_inicial=Decimal("100"))
        contenido = sesion.get(ficha(ayudante)).content.decode()

        assert f"Tiene el turno {turno.pk} abierto" in contenido
        assert "Desactivar acceso" not in contenido

    def test_en_la_propia_no_ofrece_desactivarse(self, sesion, jefe):
        contenido = sesion.get(ficha(jefe)).content.decode()

        assert "No puede desactivarse a sí mismo" in contenido
        assert "Desactivar acceso" not in contenido

    def test_un_desactivado_ofrece_reactivar(self, sesion, ayudante):
        ayudante.is_active = False
        ayudante.save(update_fields=["is_active"])
        contenido = sesion.get(ficha(ayudante)).content.decode()

        assert "Este operador no puede entrar." in contenido
        assert "Reactivar acceso" in contenido

    def test_marca_al_ultimo_administrativo(self, sesion, jefe):
        respuesta = sesion.get(ficha(jefe))

        assert respuesta.context["es_ultimo_administrativo"] is True
        assert respuesta.context["es_uno_mismo"] is True


class TestDatosDelOperador:
    def test_sin_cambio_de_nombre_lo_dice_sin_mas(self, sesion, ayudante):
        respuesta = sesion.post(ficha(ayudante), {"accion": "datos", "usuario": "ayudante"})

        assert _mensajes(respuesta) == ["Datos del operador actualizados."]

    def test_puede_concederle_el_permiso_administrativo(self, sesion, ayudante):
        sesion.post(
            ficha(ayudante), {"accion": "datos", "usuario": "ayudante", "administrativo": "on"}
        )

        assert _refrescado(ayudante).is_staff is True

    def test_cambiar_solo_las_mayusculas_del_propio_nombre_se_permite(self, sesion, ayudante):
        # Choca consigo mismo, no con otro: no hay ambigüedad al entrar.
        respuesta = sesion.post(ficha(ayudante), {"accion": "datos", "usuario": "Ayudante"})

        assert _mensajes(respuesta) == [
            "«ayudante» pasa a llamarse «Ayudante». Su historial y sus cortes "
            "siguen siendo suyos."
        ]
        assert _refrescado(ayudante).username == "Ayudante"

    def test_el_nombre_se_guarda_sin_espacios_alrededor(self, sesion, ayudante):
        sesion.post(ficha(ayudante), {"accion": "datos", "usuario": "  rocio  "})

        assert _refrescado(ayudante).username == "rocio"

    def test_un_nombre_vacio_se_rechaza(self, sesion, ayudante):
        respuesta = sesion.post(ficha(ayudante), {"accion": "datos", "usuario": "   "})

        assert respuesta.status_code == 302
        assert _mensajes(respuesta) == ["Este campo es requerido."]
        assert _refrescado(ayudante).username == "ayudante"

    def test_el_cambio_queda_en_la_bitacora(self, sesion, ayudante, caplog):
        with caplog.at_level(logging.INFO, logger="apps.estacionamiento"):
            sesion.post(ficha(ayudante), {"accion": "datos", "usuario": "rocio"})

        assert "Operador modificado | de=ayudante a=rocio administrativo=False por=omar" in (
            caplog.text
        )


class TestRestablecerLaDeOtro:
    def test_la_anterior_deja_de_servir(self, sesion, ayudante):
        respuesta = sesion.post(
            ficha(ayudante),
            {"accion": "clave", "clave": CLAVE_NUEVA, "clave_repetida": CLAVE_NUEVA},
        )

        assert _mensajes(respuesta) == [
            "Contraseña de «ayudante» restablecida. Entréguesela en persona y "
            "pídale que la cambie."
        ]
        ayudante = _refrescado(ayudante)
        assert ayudante.check_password(CLAVE_NUEVA)
        assert not ayudante.check_password(CLAVE)

    def test_si_no_coinciden_no_cambia(self, sesion, ayudante):
        respuesta = sesion.post(
            ficha(ayudante),
            {"accion": "clave", "clave": CLAVE_NUEVA, "clave_repetida": CLAVE_NUEVA + "x"},
        )

        assert _mensajes(respuesta) == ["Las dos contraseñas no coinciden."]
        assert _refrescado(ayudante).check_password(CLAVE)

    def test_queda_en_la_bitacora_sin_la_contrasena(self, sesion, ayudante, caplog):
        with caplog.at_level(logging.INFO, logger="apps.estacionamiento"):
            sesion.post(
                ficha(ayudante),
                {"accion": "clave", "clave": CLAVE_NUEVA, "clave_repetida": CLAVE_NUEVA},
            )

        registros = [r for r in caplog.records if "Contraseña restablecida" in r.getMessage()]
        assert len(registros) == 1
        assert registros[0].levelno == logging.WARNING
        assert "usuario=ayudante por=omar" in registros[0].getMessage()
        assert CLAVE_NUEVA not in caplog.text


class TestAltaYListado:
    def test_el_operador_creado_puede_entrar(self, sesion, client):
        respuesta = sesion.post(
            LISTADO,
            {"usuario": "  rocio  ", "clave": CLAVE_NUEVA, "clave_repetida": CLAVE_NUEVA},
        )

        assert respuesta.status_code == 302
        assert _mensajes(respuesta) == [
            "Operador «rocio» creado. Pídale que cambie su contraseña la "
            "primera vez que entre."
        ]
        creado = get_user_model().objects.get(username="rocio")
        assert creado.is_active is True
        assert creado.is_staff is False
        assert creado.check_password(CLAVE_NUEVA)

    def test_un_alta_invalida_se_explica_y_no_crea(self, sesion):
        respuesta = sesion.post(LISTADO, {"usuario": "", "clave": "", "clave_repetida": ""})

        assert respuesta.status_code == 200
        assert _mensajes(respuesta) == ["Revise los datos del operador."]
        assert get_user_model().objects.count() == 1

    def test_el_alta_queda_en_la_bitacora_sin_la_contrasena(self, sesion, caplog):
        with caplog.at_level(logging.INFO, logger="apps.estacionamiento"):
            sesion.post(
                LISTADO,
                {"usuario": "rocio", "clave": CLAVE_NUEVA, "clave_repetida": CLAVE_NUEVA},
            )

        assert "Operador creado | usuario=rocio administrativo=False por=omar" in caplog.text
        assert CLAVE_NUEVA not in caplog.text

    def test_lista_primero_los_activos_y_por_nombre(self, sesion, jefe):
        Usuario = get_user_model()
        Usuario.objects.create_user(username="zoe", password=CLAVE)
        Usuario.objects.create_user(username="beto", password=CLAVE, is_active=False)
        Usuario.objects.create_user(username="ana", password=CLAVE)

        filas = sesion.get(LISTADO).context["operadores"]

        assert [f["objeto"].username for f in filas] == ["ana", "omar", "zoe", "beto"]

    def test_el_listado_muestra_estado_y_turno(self, sesion, ayudante):
        Usuario = get_user_model()
        Usuario.objects.create_user(username="beto", password=CLAVE, is_active=False)
        turno = services_caja.abrir_turno(operador=ayudante, fondo_inicial=Decimal("100"))

        contenido = sesion.get(LISTADO).content.decode()

        assert f"Turno {turno.pk} abierto" in contenido
        assert "Desactivado" in contenido
        assert "Solo cobro" in contenido
        assert "Administrativo" in contenido
