"""
Qué tarifa exhibe el boleto de un folio.

El archivo se llamaba así porque construía la «instantánea» que la caja local
enviaba a la nube. Esa publicación se retiró con la arquitectura que la
justificaba; lo que queda es la regla que decide qué precio se muestra, y
vive aparte porque tiene efecto económico: la usan la vista pública y la
presentación del boleto, y si cada una la resolviera por su cuenta, el mismo
boleto podría mostrar precios distintos según por dónde se consultara.
"""
from __future__ import annotations

from decimal import Decimal


def parametros_exhibidos(folio):
    """
    Parámetros tarifarios que debe mostrar el boleto de este folio.

    Se toman de la copia grabada en el folio cuando ya está liquidado, y de la
    tarifa vigente al ingresar cuando sigue abierto. El orden no es arbitrario:
    en un folio cerrado, esa copia es la que justifica el importe cobrado, y es
    la que debe poder exhibirse ante una aclaración.

    `folio.tarifa` es seguro como fotografía del precio exhibido mientras el
    folio está abierto: el cuadro tarifario es inmutable —un cambio de precio
    crea una tarifa nueva y desactiva la anterior, nunca edita la existente—,
    de modo que esa referencia sigue describiendo lo que el cliente vio al
    entrar aunque el precio haya subido después.

    Vive aquí, y no repetida en cada lector, porque es una regla con efecto
    económico: la usan la vista pública y la presentación del boleto, y si
    divergieran, el mismo boleto mostraría precios distintos según por dónde
    se consultara.
    """
    from apps.estacionamiento.domain.tarifas import ParametrosTarifa

    if folio.tarifa_cuota_hora is not None:
        return ParametrosTarifa(
            cuota_hora=folio.tarifa_cuota_hora,
            minutos_cortesia=folio.tarifa_minutos_cortesia or 0,
            fraccion_minutos=folio.tarifa_fraccion_minutos or 1,
            minutos_tolerancia=folio.tarifa_minutos_tolerancia or 0,
            cobro_minimo=folio.tarifa_cobro_minimo or Decimal("0.00"),
            tope_diario=folio.tarifa_tope_diario,
        )

    return folio.tarifa.a_parametros()
