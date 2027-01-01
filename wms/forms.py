from django import forms
from .models import MaterialLot


class MaterialLotForm(forms.ModelForm):
    class Meta:
        model = MaterialLot
        fields = [
            "lot_number",
            "material",
            "po_line",
            "supplier_lot",
            "qty_received",
            "mfg_date",
            "expiry_date",
            "bin_location",
            "lims_sample_ref",
        ]
        widgets = {
            "lot_number": forms.TextInput(attrs={"class": "wms-input", "placeholder": "e.g. LOT-2027-001"}),
            "material": forms.Select(attrs={"class": "wms-input"}),
            "po_line": forms.Select(attrs={"class": "wms-input"}),
            "supplier_lot": forms.TextInput(attrs={"class": "wms-input", "placeholder": "Supplier batch / lot #"}),
            "qty_received": forms.NumberInput(attrs={"class": "wms-input", "step": "0.001", "min": "0.001"}),
            "mfg_date": forms.DateInput(attrs={"class": "wms-input", "type": "date"}),
            "expiry_date": forms.DateInput(attrs={"class": "wms-input", "type": "date"}),
            "bin_location": forms.TextInput(attrs={"class": "wms-input", "placeholder": "Q-ZONE-01"}),
            "lims_sample_ref": forms.TextInput(attrs={"class": "wms-input", "placeholder": "Optional LIMS Sample ID"}),
        }