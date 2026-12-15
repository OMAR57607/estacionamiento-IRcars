"""
Motor de la renta de lockers.

Lógica pura, como el motor de tarifas, el de corte y el de pensiones: no
conoce Django, el ORM ni el reloj. Recibe instantes y parámetros y devuelve
importes, de modo que cada regla se verifica sin base de datos.

**No hay un segundo motor de cobro.** La renta de un locker se cobra por
tiempo, igual que un boleto, y su importe sale de `tarifas.cotizar`: el mismo
cálculo, la misma aritmética de minutos y el mismo redondeo. Lo único propio
de los lockers es el acomodo físico y el precio que se les exhibe.

El precio que pidió el dueño: **$10 la hora, $25 todo el día**. Se expresa con
los parámetros que el motor ya entiende —cuota por hora, bloque de cobro y
tope diario— con la regla que fijó el dueño, **hora o fracción**:

* Cada hora iniciada se cobra completa, sin tolerancia: 1 h 1 min son dos
  horas, $20. Es un bloque de 60 minutos, el máximo que el motor admite.
* Nunca más de $25 por cada día (24 horas) iniciado: desde la tercera hora
  el cliente ya paga el día completo, y no más.
* Devuelto dentro del primer minuto no se cobra: es la misma regla del motor
  para cualquier estancia de cero minutos completos, y es lo que corresponde
  a quien se arrepiente frente a la caja.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from .exceptions import ErrorConfiguracion, NombreDePilaNoValido
from .tarifas import Cotizacion, ParametrosTarifa, cotizar, minutos_transcurridos

# --- Acomodo físico ----------------------------------------------------------
#
# El mueble de la caseta: siete columnas de cuatro puertas. La numeración es
# por renglones, de izquierda a derecha y de arriba abajo —1 a 7 en la fila de
# arriba, 8 a 14 en la segunda—, que es como están rotuladas las puertas. La
# pantalla dibuja la rejilla con estas mismas columnas para que el operador
# vea el número en el mismo lugar que en la pared.
COLUMNAS = 7
FILAS = 4
TOTAL_LOCKERS = COLUMNAS * FILAS

# --- Precio inicial ----------------------------------------------------------
#
# Lo que la migración pone en vigencia. Después el precio vive en la base, con
# histórico, y se cambia desde la pantalla de Precio: estas constantes no se
# vuelven a leer en ningún cobro.
CUOTA_HORA_INICIAL = Decimal("10.00")
TOPE_DIARIO_INICIAL = Decimal("25.00")
# Hora o fracción: el bloque de cobro es la hora completa.
FRACCION_MINUTOS = 60


# --- Nombre de pila -----------------------------------------------------------
#
# Solo el nombre de pila, para llamar al cliente al recoger: «Laura», «José
# Luis», «Ana-María». Sin apellidos a propósito: es el mínimo dato personal que
# sirve para el fin, y un nombre completo junto a una hora de entrada ya
# identifica a alguien. Por eso se rechazan números y signos —una placa o un
# teléfono capturados aquí serían otro dato, que tiene su propio campo— y se
# acota el largo a lo que ocupa un nombre, no un nombre con apellidos.

MAXIMO_NOMBRE_DE_PILA = 30

# Letras de cualquier alfabeto (con acentos y ñ), separadas por un espacio,
# guion o apóstrofo: «José Luis», «Ana-María», «D'Angelo».
_NOMBRE_DE_PILA = re.compile(r"[^\W\d_]+(?:[ '\-][^\W\d_]+)*")


def normalizar_nombre_de_pila(texto: str | None) -> str:
    """
    El nombre de pila listo para guardarse, o cadena vacía si no se capturó.

    Quita espacios de sobra y valida la forma. Lanza `NombreDePilaNoValido`
    con un mensaje que el operador puede leer.
    """
    nombre = " ".join((texto or "").split())
    if not nombre:
        return ""
    if len(nombre) > MAXIMO_NOMBRE_DE_PILA:
        raise NombreDePilaNoValido(
            f"El nombre de pila no debe pasar de {MAXIMO_NOMBRE_DE_PILA} caracteres: "
            "anote solo el nombre, sin apellidos."
        )
    if not _NOMBRE_DE_PILA.fullmatch(nombre):
        raise NombreDePilaNoValido(
            "El nombre de pila solo lleva letras: la placa u otra seña va en su "
            "propio campo."
        )
    return nombre


def posicion(numero: int, columnas: int = COLUMNAS) -> tuple[int, int]:
    """
    Fila y columna (desde 1) de un locker en el mueble.

    Es la inversa de la numeración por renglones: el 8 está en la fila 2,
    columna 1, debajo del 1.
    """
    if numero < 1:
        raise ErrorConfiguracion("Los lockers se numeran desde el 1.")
    fila, columna = divmod(numero - 1, columnas)
    return fila + 1, columna + 1


def parametros(
    *, cuota_hora: Decimal, tope_diario: Decimal | None
) -> ParametrosTarifa:
    """
    Los parámetros de cobro de un locker a partir de su precio.

    Hora o fracción, sin tolerancia, y un mínimo de una hora. Se derivan de
    la cuota en lugar de capturarse aparte para que un cambio de precio no
    pueda dejar un mínimo de la cuota anterior: con cuota de $12 y mínimo de
    $10, la primera hora costaría distinto según se mire.
    """
    if cuota_hora is None or cuota_hora <= 0:
        raise ErrorConfiguracion("El precio por hora del locker debe ser mayor a cero.")
    if tope_diario is not None and tope_diario < cuota_hora:
        raise ErrorConfiguracion(
            "El precio de todo el día no puede ser menor que el de una hora: "
            "el cliente pagaría menos por quedarse más."
        )
    return ParametrosTarifa(
        cuota_hora=cuota_hora,
        minutos_cortesia=0,
        fraccion_minutos=FRACCION_MINUTOS,
        minutos_tolerancia=0,
        cobro_minimo=cuota_hora,
        tope_diario=tope_diario,
    )


@dataclass(frozen=True)
class CobroRenta:
    """Lo que cuesta una renta en un instante dado, con su desglose."""

    minutos: int
    cotizacion: Cotizacion

    @property
    def importe(self) -> Decimal:
        return self.cotizacion.importe

    def desglose(self) -> dict:
        return {"regla": "locker", **self.cotizacion.desglose()}


def cotizar_renta(
    *, entrada: datetime, salida: datetime, parametros: ParametrosTarifa
) -> CobroRenta:
    """
    Importe de una renta entre `entrada` y `salida`.

    Los segundos se truncan, como en todo cobro: un minuto que no transcurrió
    por completo no se cobra.
    """
    minutos = minutos_transcurridos(entrada, salida)
    return CobroRenta(minutos=minutos, cotizacion=cotizar(minutos, parametros))
