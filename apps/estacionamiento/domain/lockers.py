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
los parámetros que el motor ya entiende —cuota por hora y tope diario— y con la
misma regla de cobro que el negocio definió para la motocicleta, que también
cuesta $10 la hora:

* Nunca se cobra menos de una hora ($10): el locker se ocupa aunque sea un
  rato, y ese es el precio mínimo exhibido.
* Pasada cada hora cumplida hay 15 minutos de tolerancia: dentro de ellos se
  cobra el tiempo real; al rebasarlos, la hora completa.
* Nunca más de $25 por cada día (24 horas) iniciado: a partir de la tercera
  hora el cliente ya paga el día completo, y no más.
* Devuelto dentro del primer minuto no se cobra: es la misma regla del motor
  para cualquier estancia de cero minutos completos, y es lo que corresponde
  a quien se arrepiente frente a la caja.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from .exceptions import ErrorConfiguracion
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
MINUTOS_TOLERANCIA = 15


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

    El cobro mínimo es una hora y la tolerancia la del negocio. Se derivan de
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
        fraccion_minutos=1,
        minutos_tolerancia=MINUTOS_TOLERANCIA,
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
