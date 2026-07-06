# apps/catalog/templates.py
#
# Template presets — the SINGLE backend source of truth for what a new
# catalog starts with. Templates only pre-fill fields + card slots; after
# creation the user edits freely. Keep field `key`s stable: item values and
# card_slots reference them, and the frontend uses them as opaque ids.
#
# Mirrors frontend/src/features/catalog/catalogData.js TEMPLATES (which keeps
# only the presentation half: labels, preview line, link label).

TEMPLATES = {
    "real_estate": {
        "label": "Real estate",
        "link_label": "View project",
        "fields": [
            {"key": "image",      "name": "Image",        "desc": "Project photo",         "type": "image",  "filterable": False, "show_on_card": True},
            {"key": "name",       "name": "Project name", "desc": "Card title",            "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "developer",  "name": "Developer",    "desc": "Card subtitle",         "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "price",      "name": "Price",        "desc": "₹ min / max",           "type": "range",  "filterable": True,  "show_on_card": True},
            {"key": "bhk",        "name": "BHK",          "desc": "Chip field",            "type": "choice", "filterable": True,  "show_on_card": True,
             "options": ["1 BHK", "2 BHK", "3 BHK", "4 BHK"]},
            {"key": "locality",   "name": "Locality",     "desc": "Chip field",            "type": "choice", "filterable": True,  "show_on_card": True, "options": []},
            {"key": "possession", "name": "Possession",   "desc": "Chip field",            "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "url",        "name": "Project URL",  "desc": "“View project” button", "type": "link", "filterable": False, "show_on_card": True},
        ],
        "card_slots": {
            "image": "image", "title": "name", "subtitle": "developer",
            "price": "price", "chip1": "bhk", "chip2": "locality",
            "chip3": "possession", "link": "url",
        },
    },
    "jewellery": {
        "label": "Jewellery",
        "link_label": "View product",
        "fields": [
            {"key": "image",    "name": "Image",        "desc": "Product photo",          "type": "image",  "filterable": False, "show_on_card": True},
            {"key": "name",     "name": "Product name", "desc": "Card title",             "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "brand",    "name": "Brand",        "desc": "Card subtitle",          "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "price",    "name": "Price",        "desc": "₹ min / max",            "type": "range",  "filterable": True,  "show_on_card": True},
            {"key": "metal",    "name": "Metal",        "desc": "Chip field",             "type": "choice", "filterable": True,  "show_on_card": True,
             "options": ["Gold", "Silver", "Diamond", "Platinum"]},
            {"key": "category", "name": "Category",     "desc": "Chip field",             "type": "choice", "filterable": True,  "show_on_card": True,
             "options": ["Ring", "Necklace", "Earrings", "Bangle"]},
            {"key": "occasion", "name": "Occasion",     "desc": "Chip field",             "type": "choice", "filterable": True,  "show_on_card": True,
             "options": ["Daily wear", "Wedding", "Festive"]},
            {"key": "url",      "name": "Product URL",  "desc": "“View product” button", "type": "link", "filterable": False, "show_on_card": True},
        ],
        "card_slots": {
            "image": "image", "title": "name", "subtitle": "brand",
            "price": "price", "chip1": "metal", "chip2": "category",
            "chip3": "occasion", "link": "url",
        },
    },
    "custom": {
        "label": "Custom",
        "link_label": "View item",
        "fields": [
            {"key": "image", "name": "Image",     "desc": "Item photo",  "type": "image", "filterable": False, "show_on_card": True},
            {"key": "name",  "name": "Item name", "desc": "Card title",  "type": "text",  "filterable": False, "show_on_card": True},
            {"key": "price", "name": "Price",     "desc": "min / max",   "type": "range", "filterable": True,  "show_on_card": True},
            {"key": "url",   "name": "Item URL",  "desc": "Card button", "type": "link",  "filterable": False, "show_on_card": True},
        ],
        "card_slots": {
            "image": "image", "title": "name", "subtitle": None,
            "price": "price", "chip1": None, "chip2": None,
            "chip3": None, "link": "url",
        },
    },
}

VALID_TEMPLATE_IDS = set(TEMPLATES.keys())
