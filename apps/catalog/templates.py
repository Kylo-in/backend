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
            {"key": "price",      "name": "Price",        "desc": "₹ min / max",           "type": "range",  "unit": {"symbol": "₹", "position": "prefix"}, "filterable": True,  "show_on_card": True},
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
            {"key": "price",    "name": "Price",        "desc": "₹ min / max",            "type": "range",  "unit": {"symbol": "₹", "position": "prefix"}, "filterable": True,  "show_on_card": True},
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
    "automobiles": {
        "label": "Automobiles",
        "link_label": "View vehicle",
        "fields": [
            {"key": "image",        "name": "Image",        "desc": "Vehicle photo",          "type": "image",  "filterable": False, "show_on_card": True},
            {"key": "name",         "name": "Model name",   "desc": "Card title",             "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "brand",        "name": "Brand",        "desc": "Card subtitle",          "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "price",        "name": "Price",        "desc": "₹ min / max",            "type": "range",  "unit": {"symbol": "₹", "position": "prefix"}, "filterable": True,  "show_on_card": True},
            {"key": "fuel",         "name": "Fuel type",    "desc": "Chip field",             "type": "choice", "filterable": True,  "show_on_card": True,
             "options": ["Petrol", "Diesel", "CNG", "Electric", "Hybrid"]},
            {"key": "body",         "name": "Body type",    "desc": "Chip field",             "type": "choice", "filterable": True,  "show_on_card": True,
             "options": ["Hatchback", "Sedan", "SUV", "MUV"]},
            {"key": "transmission", "name": "Transmission", "desc": "Chip field",             "type": "choice", "filterable": True,  "show_on_card": True,
             "options": ["Manual", "Automatic"]},
            {"key": "url",          "name": "Vehicle URL",  "desc": "“View vehicle” button",  "type": "link",   "filterable": False, "show_on_card": True},
        ],
        "card_slots": {
            "image": "image", "title": "name", "subtitle": "brand",
            "price": "price", "chip1": "fuel", "chip2": "body",
            "chip3": "transmission", "link": "url",
        },
    },
    "courses": {
        "label": "Courses & coaching",
        "link_label": "View course",
        "fields": [
            {"key": "image",     "name": "Image",       "desc": "Course banner",          "type": "image",  "filterable": False, "show_on_card": True},
            {"key": "name",      "name": "Course name", "desc": "Card title",             "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "institute", "name": "Institute",   "desc": "Card subtitle",          "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "price",     "name": "Fee",         "desc": "₹ min / max",            "type": "range",  "unit": {"symbol": "₹", "position": "prefix"}, "filterable": True,  "show_on_card": True},
            {"key": "mode",      "name": "Mode",        "desc": "Chip field",             "type": "choice", "filterable": True,  "show_on_card": True,
             "options": ["Online", "Offline", "Hybrid"]},
            {"key": "level",     "name": "Level",       "desc": "Chip field",             "type": "choice", "filterable": True,  "show_on_card": True,
             "options": ["Beginner", "Intermediate", "Advanced"]},
            {"key": "duration",  "name": "Duration",    "desc": "Chip field",             "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "url",       "name": "Course URL",  "desc": "“View course” button",   "type": "link",   "filterable": False, "show_on_card": True},
        ],
        "card_slots": {
            "image": "image", "title": "name", "subtitle": "institute",
            "price": "price", "chip1": "mode", "chip2": "level",
            "chip3": "duration", "link": "url",
        },
    },
    "travel": {
        "label": "Travel packages",
        "link_label": "View package",
        "fields": [
            {"key": "image",       "name": "Image",        "desc": "Destination photo",       "type": "image",  "filterable": False, "show_on_card": True},
            {"key": "name",        "name": "Package name", "desc": "Card title",              "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "operator",    "name": "Operator",     "desc": "Card subtitle",           "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "price",       "name": "Price",        "desc": "₹ min / max per person",  "type": "range",  "unit": {"symbol": "₹", "position": "prefix"}, "filterable": True,  "show_on_card": True},
            {"key": "destination", "name": "Destination",  "desc": "Chip field",              "type": "choice", "filterable": True,  "show_on_card": True, "options": []},
            {"key": "type",        "name": "Trip type",    "desc": "Chip field",              "type": "choice", "filterable": True,  "show_on_card": True,
             "options": ["Family", "Honeymoon", "Adventure", "Group"]},
            {"key": "duration",    "name": "Duration",     "desc": "Chip field, e.g. 5D/4N",  "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "url",         "name": "Package URL",  "desc": "“View package” button",   "type": "link",   "filterable": False, "show_on_card": True},
        ],
        "card_slots": {
            "image": "image", "title": "name", "subtitle": "operator",
            "price": "price", "chip1": "destination", "chip2": "type",
            "chip3": "duration", "link": "url",
        },
    },
    "services": {
        "label": "Services",
        "link_label": "Book now",
        "fields": [
            {"key": "image",        "name": "Image",        "desc": "Service photo",       "type": "image",  "filterable": False, "show_on_card": True},
            {"key": "name",         "name": "Service name", "desc": "Card title",          "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "price",        "name": "Price",        "desc": "₹ min / max",         "type": "range",  "unit": {"symbol": "₹", "position": "prefix"}, "filterable": True,  "show_on_card": True},
            {"key": "category",     "name": "Category",     "desc": "Chip field",          "type": "choice", "filterable": True,  "show_on_card": True, "options": []},
            {"key": "availability", "name": "Availability", "desc": "Chip field",          "type": "choice", "filterable": True,  "show_on_card": True,
             "options": ["Walk-in", "By appointment"]},
            {"key": "duration",     "name": "Duration",     "desc": "Chip field",          "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "url",          "name": "Booking URL",  "desc": "“Book now” button",   "type": "link",   "filterable": False, "show_on_card": True},
        ],
        "card_slots": {
            "image": "image", "title": "name", "subtitle": None,
            "price": "price", "chip1": "category", "chip2": "availability",
            "chip3": "duration", "link": "url",
        },
    },
    "restaurant": {
        "label": "Restaurant menu",
        "link_label": "Order now",
        "fields": [
            {"key": "image",   "name": "Image",       "desc": "Dish photo",           "type": "image",  "filterable": False, "show_on_card": True},
            {"key": "name",    "name": "Dish name",   "desc": "Card title",           "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "price",   "name": "Price",       "desc": "₹ min / max",          "type": "range",  "unit": {"symbol": "₹", "position": "prefix"}, "filterable": True,  "show_on_card": True},
            {"key": "cuisine", "name": "Cuisine",     "desc": "Chip field",           "type": "choice", "filterable": True,  "show_on_card": True, "options": []},
            {"key": "diet",    "name": "Diet",        "desc": "Chip field",           "type": "choice", "filterable": True,  "show_on_card": True,
             "options": ["Veg", "Non-veg", "Vegan"]},
            {"key": "spice",   "name": "Spice level", "desc": "Chip field",           "type": "choice", "filterable": True,  "show_on_card": True,
             "options": ["Mild", "Medium", "Spicy"]},
            {"key": "url",     "name": "Order URL",   "desc": "“Order now” button",   "type": "link",   "filterable": False, "show_on_card": True},
        ],
        "card_slots": {
            "image": "image", "title": "name", "subtitle": None,
            "price": "price", "chip1": "cuisine", "chip2": "diet",
            "chip3": "spice", "link": "url",
        },
    },
    "products": {
        "label": "Products",
        "link_label": "View product",
        "fields": [
            {"key": "image",        "name": "Image",        "desc": "Product photo",           "type": "image",  "filterable": False, "show_on_card": True},
            {"key": "name",         "name": "Product name", "desc": "Card title",              "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "brand",        "name": "Brand",        "desc": "Card subtitle",           "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "price",        "name": "Price",        "desc": "₹ min / max",             "type": "range",  "unit": {"symbol": "₹", "position": "prefix"}, "filterable": True,  "show_on_card": True},
            {"key": "category",     "name": "Category",     "desc": "Chip field",              "type": "choice", "filterable": True,  "show_on_card": True, "options": []},
            {"key": "availability", "name": "Availability", "desc": "Chip field",              "type": "choice", "filterable": True,  "show_on_card": True,
             "options": ["In stock", "Pre-order"]},
            {"key": "url",          "name": "Product URL",  "desc": "“View product” button",   "type": "link",   "filterable": False, "show_on_card": True},
        ],
        "card_slots": {
            "image": "image", "title": "name", "subtitle": "brand",
            "price": "price", "chip1": "category", "chip2": "availability",
            "chip3": None, "link": "url",
        },
    },
    "rentals": {
        "label": "Rentals",
        "link_label": "View property",
        "fields": [
            {"key": "image",      "name": "Image",          "desc": "Property photo",           "type": "image",  "filterable": False, "show_on_card": True},
            {"key": "name",       "name": "Property name",  "desc": "Card title",               "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "price",      "name": "Rent",           "desc": "₹ min / max per month",    "type": "range",  "unit": {"symbol": "₹", "position": "prefix"}, "filterable": True,  "show_on_card": True},
            {"key": "bhk",        "name": "BHK",            "desc": "Chip field",               "type": "choice", "filterable": True,  "show_on_card": True,
             "options": ["1 RK", "1 BHK", "2 BHK", "3 BHK", "4 BHK"]},
            {"key": "locality",   "name": "Locality",       "desc": "Chip field",               "type": "choice", "filterable": True,  "show_on_card": True, "options": []},
            {"key": "furnishing", "name": "Furnishing",     "desc": "Chip field",               "type": "choice", "filterable": True,  "show_on_card": True,
             "options": ["Unfurnished", "Semi-furnished", "Fully furnished"]},
            {"key": "available",  "name": "Available from", "desc": "Chip field",               "type": "text",   "filterable": False, "show_on_card": True},
            {"key": "url",        "name": "Property URL",   "desc": "“View property” button",   "type": "link",   "filterable": False, "show_on_card": True},
        ],
        "card_slots": {
            "image": "image", "title": "name", "subtitle": None,
            "price": "price", "chip1": "bhk", "chip2": "locality",
            "chip3": "furnishing", "link": "url",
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
