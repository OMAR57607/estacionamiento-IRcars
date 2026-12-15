"""
Excepciones del dominio.

Son independientes de HTTP y de Django a propósito: el dominio expresa qué
regla de negocio se violó, y la capa de interfaz decide cómo traducirlo a un
código de respuesta. Así el mismo núcleo sirve a la API, a un panel de caja o
a un controlador de hardware.
"""


class ErrorDominio(Exception):
    """Raíz de la jerarquía. Permite capturar cualquier error de negocio."""


class ErrorConfiguracion(ErrorDominio):
    """Parámetros de tarifa inconsistentes o ausentes."""


class SinCajonesDisponibles(ErrorDominio):
    """No existe cajón libre del tipo solicitado."""


class VehiculoYaDentro(ErrorDominio):
    """La placa tiene un folio abierto: no puede registrarse una segunda entrada."""


class FolioNoEncontrado(ErrorDominio):
    """El folio indicado no existe."""


class FolioYaCerrado(ErrorDominio):
    """El folio ya fue liquidado y cerrado; no admite nuevas operaciones."""


class PagoInsuficiente(ErrorDominio):
    """El monto recibido es menor al importe a cobrar."""


# --- Control de caja --------------------------------------------------------


class TurnoYaAbierto(ErrorDominio):
    """El operador ya tiene un turno abierto; no puede abrir un segundo."""


class SinTurnoAbierto(ErrorDominio):
    """
    No hay turno abierto para cobrar.

    Cobrar sin turno dejaría el ingreso fuera de todo corte: es una fuga de
    control, no una molestia administrativa.
    """


class TurnoYaCerrado(ErrorDominio):
    """El turno ya fue cortado y no admite nuevas operaciones."""


class TurnoConFoliosAbiertos(ErrorDominio):
    """
    Se intenta cerrar un turno que dejó folios sin cobrar.

    Es una advertencia de control: esos vehículos siguen dentro y su cobro
    caería en el turno siguiente, distorsionando ambos cortes.
    """


class AjusteNoAplicable(ErrorDominio):
    """
    Se intenta ajustar un corte que no admite corrección.

    Cubre tres casos distintos con una misma consecuencia: el turno todavía
    está abierto —no hay corte que corregir, basta con cerrarlo bien—, el
    ajuste no cambia ninguna cifra —no es una corrección, es ruido en la
    bitácora— o la justificación no explica nada. Un ajuste de caja sin
    motivo escrito es indistinguible de un faltante encubierto.
    """


# --- Pensiones ---------------------------------------------------------------


class PlanNoConfigurado(ErrorDominio):
    """No hay precio de pensión vigente: no se puede dar de alta ni cobrar."""


class PensionYaExiste(ErrorDominio):
    """
    La placa ya tiene una pensión activa.

    Dos pensiones activas para la misma placa dejarían sin respuesta la
    pregunta que se hace en cada entrada —¿está cubierta?— y partirían los
    pagos del cliente entre dos registros.
    """


class PensionNoEncontrada(ErrorDominio):
    """No existe la pensión solicitada."""


class PensionDeBaja(ErrorDominio):
    """La pensión fue dada de baja y no admite cobros ni cambios."""


class PagoNoCancelable(ErrorDominio):
    """
    El pago ya no puede cancelarse.

    Solo se cancela el último pago de una pensión y mientras su turno siga
    abierto. Un pago cuyo turno ya se cortó forma parte de un corte firmado:
    si estaba mal, se corrige con un ajuste del corte, no borrándolo.
    """


# --- Lockers -----------------------------------------------------------------


class TarifaLockerNoConfigurada(ErrorDominio):
    """No hay precio de locker vigente: no se puede rentar ni cobrar."""


class LockerNoEncontrado(ErrorDominio):
    """No existe el locker con ese número."""


class LockerNoDisponible(ErrorDominio):
    """
    El locker no se puede rentar: está ocupado o fuera de servicio.

    Dos rentas abiertas sobre el mismo locker dejarían a dos clientes con
    derecho al mismo espacio y partirían el cobro sin forma de saber cuál vale.
    """


class RentaNoEncontrada(ErrorDominio):
    """No existe la renta de locker solicitada."""


class RentaYaCerrada(ErrorDominio):
    """La renta ya se cobró o se canceló y no admite otro movimiento."""


class NombreDePilaNoValido(ErrorDominio):
    """
    Lo capturado como nombre de pila no lo parece: lleva números o signos, o
    excede el largo de un nombre.
    """


class TelefonoNoValido(ErrorDominio):
    """El teléfono capturado no es un número de 10 dígitos."""
