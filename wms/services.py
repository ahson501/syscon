from django.db import transaction
from erp.models import PurchaseOrder
from .models import MaterialLot, StockTransaction


@transaction.atomic
def receive_material_lot(
    *,
    po_line,
    lot_number,
    supplier_lot,
    qty_received,
    mfg_date,
    expiry_date,
    bin_location,
    user,
):
    po = po_line.purchase_order
    if not po.supplier.is_valid_approved:
        raise ValueError(f"Supplier {po.supplier.name} is not approved or GMP approval has expired.")

    initial_status = (
        MaterialLot.Status.QUARANTINE
        if po_line.material.requires_qc
        else MaterialLot.Status.APPROVED
    )

    lot = MaterialLot(
        lot_number=lot_number,
        material=po_line.material,
        po_line=po_line,
        supplier_lot=supplier_lot,
        qty_received=qty_received,
        qty_available=qty_received,
        mfg_date=mfg_date,
        expiry_date=expiry_date,
        bin_location=bin_location,
        status=initial_status,
        received_by=user,
    )
    lot.full_clean()
    lot.save()

    # Immutable ledger entry
    StockTransaction.objects.create(
        lot=lot,
        tx_type=StockTransaction.TxType.RECEIPT,
        qty=qty_received,
        reference=po.po_number,
        reason='Initial goods receipt into quarantine' if initial_status == MaterialLot.Status.QUARANTINE else 'Direct receipt (no QC required)',
        performed_by=user,
    )

    # Update PO line & PO header status
    po_line.qty_received += qty_received
    po_line.save(update_fields=['qty_received'])

    all_received = all(line.qty_pending == 0 for line in po.lines.all())
    po.status = PurchaseOrder.Status.RECEIVED if all_received else PurchaseOrder.Status.PARTIAL
    po.save(update_fields=['status'])

    return lot

from .models import FinishedGoodsStock, DispatchOrder


@transaction.atomic
def dispatch_finished_goods(*, dispatch_number, customer_name, product, qty_requested, user, customer_address='', notes=''):
    """FEFO dispatch: picks the earliest-expiring available released batch."""
    stock = (
        FinishedGoodsStock.objects
        .select_for_update()
        .filter(product=product, qty_available__gte=qty_requested)
        .order_by('expiry_date')
        .first()
    )
    if not stock:
        raise ValueError(f"No single available batch of {product.name} has {qty_requested} units in stock.")

    dispatch = DispatchOrder(
        dispatch_number=dispatch_number,
        customer_name=customer_name,
        customer_address=customer_address,
        finished_stock=stock,
        qty_dispatched=qty_requested,
        dispatched_by=user,
        notes=notes,
    )
    dispatch.full_clean()
    dispatch.save()

    stock.qty_available -= qty_requested
    stock.save(update_fields=['qty_available'])
    return dispatch


def get_batch_genealogy(batch_number):
    """Full backward (supplier/raw lot) and forward (customer) traceability."""
    stock = FinishedGoodsStock.objects.select_related(
        'batch_release__batch_record__production_order',
        'batch_release__coa',
        'product',
    ).get(batch_number=batch_number)

    batch_record = stock.batch_release.batch_record
    raw_materials = [
        {
            'material': d.material_lot.material.name,
            'lot_number': d.material_lot.lot_number,
            'supplier_lot': d.material_lot.supplier_lot,
            'supplier': d.material_lot.po_line.purchase_order.supplier.name if d.material_lot.po_line else '—',
            'po_number': d.material_lot.po_line.purchase_order.po_number if d.material_lot.po_line else '—',
            'actual_qty': d.actual_qty,
        }
        for d in batch_record.dispensings.select_related('material_lot__material', 'material_lot__po_line__purchase_order__supplier')
    ]
    dispatches = list(stock.dispatches.values('dispatch_number', 'customer_name', 'qty_dispatched', 'dispatched_at'))

    return {
        'batch_number': stock.batch_number,
        'product': stock.product.name,
        'coa': stock.batch_release.coa.coa_number if stock.batch_release.coa else None,
        'qty_available': stock.qty_available,
        'raw_materials': raw_materials,
        'dispatches': dispatches,
    }