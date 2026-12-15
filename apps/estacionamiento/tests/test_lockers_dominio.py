"""
Motor de la renta de lockers: acomodo físico y precio.

Lo que se fija: la numeración por renglones del mueble (7 × 4), que el precio
pedido —$10 la hora, $25 todo el día— cobra lo que se exhibe, y que el
corte suma los lockers en su propio renglón.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from apps.estacionamiento.domain import lockers as dominio
from apps.estacionamiento.domain.corte import calcular_corte
from apps.estacionamiento.domain.exceptions import ErrorConfiguracion

PRECIO = dominio.parametros(cuota_hora=Decimal("10.00"), tope_diario=Decimal("25.00"))
INICIO = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)


class TestAcomodo:
    def test_el_mueble_tiene_28_lockers_en_7_columnas(self):
        assert dominio.TOTAL_LOCKERS == 28
        assert dominio.COLUMNAS == 7

    @pytest.mark.parametrize(
        "numero, esperado",
        [(1, (1, 1)), (7, (1, 7)), (8, (2, 1)), (10, (2, 3)), (14, (2, 7)), (22, (4, 1)), (28, (4, 7))],
    )
    def test_numeracion_por_renglones(self, numero, esperado):
        """Como en la foto: 1 a 7 arriba y el 8 debajo del 1."""
        assert dominio.posicion(numero) == esperado

    def test_no_hay_locker_cero(self):
        with pytest.raises(ErrorConfiguracion):
            dominio.posicion(0)


def _importe(minutos: int) -> Decimal:
    return dominio.cotizar_renta(
        entrada=INICIO, salida=INICIO + timedelta(minutes=minutos), parametros=PRECIO
    ).importe


class TestPrecio:
    @pytest.mark.parametrize(
        "minutos, importe",
        [
            (1, "10.00"),      # mínimo: una hora
            (45, "10.00"),
            (60, "10.00"),
            (61, "20.00"),     # hora o fracción: 1 h 1 min son dos horas
            (75, "20.00"),
            (120, "20.00"),
            (121, "25.00"),    # tres horas costarían $30: se cobra el día
            (8 * 60, "25.00"),
            (24 * 60, "25.00"),
        ],
    )
    def test_diez_la_hora_veinticinco_todo_el_dia(self, minutos, importe):
        assert _importe(minutos) == Decimal(importe)

    def test_nunca_mas_del_dia_por_cada_24_horas(self):
        assert _importe(3 * 24 * 60) == Decimal("75.00")

    @pytest.mark.parametrize(
        "minutos, importe",
        [
            (24 * 60 + 1, "50.00"),    # empieza el segundo día: +$25, sin horas
            (25 * 60, "50.00"),        # una hora del segundo día no cuesta $10
            (26 * 60 + 1, "50.00"),    # ni la tercera hora del segundo día
            (48 * 60, "50.00"),
            (48 * 60 + 1, "75.00"),    # tercer día: otros $25
            (72 * 60 + 1, "100.00"),
        ],
    )
    def test_desde_el_segundo_dia_cada_dia_suma_veinticinco(self, minutos, importe):
        """
        Regla del dueño: el cobro por hora solo vale el primer día; después,
        cada día iniciado son $25 «en automático».
        """
        assert _importe(minutos) == Decimal(importe)

    def test_el_dia_se_cuenta_desde_la_renta_y_no_a_medianoche(self):
        """Rentado a las 22:00 y recogido a las 08:00: 10 horas, un solo día."""
        noche = datetime(2026, 1, 15, 22, 0, tzinfo=timezone.utc)
        cobro = dominio.cotizar_renta(
            entrada=noche, salida=noche + timedelta(hours=10), parametros=PRECIO
        )
        assert cobro.importe == Decimal("25.00")

    def test_los_segundos_no_se_cobran(self):
        cobro = dominio.cotizar_renta(
            entrada=INICIO,
            salida=INICIO + timedelta(minutes=60, seconds=59),
            parametros=PRECIO,
        )
        assert cobro.minutos == 60
        assert cobro.importe == Decimal("10.00")

    def test_el_desglose_dice_que_es_un_locker(self):
        cobro = dominio.cotizar_renta(
            entrada=INICIO, salida=INICIO + timedelta(hours=5), parametros=PRECIO
        )
        assert cobro.desglose()["regla"] == "locker"
        assert cobro.desglose()["tope_diario_aplicado"] is True

    def test_el_minimo_sigue_a_la_cuota(self):
        """Con otro precio, el mínimo es una hora de ese precio, no $10."""
        otro = dominio.parametros(cuota_hora=Decimal("12.00"), tope_diario=None)
        assert otro.cobro_minimo == Decimal("12.00")

    @pytest.mark.parametrize(
        "hora, dia", [(Decimal("0"), Decimal("25")), (Decimal("10"), Decimal("5"))]
    )
    def test_precios_invalidos(self, hora, dia):
        with pytest.raises(ErrorConfiguracion):
            dominio.parametros(cuota_hora=hora, tope_diario=dia)


class TestCorte:
    def test_los_lockers_suman_a_lo_que_deberia_haber(self):
        resumen = calcular_corte(
            fondo_inicial=Decimal("500"),
            importes_cobrados=[Decimal("30")],
            importes_pension=[Decimal("180")],
            importes_locker=[Decimal("10"), Decimal("25")],
            efectivo_declarado=Decimal("745"),
        )
        assert resumen.total_lockers == Decimal("35.00")
        assert resumen.cobros_locker == 2
        assert resumen.efectivo_esperado == Decimal("745.00")
        assert resumen.cuadra
        # Los lockers no se mezclan con los boletos.
        assert resumen.total_cobrado == Decimal("30.00")
        assert resumen.a_dict()["total_lockers"] == "35.00"

    def test_sin_lockers_el_corte_es_el_de_siempre(self):
        resumen = calcular_corte(fondo_inicial=Decimal("100"), importes_cobrados=[])
        assert resumen.total_lockers == Decimal("0.00")
        assert resumen.cobros_locker == 0
        assert resumen.efectivo_esperado == Decimal("100.00")


class TestReglaEnPalabras:
    def test_dice_hora_o_fraccion_y_no_proporcional(self):
        from apps.estacionamiento import reglas

        frases = " ".join(reglas.en_palabras(PRECIO))
        assert "hora o fracción" in frases
        assert "en proporción" not in frases


class TestNombreDePila:
    """
    Solo el nombre de pila: letras, sin números ni apellidos de sobra.

    Es el mínimo dato personal que sirve para llamar al cliente; una placa o
    un teléfono capturados aquí serían otro dato, con su propio campo.
    """

    @pytest.mark.parametrize(
        "capturado, guardado",
        [
            ("Laura", "Laura"),
            ("  José   Luis ", "José Luis"),
            ("Ana-María", "Ana-María"),
            ("D'Angelo", "D'Angelo"),
            ("Ñoño", "Ñoño"),
            ("", ""),
            (None, ""),
            ("   ", ""),
        ],
    )
    def test_acepta_y_normaliza(self, capturado, guardado):
        from apps.estacionamiento.domain.lockers import normalizar_nombre_de_pila

        assert normalizar_nombre_de_pila(capturado) == guardado

    @pytest.mark.parametrize(
        "capturado",
        ["ABC123", "Laura 5", "laura@correo", "Ana--María", "-Ana", "Ana.", "x" * 31],
    )
    def test_rechaza_lo_que_no_es_un_nombre(self, capturado):
        from apps.estacionamiento.domain.exceptions import NombreDePilaNoValido
        from apps.estacionamiento.domain.lockers import normalizar_nombre_de_pila

        with pytest.raises(NombreDePilaNoValido):
            normalizar_nombre_de_pila(capturado)


class TestTelefono:
    """
    Teléfono de 10 dígitos (México), para localizar al cliente si no regresa.

    Se guarda solo con dígitos; se muestra completo al personal y oculto en el
    comprobante, que puede quedar a la vista de cualquiera.
    """

    @pytest.mark.parametrize(
        "capturado, guardado",
        [
            ("5512345678", "5512345678"),
            ("55 1234 5678", "5512345678"),
            ("(55) 1234-5678", "5512345678"),
            ("+52 55 1234 5678", "5512345678"),
            ("525512345678", "5512345678"),
            ("", ""),
            (None, ""),
            ("   ", ""),
        ],
    )
    def test_acepta_y_normaliza(self, capturado, guardado):
        assert dominio.normalizar_telefono(capturado) == guardado

    @pytest.mark.parametrize(
        "capturado, mensaje",
        [
            ("55 1234 567", "se capturaron 9"),
            ("551234567890", "se capturaron 12"),
            ("55-CASA-1234", "solo lleva números"),
        ],
    )
    def test_rechaza_lo_que_no_es_un_telefono(self, capturado, mensaje):
        from apps.estacionamiento.domain.exceptions import TelefonoNoValido

        with pytest.raises(TelefonoNoValido, match=mensaje):
            dominio.normalizar_telefono(capturado)

    def test_se_muestra_legible_y_oculto(self):
        assert dominio.telefono_legible("5512345678") == "55 1234 5678"
        assert dominio.telefono_oculto("5512345678") == "•• •••• 5678"
        assert dominio.telefono_legible("") == ""
        assert dominio.telefono_oculto("") == ""


class TestDatosDelCliente:
    """Para rentar, nombre de pila y teléfono son obligatorios."""

    def test_devuelve_ambos_normalizados(self):
        assert dominio.datos_del_cliente(" Laura ", "55 1234 5678") == ("Laura", "5512345678")

    @pytest.mark.parametrize(
        "nombre, telefono, excepcion",
        [
            ("", "5512345678", "NombreDePilaNoValido"),
            ("Laura", "", "TelefonoNoValido"),
            ("", "", "NombreDePilaNoValido"),
        ],
    )
    def test_exige_ambos(self, nombre, telefono, excepcion):
        from apps.estacionamiento.domain import exceptions

        with pytest.raises(getattr(exceptions, excepcion), match="obligatorio"):
            dominio.datos_del_cliente(nombre, telefono)
