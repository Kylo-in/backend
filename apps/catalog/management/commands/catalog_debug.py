# apps/catalog/management/commands/catalog_debug.py
#
# Isolate a "Suggest from catalog" bug to ONE layer without touching the model.
# See DEBUGGING.md for the full protocol.
#
#   python manage.py catalog_debug fields
#   python manage.py catalog_debug try --type Plot --city Noida --msg "plots in noida"
#   python manage.py catalog_debug try --city Noida --bhk "3 BHK"
#   python manage.py catalog_debug conv                 # newest conversation
#   python manage.py catalog_debug conv --id <uuid>

from asgiref.sync import async_to_sync
from django.core.management.base import BaseCommand, CommandError

from apps.catalog.models import Catalog
from apps.chatbots.models import Chatbot, Conversation, Message
from apps.chatbots.tools.base import ToolContext
from apps.chatbots.tools.builtin import SuggestFromCatalogTool


def _catalog(name):
    qs = Catalog.objects.all()
    if name:
        qs = qs.filter(name__icontains=name)
    c = qs.order_by("-id").first()
    if c is None:
        raise CommandError("No catalog found.")
    return c


class Command(BaseCommand):
    help = "Debug suggest_from_catalog in isolation (fields | try | conv)."

    def add_arguments(self, p):
        p.add_argument("mode", choices=["fields", "try", "conv"])
        p.add_argument("--catalog", default="", help="catalog name substring (default: newest)")
        # try — filters passed straight to the tool, exactly as the model would
        p.add_argument("--city")
        p.add_argument("--bhk")
        p.add_argument("--price")
        p.add_argument("--type", dest="property_type")
        p.add_argument("--locality")
        p.add_argument("--msg", default="", help="visitor message (drives auto-detect)")
        p.add_argument("--max-cards", type=int, default=6)
        # conv
        p.add_argument("--id", default="", help="conversation id (default: newest)")

    def handle(self, *args, **o):
        getattr(self, "_" + o["mode"])(_catalog(o["catalog"]), o)

    # ── fields: is the DATA / CONFIG right? (types, filterable, options) ──────
    def _fields(self, cat, o):
        self.stdout.write(f"Catalog: {cat.name}   items: {cat.items.count()}\n")
        self.stdout.write(f"{'key':18}{'type':9}{'filterable':12}options")
        for f in cat.fields.all().order_by("order"):
            self.stdout.write(f"{f.key:18}{f.type:9}{str(f.filterable):12}{(f.options or [])[:6]}")

    # ── try: does the TOOL return the right items for EXPLICIT filters? ───────
    def _try(self, cat, o):
        filters = {k: o[k] for k in
                   ("city", "bhk", "price", "property_type", "locality") if o.get(k)}
        bot = Chatbot.objects.filter(user=cat.user).first()
        tool = SuggestFromCatalogTool(config={"catalog_id": str(cat.id),
                                              "max_cards": o["max_cards"]})
        ctx = ToolContext(chatbot=bot, channel="widget", user_message=o["msg"])
        r = async_to_sync(tool.execute)({"filters": filters}, ctx)
        self.stdout.write(f"filters sent : {filters}   msg: {o['msg']!r}")
        self.stdout.write(f"total_matches: {r['total_matches']}   shown: {r.get('shown')}   "
                          f"ask_next: {(r.get('ask_next') or {}).get('key')}")
        for k in ("ignored_filters", "disabled_filters", "unknown_filter_keys"):
            if r.get(k):
                self.stdout.write(f"{k}: {r[k]}")
        for i in r.get("items", [])[:12]:
            self.stdout.write(f"   - {i.get('title')}   {i.get('chips')}")

    # ── conv: what did the tool RETURN live, and what is remembered? ──────────
    def _conv(self, cat, o):
        conv = (Conversation.objects.filter(id=o["id"]).first() if o["id"]
                else Conversation.objects.order_by("-last_message_at", "-id").first())
        if conv is None:
            raise CommandError("No conversation found.")
        self.stdout.write(f"Conversation {conv.id}")
        self.stdout.write(f"remembered filters: {(conv.visitor_metadata or {}).get('catalog_filters')}\n")
        for m in Message.objects.filter(conversation=conv).order_by("created_at"):
            self.stdout.write(f"[{getattr(m, 'role', '?'):9}] {str(getattr(m, 'content', ''))[:100]}")
            cc = (getattr(m, "metadata", None) or {}).get("catalog_cards")
            if cc:
                titles = [c.get("title") for c in cc.get("items", [])]
                self.stdout.write(f"            -> cards: total={cc.get('total_matches')} shown={titles}")
        self.stdout.write("\nTip: for the exact filters the model SENT, grep the web log for "
                          "'suggest_from_catalog incoming='.")
