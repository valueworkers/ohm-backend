"""Import the product JSON format into catalog resources."""
from decimal import Decimal

from django.db import transaction
from rest_framework import serializers

from .models import Resource, ResourceCategory, ResourceVariant, VenueStock


class StrictSerializer(serializers.Serializer):
    def to_internal_value(self, data):
        if not isinstance(data, dict):
            raise serializers.ValidationError("Expected an object.")
        unknown = set(data) - set(self.fields)
        if unknown:
            raise serializers.ValidationError({key: "Unknown field." for key in sorted(unknown)})
        return super().to_internal_value(data)


class InventorySerializer(StrictSerializer):
    quantity = serializers.IntegerField(min_value=0, allow_null=True)
    status = serializers.ChoiceField(choices=["InStock", "OutOfStock"], allow_null=True)


class ColorSerializer(StrictSerializer):
    name = serializers.CharField(max_length=200)
    hex = serializers.RegexField(r"^#[0-9a-fA-F]{6}$")


class OptionSerializer(StrictSerializer):
    name = serializers.CharField(max_length=200)
    type = serializers.ChoiceField(choices=["COLOR", "DROP_DOWN"])
    values = serializers.ListField(child=serializers.JSONField(), allow_empty=False)

    def validate(self, attrs):
        field = ColorSerializer if attrs["type"] == "COLOR" else None
        seen = set()
        for value in attrs["values"]:
            if field:
                child = field(data=value)
                child.is_valid(raise_exception=True)
                name = child.validated_data["name"]
            else:
                if not isinstance(value, str) or not value.strip():
                    raise serializers.ValidationError("Dropdown values must be nonempty strings.")
                name = value
            if name.casefold() in seen:
                raise serializers.ValidationError("Duplicate option value.")
            seen.add(name.casefold())
        return attrs


class DiscountSerializer(StrictSerializer):
    mode = serializers.ChoiceField(choices=["PERCENT", "AMOUNT"])
    value = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=0)

    def validate(self, attrs):
        if attrs["mode"] == "PERCENT" and attrs["value"] > 100:
            raise serializers.ValidationError("Percentage cannot exceed 100.")
        return attrs


class InfoSerializer(StrictSerializer):
    title = serializers.CharField(max_length=200)
    description = serializers.CharField()


class TextFieldSerializer(StrictSerializer):
    label = serializers.CharField(max_length=500)
    charLimit = serializers.IntegerField(min_value=1)
    mandatory = serializers.BooleanField()


class VariantSerializer(StrictSerializer):
    sku = serializers.CharField(max_length=100, allow_null=True)
    surcharge = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=0, allow_null=True)
    visible = serializers.BooleanField()
    inventory = InventorySerializer()
    options = serializers.DictField(child=serializers.JSONField())


class ProductSerializer(StrictSerializer):
    handleId = serializers.CharField(max_length=200)
    name = serializers.CharField(max_length=200)
    description = serializers.CharField(allow_blank=True)
    images = serializers.ListField(child=serializers.URLField(max_length=2000))
    collections = serializers.ListField(child=serializers.CharField(max_length=120))
    sku = serializers.CharField(max_length=100, allow_null=True)
    ribbon = serializers.CharField(allow_null=True, allow_blank=True)
    price = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=0)
    visible = serializers.BooleanField()
    discount = DiscountSerializer(allow_null=True)
    inventory = InventorySerializer()
    weight = serializers.DecimalField(max_digits=12, decimal_places=3, min_value=0, allow_null=True)
    cost = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=0, allow_null=True)
    brand = serializers.CharField(max_length=120, allow_blank=True)
    options = OptionSerializer(many=True)
    additionalInfo = InfoSerializer(many=True)
    customTextFields = TextFieldSerializer(many=True)
    variants = VariantSerializer(many=True)

    def validate(self, attrs):
        definitions = {}
        for option in attrs["options"]:
            name = option["name"]
            if name.casefold() in {n.casefold() for n in definitions}:
                raise serializers.ValidationError({"options": "Duplicate option name."})
            definitions[name] = option["values"]
        combinations = set()
        for variant in attrs["variants"]:
            values = variant["options"]
            if set(values) != set(definitions):
                raise serializers.ValidationError({"variants": "Each variant must specify every declared option."})
            indices = []
            for name, allowed in definitions.items():
                if values[name] not in allowed:
                    raise serializers.ValidationError({"variants": f"Invalid value for {name}."})
                indices.append(allowed.index(values[name]))
            if tuple(indices) in combinations:
                raise serializers.ValidationError({"variants": "Duplicate option combination."})
            combinations.add(tuple(indices))
            if attrs["price"] + (variant["surcharge"] or 0) >= Decimal("100000000"):
                raise serializers.ValidationError({"variants": "Variant price exceeds supported range."})
        discount = attrs["discount"]
        if discount and discount["mode"] == "AMOUNT" and discount["value"] > attrs["price"]:
            raise serializers.ValidationError({"discount": "Discount exceeds price."})
        return attrs


def json_metadata(product):
    # DRF validated decimal values are converted to strings for JSONField.
    import json
    from django.core.serializers.json import DjangoJSONEncoder
    return json.loads(json.dumps(product, cls=DjangoJSONEncoder))


@transaction.atomic
def import_products(products):
    """Create a batch atomically. Existing handles and SKUs are rejected."""
    handles = set()
    skus = set()
    for product in products:
        handle = product["handleId"].casefold()
        if handle in handles:
            raise serializers.ValidationError({"handleId": "Duplicate handle in batch."})
        handles.add(handle)
        for sku in [product["sku"], *(v["sku"] for v in product["variants"])]:
            if sku:
                key = sku.casefold()
                if key in skus:
                    raise serializers.ValidationError({"sku": f"Duplicate SKU: {sku}."})
                skus.add(key)
    if Resource.objects.filter(external_handle__in=[p["handleId"] for p in products]).exists():
        raise serializers.ValidationError({"handleId": "A handle already exists."})
    # Compare case-insensitively, including parent SKUs stored in metadata.
    if any(h.casefold() in handles for h in Resource.objects.exclude(external_handle=None).values_list("external_handle", flat=True)):
        raise serializers.ValidationError({"handleId": "A handle already exists."})
    if any(s.casefold() in skus for s in ResourceVariant.objects.values_list("sku", flat=True).iterator()):
        raise serializers.ValidationError({"sku": "A SKU already exists."})
    for metadata in Resource.objects.exclude(external_handle=None).values_list("import_metadata", flat=True).iterator():
        if (metadata.get("sku") or "").casefold() in skus:
            raise serializers.ValidationError({"sku": "A parent SKU already exists."})
    ids = []
    for product in products:
        collections = product["collections"]
        category = None
        if collections:
            category, _ = ResourceCategory.objects.get_or_create(name=collections[0])
        resource = Resource.objects.create(
            external_handle=product["handleId"], name=product["name"],
            description=product["description"], brand=product["brand"],
            category=collections[0] if collections else "", category_ref=category,
            rent_price_per_unit_per_day=product["price"], is_active=product["visible"],
            import_metadata=json_metadata(product),
        )
        ids.append(resource.pk)
        variants = product["variants"]
        if not variants:
            variant = ResourceVariant(resource=resource, price=product["price"], is_active=product["visible"])
            if product["sku"]:
                variant.sku = product["sku"]
            variant.save()
            inventory = product["inventory"]
            quantity = inventory["quantity"]
            if quantity is not None:
                VenueStock.objects.create(resource=resource, physical_quantity=quantity)
        else:
            for item in variants:
                values = {key: value["name"] if isinstance(value, dict) else value
                          for key, value in item["options"].items()}
                variant = ResourceVariant(
                    resource=resource, option_values=values,
                    price=product["price"] + (item["surcharge"] or 0),
                    is_active=product["visible"] and item["visible"],
                )
                if item["sku"]:
                    variant.sku = item["sku"]
                variant.save()
                quantity = item["inventory"]["quantity"]
                if quantity is not None:
                    VenueStock.objects.create(resource=resource, variant=variant, physical_quantity=quantity)
    return ids


def build_resource_json_template():
    """Return an XLSX workbook with one product per row."""
    import json
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    example = {
        "handleId": "Product_1",
        "name": "Sunglasses",
        "description": "Great sunglasses to protect your eyes against the sun",
        "images": ["https://example.com/sunglasses.jpg"],
        "collections": ["Sunglasses", "Eyewear"],
        "sku": "ab12",
        "ribbon": "sale",
        "price": 18.99,
        "visible": False,
        "discount": {"mode": "PERCENT", "value": 10},
        "inventory": {"quantity": 100, "status": None},
        "weight": 5,
        "cost": None,
        "brand": "Nice",
        "options": [],
        "additionalInfo": [{"title": "Return and Refund Policy", "description": "Return policy"}],
        "customTextFields": [{"label": "Engraving", "charLimit": 500, "mandatory": True}],
        "variants": [],
    }
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Products"
    sheet.append(list(example))
    sheet.append([
        json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else value
        for value in example.values()
    ])
    sheet.freeze_panes = "B2"
    sheet.auto_filter.ref = sheet.dimensions
    for column in sheet.columns:
        header = column[0]
        header.font = Font(bold=True, color="FFFFFF")
        header.fill = PatternFill("solid", fgColor="245575")
        sheet.column_dimensions[get_column_letter(header.column)].width = min(65, max(18, len(str(column[1].value)) + 2, len(header.value) + 2))
    guide = workbook.create_sheet("Instructions")
    for row in [
        ["Resource import template"],
        ["One product per row in Products. Keep the header names unchanged."],
        ["Replace or delete the example row before use."],
        ["Use JSON syntax in images, collections, discount, inventory, options, additionalInfo, customTextFields and variants."],
        ['Example inventory: {"quantity": 25, "status": null}'],
        ['Example options: [{"name":"Size","type":"DROP_DOWN","values":["small","large"]}]'],
        ['Example variants: [{"sku":"SKU-1","surcharge":null,"visible":true,"inventory":{"quantity":25,"status":null},"options":{"Size":"small"}}]'],
        ["Use true or false for visible. Leave nullable cells blank for null."],
        ["Handles and SKUs must be unique. Stock is unassigned to a venue."],
        ["The bulk-import endpoint currently accepts JSON. Convert each row to a JSON object before posting."],
    ]:
        guide.append(row)
    guide.column_dimensions["A"].width = 120
    guide["A1"].font = Font(bold=True, size=14)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
