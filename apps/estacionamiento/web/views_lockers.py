"""
Vistas de la renta de lockers.

Mismo principio que el resto de la interfaz: la vista es delgada. Valida la
forma, llama al caso de uso de `services_lockers` y dibuja. No calcula
importes: salen del dominio, que delega en el motor de tarifas, de modo que lo
que la pantalla informa es exactamente lo que se cobra.

Permisos, con el criterio de las pensiones: cualquier operador renta y cobra;
el perfil administrativo cambia el precio, saca lockers de servicio y cancela
una renta sin cobrar, esto último con su contraseña.
"""
from __future__ import annotations

import logging

from django.contrib import messages
from django.contrib.auth import authenticate
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .. import services_caja, services_lockers
from ..domain.exceptions import ErrorDominio, LockerNoEncontrado, RentaNoEncontrada
from ..domain.lockers import COLUMNAS
from ..models import EstadoRenta
from .forms import (
    CapturaLockerForm,
    CobroLockerForm,
    ConfirmarClaveForm,
    MotivoConClaveForm,
    PrecioLockerForm,
    RentaLockerForm,
)
from .views import _atajos_para, _contexto_base, contexto_caja, pintar_caja, solo_administrativo

logger = logging.getLogger(__name__)


def _contexto(request) -> dict:
    contexto = _contexto_base(request)
    contexto["seccion"] = "lockers"
    return contexto


def _clave_correcta(request, clave: str) -> bool:
    return bool(authenticate(username=request.user.get_username(), password=clave))


def _puede_cobrar(contexto) -> bool:
    turno = contexto["turno_actual"]
    return turno is not None and not services_caja.exige_cierre_antes_de_cobrar(turno)


# --- Tablero -----------------------------------------------------------------


@login_required
@require_safe
def tablero(request):
    """
    El mueble completo, con el número de cada puerta donde está en la pared.

    La rejilla se dibuja con las mismas columnas que el mueble y en orden de
    número, de modo que el 8 queda debajo del 1 como en las puertas.
    """
    contexto = _contexto(request)
    filas = services_lockers.tablero()
    contexto.update(
        {
            "filas": filas,
            "conteos": services_lockers.conteos(filas),
            "columnas": COLUMNAS,
            "tarifa": services_lockers.tarifa_vigente_o_nada(),
        }
    )
    return render(request, "estacionamiento/lockers/tablero.html", contexto)


# --- Un locker ---------------------------------------------------------------


@login_required
@require_safe
def detalle(request, numero: int):
    """
    Lo que se puede hacer con un locker: rentarlo si está libre, cobrarlo si
    está en uso.

    El importe que se muestra es el de este instante; el cobro lo recalcula
    el servidor al confirmar, con la misma regla.
    """
    contexto = _contexto(request)
    try:
        locker = services_lockers.obtener_locker(numero)
    except LockerNoEncontrado as exc:
        messages.error(request, str(exc))
        return redirect("web:lockers")

    renta = services_lockers.renta_abierta_de(locker)
    contexto.update(
        {
            "locker": locker,
            "renta": renta,
            "tarifa": services_lockers.tarifa_vigente_o_nada(),
            "puede_cobrar": _puede_cobrar(contexto),
        }
    )
    if renta is not None:
        cobro = services_lockers.cotizar(renta)
        form = CobroLockerForm()
        # Solo una ayuda visual para el cambio estimado: el servidor recalcula.
        form.fields["pago_recibido"].widget.attrs["data-importe"] = str(cobro.importe)
        contexto.update(
            {
                "cobro": cobro,
                "form_cobro": form,
                "atajos": _atajos_para(cobro.importe),
                "form_cancelar": MotivoConClaveForm(auto_id="cancelar_%s"),
            }
        )
    else:
        contexto["form_renta"] = RentaLockerForm()
    return render(request, "estacionamiento/lockers/detalle.html", contexto)


def _primer_error(form, por_omision: str) -> str:
    """
    El primer error del formulario, en el orden de sus campos.

    La captura vuelve a la caja con un mensaje y no dibuja el formulario con
    errores, así que el mensaje debe decir cuál campo falló y por qué.
    """
    for campo in form.fields:
        errores = form.errors.get(campo)
        if errores:
            return errores[0]
    return por_omision


def _entregar(request, numero: int, datos: dict, *, si_falla):
    """
    Entrega el locker y lleva al comprobante; si no se puede, a `si_falla`.

    Una sola implementación para las dos entradas —el detalle del locker y la
    captura de la caja—: dos copias del mismo caso de uso acabarían con
    mensajes y redirecciones distintos para la misma operación.
    """
    try:
        renta = services_lockers.rentar(
            numero=numero,
            nombre=datos.get("nombre", ""),
            telefono=datos.get("telefono", ""),
            operador=request.user,
        )
    except ErrorDominio as exc:
        messages.error(request, str(exc))
        return si_falla
    messages.success(
        request, f"Locker {numero} entregado. Se cobra al recoger, por el tiempo usado."
    )
    # Redirección tras POST: recargar el comprobante no renta dos veces.
    return redirect("web:locker_renta", uuid=renta.uuid)


@login_required
@require_POST
def rentar(request, numero: int):
    form = RentaLockerForm(request.POST)
    if not form.is_valid():
        messages.error(request, _primer_error(form, "Revise los datos del cliente."))
        return redirect("web:locker", numero=numero)
    return _entregar(
        request,
        numero,
        form.cleaned_data,
        si_falla=redirect("web:locker", numero=numero),
    )


@login_required
@require_POST
def captura(request):
    """
    Rentar o cobrar un locker desde la caja, eligiendo su número.

    La misma lógica que la captura de placa: un campo, dos botones, y el
    servidor decide según el estado del locker. Lo que antes sería un error
    se resuelve ofreciendo lo que el operador seguramente quería:

    * «Rentar» un locker libre exige nombre de pila y teléfono; si falta o
      viene mal alguno, la caja se vuelve a dibujar con lo capturado y el
      error junto al campo. Con ambos, lo entrega y lleva al comprobante.
    * «Rentar» uno en uso no lo renta otra vez: casi siempre es el cliente que
      lo devuelve, así que se abre su cobro.
    * «Cobrar» uno en uso abre su cobro, con el importe de este instante.
    * «Cobrar» uno libre o fuera de servicio avisa que no hay nada que cobrar.

    El cobro se confirma en el detalle del locker, el mismo de la rejilla:
    informar el importe y cerrar la renta siguen siendo dos pasos.
    """
    volver = redirect("web:caja")
    form = CapturaLockerForm(
        request.POST,
        opciones=services_lockers.para_caja()["opciones"],
        auto_id="locker_%s",
    )
    if not form.is_valid():
        messages.error(request, _primer_error(form, "Revise la captura del locker."))
        return volver

    numero = form.cleaned_data["numero"]
    accion = request.POST.get("accion")
    if accion not in ("rentar", "cobrar"):
        messages.error(request, "Acción no reconocida.")
        return volver

    try:
        locker = services_lockers.obtener_locker(numero)
    except LockerNoEncontrado as exc:
        messages.error(request, str(exc))
        return volver
    renta = services_lockers.renta_abierta_de(locker)

    if accion == "rentar":
        if renta is None:
            if locker.activo and not form.exigir_datos_del_cliente():
                # Se vuelve a dibujar la caja con lo capturado y el error junto
                # al campo: redirigir obligaría a teclear todo otra vez por un
                # dígito de más en el teléfono.
                contexto = contexto_caja(request)
                contexto["form_locker"] = form
                return pintar_caja(request, contexto, status=400)
            return _entregar(request, numero, form.cleaned_data, si_falla=volver)
        messages.info(
            request,
            f"El locker {numero} está en uso desde las "
            f"{timezone.localtime(renta.entrada_en):%H:%M}. "
            "Si lo están devolviendo, cobre aquí.",
        )
        return redirect("web:locker", numero=numero)

    if renta is None:
        situacion = "está libre" if locker.activo else "está fuera de servicio"
        messages.error(request, f"El locker {numero} {situacion}: no hay renta que cobrar.")
        return volver
    return redirect("web:locker", numero=numero)


@login_required
@require_POST
def cobrar(request, uuid):
    try:
        renta = services_lockers.obtener_renta(uuid)
    except RentaNoEncontrada as exc:
        messages.error(request, str(exc))
        return redirect("web:lockers")
    form = CobroLockerForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Revise el pago capturado.")
        return redirect("web:locker", numero=renta.locker.numero)
    try:
        renta = services_lockers.cobrar(
            uuid=renta.uuid,
            pago_recibido=form.cleaned_data.get("pago_recibido"),
            operador=request.user,
        )
    except ErrorDominio as exc:
        messages.error(request, str(exc))
        return redirect("web:locker", numero=renta.locker.numero)
    return redirect("web:locker_renta", uuid=renta.uuid)


@login_required
@require_safe
def comprobante(request, uuid):
    """
    Comprobante de la renta: al entregar, con el código y la hora; al cobrar,
    con el tiempo, el importe y el cambio.

    Es lo que el cliente puede pedir ante una aclaración.
    """
    try:
        renta = services_lockers.obtener_renta(uuid)
    except RentaNoEncontrada as exc:
        messages.error(request, str(exc))
        return redirect("web:lockers")
    contexto = _contexto(request)
    contexto["renta"] = renta
    if renta.estado == EstadoRenta.ABIERTA:
        contexto["cobro"] = services_lockers.cotizar(renta)
    return render(request, "estacionamiento/lockers/comprobante.html", contexto)


@login_required
@solo_administrativo
@require_POST
def cancelar(request, uuid):
    try:
        renta = services_lockers.obtener_renta(uuid)
    except RentaNoEncontrada as exc:
        messages.error(request, str(exc))
        return redirect("web:lockers")
    form = MotivoConClaveForm(request.POST)
    if not form.is_valid():
        messages.error(request, "La cancelación requiere el motivo y su contraseña.")
    elif not _clave_correcta(request, form.cleaned_data["clave"]):
        messages.error(request, "Contraseña incorrecta. La renta sigue en uso.")
    else:
        try:
            services_lockers.cancelar(
                uuid=renta.uuid, motivo=form.cleaned_data["motivo"], operador=request.user
            )
        except ErrorDominio as exc:
            messages.error(request, str(exc))
        else:
            messages.warning(
                request, f"Renta del locker {renta.locker.numero} cancelada sin cobro."
            )
            return redirect("web:lockers")
    return redirect("web:locker", numero=renta.locker.numero)


@login_required
@solo_administrativo
@require_POST
def servicio(request, numero: int):
    """Saca un locker de servicio o lo devuelve. Sin efecto económico."""
    # Solo los dos valores que mandan los botones del detalle: un envío sin el
    # campo o con otro valor no debe sacar de servicio un locker por omisión.
    valor = request.POST.get("activo")
    if valor not in ("0", "1"):
        messages.error(request, "Acción no reconocida.")
        return redirect("web:locker", numero=numero)
    activo = valor == "1"
    try:
        services_lockers.cambiar_servicio(numero=numero, activo=activo, operador=request.user)
    except ErrorDominio as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            f"Locker {numero} {'de vuelta en servicio' if activo else 'fuera de servicio'}.",
        )
    return redirect("web:locker", numero=numero)


# --- Precio ------------------------------------------------------------------


@login_required
@solo_administrativo
@require_http_methods(["GET", "POST"])
def precio(request):
    """
    Cambio del precio de los lockers, con contraseña en el mismo envío.

    Las rentas abiertas conservan el precio con que se entregaron; el nuevo
    rige desde la siguiente renta.
    """
    contexto = _contexto(request)
    contexto["seccion"] = "tarifa"
    vigente = services_lockers.tarifa_vigente_o_nada()
    contexto["tarifa"] = vigente
    form = PrecioLockerForm(
        request.POST or None,
        initial=(
            {"cuota_hora": vigente.cuota_hora, "tope_diario": vigente.tope_diario}
            if vigente
            else {}
        ),
    )
    form_clave = ConfirmarClaveForm(request.POST or None)

    if request.method == "POST":
        if not form.is_valid():
            messages.error(request, "Revise el precio capturado.")
        elif not form_clave.is_valid() or not _clave_correcta(
            request, form_clave.cleaned_data["clave"]
        ):
            messages.error(request, "Contraseña incorrecta. El precio no cambió.")
        else:
            try:
                tarifa = services_lockers.cambiar_precio(
                    cuota_hora=form.cleaned_data["cuota_hora"],
                    tope_diario=form.cleaned_data.get("tope_diario"),
                    operador=request.user,
                )
            except ErrorDominio as exc:
                messages.error(request, str(exc))
            else:
                messages.success(
                    request,
                    f"Los lockers quedaron en ${tarifa.cuota_hora:,.2f} la hora. Las "
                    "rentas ya entregadas conservan el precio con que se rentaron.",
                )
                return redirect("web:tarifa")

    contexto["form"] = form
    contexto["form_clave"] = ConfirmarClaveForm()
    return render(request, "estacionamiento/lockers/precio.html", contexto)
