import json
from decimal import Decimal, InvalidOperation

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_POST

from erp.models import Material
from .models import MaterialLot, StockTransaction


def _serialize_lot(lot):
    status_map = {
        MaterialLot.Status.QUARANTINE: "Pending QC",
        MaterialLot.Status.APPROVED: "Approved",
        MaterialLot.Status.REJECTED: "Rejected",
        MaterialLot.Status.CONSUMED: "Dispatched",
        MaterialLot.Status.EXPIRED: "Rejected",
    }
    return {
        "id": lot.lot_number,
        "material": lot.material.name,
        "material_id": lot.material_id,
        "supplier": lot.supplier_lot or "—",
        "qty": float(lot.qty_available),
        "qty_received": float(lot.qty_received),
        "unit": getattr(lot.material, "uom", "kg"),
        "barcode": str(lot.qr_uuid),
        "status": status_map.get(lot.status, "Pending QC"),
        "raw_status": lot.status,
        "receivedAt": lot.received_at.strftime("%Y-%m-%d %H:%M"),
        "updatedAt": lot.received_at.strftime("%Y-%m-%d %H:%M"),
        "qcNotes": lot.lims_sample_ref or "",
        "qcAnalyst": "",
        "rejectionReason": "Rejected by QC / LIMS" if lot.status == MaterialLot.Status.REJECTED else "",
        "rtvStatus": "Hold in Cage B" if lot.status == MaterialLot.Status.REJECTED else "",
        "dispatchedAt": "",
        "dispatchedTo": "",
    }


def _serialize_logs():
    logs = []
    txs = StockTransaction.objects.select_related("lot", "performed_by")[:20]
    for tx in txs:
        t_type = (
            "approved" if tx.tx_type == StockTransaction.TxType.ADJUST
            else "rejected" if tx.tx_type == StockTransaction.TxType.REJECT
            else "dispatch" if tx.tx_type in (StockTransaction.TxType.DISPATCH, StockTransaction.TxType.ISSUE)
            else "wifi"
        )
        logs.append({
            "time": tx.timestamp.strftime("%H:%M"),
            "type": t_type,
            "text": f"{tx.get_tx_type_display()}: {tx.lot.lot_number} ({tx.qty}) by {tx.performed_by.username}",
        })
    return logs


@login_required
def dashboard(request):
    lots = MaterialLot.objects.select_related("material").all()
    materials = list(Material.objects.values("id", "name", "code"))
    return render(
        request,
        "wms/dashboard.html",
        {
            "lots_json": json.dumps([_serialize_lot(l) for l in lots]),
            "logs_json": json.dumps(_serialize_logs()),
            "materials_json": json.dumps(materials),
        },
    )


@login_required
@require_POST
def api_receive_lot(request):
    data = json.loads(request.body)
    lot_id = (data.get("lot_id") or "").strip()
    material_id = data.get("material_id")
    supplier_lot = (data.get("supplier") or "").strip()
    raw_qty = str(data.get("qty") or "0")

    try:
        qty = Decimal(raw_qty)
        if qty <= 0:
            raise InvalidOperation
    except InvalidOperation:
        return JsonResponse({"ok": False, "error": "Invalid quantity."}, status=400)

    if MaterialLot.objects.filter(lot_number=lot_id).exists():
        return JsonResponse({"ok": False, "error": f"Lot {lot_id} already exists."}, status=400)

    material = Material.objects.filter(id=material_id).first() or Material.objects.first()
    if not material:
        return JsonResponse({"ok": False, "error": "No Material found in ERP. Add one in Admin first."}, status=400)

    with transaction.atomic():
        lot = MaterialLot.objects.create(
            lot_number=lot_id,
            material=material,
            supplier_lot=supplier_lot,
            qty_received=qty,
            qty_available=qty,
            bin_location="Q-ZONE-01",
            status=MaterialLot.Status.QUARANTINE,
            received_by=request.user,
        )
        StockTransaction.objects.create(
            lot=lot,
            tx_type=StockTransaction.TxType.RECEIPT,
            qty=qty,
            reference=lot_id,
            reason="Received via Syscon WMS Wi-Fi UI",
            performed_by=request.user,
        )

    return JsonResponse({"ok": True, "lot": _serialize_lot(lot), "logs": _serialize_logs()})


@login_required
@require_POST
def api_qc_decision(request):
    data = json.loads(request.body)
    lot_id = (data.get("lot_id") or "").strip()
    decision = data.get("decision")  # "Approved" or "Rejected"
    notes = (data.get("notes") or "").strip()

    lot = MaterialLot.objects.select_related("material").filter(lot_number=lot_id).first()
    if not lot:
        return JsonResponse({"ok": False, "error": "Lot not found."}, status=404)

    with transaction.atomic():
        if decision == "Approved":
            lot.status = MaterialLot.Status.APPROVED
            tx_type = StockTransaction.TxType.ADJUST
        elif decision == "Rejected":
            lot.status = MaterialLot.Status.REJECTED
            lot.bin_location = "REJ-CAGE-01"
            tx_type = StockTransaction.TxType.REJECT
        else:
            return JsonResponse({"ok": False, "error": "Invalid decision."}, status=400)

        if notes:
            lot.lims_sample_ref = notes[:80]
        lot.save(update_fields=["status", "bin_location", "lims_sample_ref"])

        StockTransaction.objects.create(
            lot=lot,
            tx_type=tx_type,
            qty=lot.qty_available,
            reference=lot.lims_sample_ref or lot.lot_number,
            reason=f"LIMS/QC Decision: {decision}",
            performed_by=request.user,
        )

    return JsonResponse({"ok": True, "lot": _serialize_lot(lot), "logs": _serialize_logs()})


@login_required
@require_POST
def api_dispatch(request):
    data = json.loads(request.body)
    code = (data.get("code") or "").strip()
    dest = (data.get("destination") or "Production Floor").strip()

    lot = MaterialLot.objects.select_related("material").filter(lot_number__iexact=code).first()
    if not lot:
        try:
            lot = MaterialLot.objects.select_related("material").filter(qr_uuid=code).first()
        except Exception:
            lot = None

    if not lot:
        return JsonResponse({"ok": False, "error": f'Barcode/Lot "{code}" not found in WMS.'}, status=404)

    if lot.status != MaterialLot.Status.APPROVED:
        return JsonResponse({
            "ok": False,
            "blocked": True,
            "status": lot.get_status_display(),
            "error": f"{lot.lot_number} is {lot.get_status_display()}. Only Approved lots may be dispatched!",
        }, status=403)

    if lot.expiry_date and lot.expiry_date <= timezone.localdate():
        return JsonResponse({
            "ok": False,
            "blocked": True,
            "status": "Expired",
            "error": f"{lot.lot_number} expired on {lot.expiry_date}.",
        }, status=403)

    with transaction.atomic():
        qty = lot.qty_available
        lot.qty_available = Decimal("0")
        lot.status = MaterialLot.Status.CONSUMED
        lot.save(update_fields=["qty_available", "status"])

        StockTransaction.objects.create(
            lot=lot,
            tx_type=StockTransaction.TxType.DISPATCH,
            qty=qty,
            reference=dest,
            reason="Verified & dispatched via Wi-Fi scanner",
            performed_by=request.user,
        )

    return JsonResponse({"ok": True, "lot": _serialize_lot(lot), "logs": _serialize_logs()})