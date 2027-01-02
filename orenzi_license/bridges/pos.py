"""The bridge between Orenzi's control plane and the Orenzi POS app (greenadvise/Orenzi-POS) on a POS site.

Every function here does nothing unless `orenzi_pos` is installed on the site, so the same orenzi_license serves
club sites unchanged. It keeps the POS repository free of control-plane code:

- usage: the number of active terminals (what a POS bill charges for, Rs 999 a month each, owner 2026-11-26),
  and of those the retail ones: a restaurant's tills are in its restaurant plan, so only retail tills are charged
  per terminal (owner, 2026-12-09); `terminals` stays every till, for a control plane that does not know the split;
- read-only: a Suspended or Cancelled POS site refuses every change to its business records, sales included
  (owner, 2026-11-26: "billing band, baaki sab read-only"); terminals keep their own copy until it is paid;
- the plan: the POS app reads its tier and terminal cap from site_config (`orenzi_pos_plan`,
  `orenzi_pos_max_terminals`), so each signed snapshot is turned into those two values;
- the till grant: when the control plane holds the vendor key, the snapshot also carries `pos_grant`, the grant it
  signed for this shop's tills, and it is handed to the POS app's `orenzi_pos.entitlement.site.keep_grant` (an
  older POS app without it is skipped) exactly as it came. It names each segment the shop runs (retail, a
  restaurant or both, Orenzi POS ADR 0051 section 12), each with its plan; the bridge reads none of it. The site's
  plan and till cap above stay the snapshot's own: its retail plan's when the shop runs retail, and for a shop that
  is only a restaurant, its restaurant plan's (Basic as retail, since no restaurant plan has retail's Silver
  features, with the restaurant's tills);
- the account: a snapshot may carry `account`, the shop's trial, open bill and account notices; with the shop's
  `status` it is handed to the POS app's `orenzi_pos.core.notices.site.keep_account` (an older POS app without it is
  skipped), which shows it to the owner (Orenzi POS ADR 0055);
- a new shop: its company, books, tax classes and POS settings made by the POS app's own provisioning, from the
  customer's details on the control plane. It makes no tax class (owner, 2026-12-06: "koi default nahi"): the owner
  picks the shop's rates in the POS app's setup wizard, and nothing can be sold until then. So the bridge also
  switches the POS app's back office on (`orenzi_pos_backoffice`), where that wizard is, and sets System Settings
  `default_app` to the POS app, so the owner who sets a password with the login link lands there, not in the
  ERPNext desk (Orenzi POS signup contract, Task C).
"""

import json
import re

import frappe

# the POS app's retail tiers (orenzi_pos.core.entitlement.grant.PLAN_FEATURES["retail"]), as control-plane feature
# keys "pos.<feature>"; orenzi_saas.pos_grant has the same tiers for the grant it signs (its tests compare them):
# change both together. Gold keeps its order; Silver is Gold without the top three, so it has e_invoicing (moved from
# Gold by the product owner on 2026-12-09, Orenzi POS ADR 0050 section 5).
GOLD = (
	"batch_expiry", "loyalty", "messaging", "dynamic_upi_qr", "tally_import", "erp_accounting", "erp_hr",
	"online_ordering", "e_invoicing", "multi_store",
)  # fmt: skip
SILVER = tuple(name for name in GOLD if name not in ("erp_hr", "online_ordering", "multi_store"))
# keep_grant's answer for a site not yet given the public key: expected, not an error, so not logged on every push
QUIET_REASONS = frozenset({"grant.no_public_key"})
NO_CAP = 999  # what "no terminal cap" becomes for the POS app, which wants a whole number
# the POS app's site_config switch for its back office, where the owner's setup wizard is (ADR 0048, section 1)
BACKOFFICE_SWITCH = "orenzi_pos_backoffice"
# Frappe sends a System User who has just set a password to the route of the `add_to_apps_screen` entry named after
# System Settings `default_app` (frappe/apps.py `get_default_path`, `get_route`): the POS app's is its back office, `/`
DEFAULT_APP = "orenzi_pos"
# ERPNext and POS records a suspended shop may not change; Core, Desk and e-mail stay usable so people can sign in.
# The POS app's own modules are its three layers; "Orenzi POS" is the one module of apps from before them.
READ_ONLY_MODULES = (
	"Orenzi Core", "Orenzi Retail", "Orenzi Restaurant", "Orenzi POS", "Accounts", "Selling", "Buying", "Stock", "Setup", "CRM", "Assets", "Manufacturing",
	"Projects", "Support", "Quality Management", "Maintenance", "Subcontracting", "Regional", "Utilities",
)  # fmt: skip


def installed() -> bool:
	return "orenzi_pos" in frappe.get_installed_apps()


def usage() -> dict:
	if not installed():
		return {}
	counts = {"terminals": frappe.db.count("POS Terminal", {"status": "Active"})}
	retail = retail_terminals()
	if retail is not None:
		counts["retail_terminals"] = retail
	return counts


def retail_terminals() -> int | None:
	"""Active retail tills: the POS app's own count where it has one (Orenzi POS ADR 0051 section 12; a till from
	before tills named their segment is retail's), else counted here. None when it cannot be counted, so the control
	plane works it out as it does for a site that does not report it, rather than being sent a wrong number."""
	try:
		from orenzi_pos.core.pairing.site import active_terminals
	except ImportError:
		active_terminals = None  # a POS app from before restaurant tills
	try:
		if callable(active_terminals):
			return int(active_terminals("retail"))
		if not frappe.get_meta("POS Terminal").has_field("segment"):
			return frappe.db.count("POS Terminal", {"status": "Active"})  # every till is retail
		segments = frappe.get_all("POS Terminal", filters={"status": "Active"}, pluck="segment")
		return sum(1 for segment in segments if (segment or "retail") == "retail")
	except Exception:
		frappe.log_error(title="Orenzi POS retail tills not counted")
		return None


def read_only_modules() -> tuple:
	return READ_ONLY_MODULES if installed() else ()


def tier(features: dict) -> str:
	on = {
		key[4:] for key, value in (features or {}).items() if key.startswith("pos.") and value.get("enabled")
	}
	if set(GOLD) <= on:
		return "gold"
	if set(SILVER) <= on:
		return "silver"
	return "basic"


def on_plan(data: dict) -> None:
	"""Called by orenzi_license.plan.store_plan after a new snapshot is stored."""
	if not installed():
		return
	from frappe.installer import update_site_config

	cap = int((data.get("limits") or {}).get("terminals") or 0) or NO_CAP
	update_site_config("orenzi_pos_plan", tier(data.get("features")))
	update_site_config("orenzi_pos_max_terminals", cap)
	hand_over_grant(data.get("pos_grant"))
	hand_over_account(data)


def hand_over_account(data: dict) -> None:
	"""Hand the shop's status and its `account` (trial, open bill, account notices) to the POS app, for the owner's
	back office. Never raises: what the POS app fails on is logged by its type alone, and the plan stays stored."""
	if not data.get("account"):
		return
	try:
		from orenzi_pos.core.notices import site
	except ImportError:
		return  # a POS app from before notices
	except Exception as error:
		frappe.log_error(title="Orenzi POS account not kept", message=type(error).__name__)
		return
	keep = getattr(site, "keep_account", None)
	if not callable(keep):
		return  # likewise
	try:
		keep({"status": data.get("status"), "account": data["account"]})
	except Exception as error:
		frappe.log_error(title="Orenzi POS account not kept", message=type(error).__name__)


def hand_over_grant(signed) -> None:
	"""Hand the till grant the control plane signed to the POS app, which checks it with the public key and keeps
	it. Never raises: a grant the POS app refuses or fails on is logged, and the plan stays stored."""
	if not signed:
		return
	try:
		from orenzi_pos.entitlement import site
	except ImportError:
		return  # a POS app from before the control plane signed grants
	except Exception:
		frappe.log_error(title="Orenzi POS grant not kept")
		return
	keep = getattr(site, "keep_grant", None)
	if not callable(keep):
		return  # likewise
	try:
		result = keep(signed)
	except Exception:
		frappe.log_error(title="Orenzi POS grant not kept")
		return
	if isinstance(result, dict) and result.get("reason") in QUIET_REASONS:
		return  # the site was not given the public key yet: it stays on its configuration, as before
	if not (isinstance(result, dict) and result.get("ok")):
		frappe.log_error(title="Orenzi POS grant not kept", message=json.dumps(result, default=str)[:1000])


def _abbr(name: str) -> str:
	words = re.findall(r"[A-Za-z]+", name or "")
	abbr = "".join(w[0] for w in words).upper()[:5]
	if len(abbr) < 2:
		abbr = ("".join(words) or "SHOP").upper()[:3]
	return abbr if len(abbr) >= 2 else "SHOP"


# the control plane's GST category (orenzi_saas, Orenzi Tenant.gst_category) as the POS app's GST status
# (orenzi_pos catalog/records.py, GST_STATUSES); SEZ and UIN Holders have none (owner, 2026-12-06: never guessed)
GST_STATUSES = {"Registered Regular": "regular", "Registered Composition": "composition"}


def gst_status(gstin: str, category: str | None) -> str:
	"""The POS app's GST status for the customer: unregistered without a GSTIN, otherwise what the customer chose
	at signup. Stops when it is not Regular or Composition, so no shop is set up on a guess."""
	if not gstin:
		return "unregistered"
	status = GST_STATUSES.get(category or "")
	if not status:
		frappe.throw(
			f"The shop has a GSTIN but its GST category is {category or 'not given'}: the POS needs Registered"
			" Regular or Registered Composition. Set it on the customer, then set the shop up again."
		)
	return status


def initialize(customer: dict) -> dict:
	"""For `execute` from the control plane: set up a new shop from the customer's details. Safe to run again: a
	site that already has its POS settings is left as it is."""
	from orenzi_pos.ops.provision import _owner, apply
	from orenzi_pos.ops.shop_spec import ShopSpecInvalid, parse_shop_spec

	frappe.set_user("Administrator")
	if frappe.db.get_single_value("POS Shop Settings", "company"):
		return {"site": frappe.local.site, "created": False}
	name = customer.get("name") or "Shop"
	gstin = (customer.get("gstin") or "").upper()
	status = gst_status(gstin, customer.get("gst_category"))  # before anything is made
	address = ", ".join(
		x for x in (customer.get("address_line1"), customer.get("city"), customer.get("pincode")) if x
	)
	spec = {
		"site": frappe.local.site,
		"plan": "basic",  # the first signed snapshot sets the real tier
		"company": {"name": name, "abbr": _abbr(name)},
		"owner": {"full_name": customer.get("contact_name") or name, "email": customer.get("contact_email")},
		"shop": {
			"name": name,
			"address": address or customer.get("state") or name,
			"phone": customer.get("contact_mobile") or "",
			"gst_status": status,
			"state_code": customer.get("state_code") or "",
			"gstin": gstin,
		},
		# No rate is ever defaulted: the owner picks them in the POS setup wizard (ADR 0045 conflict 7, ADR 0048
		# section 3). Needs an orenzi_pos whose parse_shop_spec knows `tax_classes_later`.
		"tax_classes": [],
		"tax_classes_later": True,
	}
	try:
		shop = parse_shop_spec(spec)
	except ShopSpecInvalid as invalid:
		frappe.throw(f"The shop's details are not complete: {', '.join(invalid.reasons)}")
	apply(shop, setup_email=f"setup@{shop.site}")
	_owner(shop)  # the owner's sign-in; the control plane e-mails the password link
	from frappe.installer import update_site_config

	# the owner picks the shop's tax rates in the back office's wizard; without it nothing can be sold
	update_site_config(BACKOFFICE_SWITCH, 1)
	land_on_backoffice()
	frappe.db.set_single_value("System Settings", "setup_complete", 1)
	frappe.db.sql("update `tabInstalled Application` set is_setup_complete = 1")
	frappe.db.commit()
	return {"site": shop.site, "owner": shop.owner_email, "created": True}


def land_on_backoffice() -> bool:
	"""Send whoever sets a password on this site to the POS app's back office, by setting System Settings
	`default_app`. Only when the POS app has its back office on the apps screen: Frappe finds the route by the entry's
	name, and with none (a POS app from before it) it would send people to /apps instead of the desk. Writes nothing
	when it is set already. True when it was written."""
	try:
		entries = frappe.get_hooks("add_to_apps_screen", app_name=DEFAULT_APP) or []
	except Exception:
		return False  # the POS app's hooks cannot be read: leave Frappe's default as it is
	if not any(isinstance(entry, dict) and entry.get("name") == DEFAULT_APP for entry in entries):
		return False
	if frappe.db.get_single_value("System Settings", "default_app") == DEFAULT_APP:
		return False
	frappe.db.set_single_value("System Settings", "default_app", DEFAULT_APP)
	return True
