"""The POS bridge. The dev club site has no orenzi_pos, so the POS app is stood in for where it is needed."""

import sys
import types
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from orenzi_license import plan, setup
from orenzi_license.bridges import pos


def features(*keys):
	return {f"pos.{k}": {"enabled": True} for k in keys}


SIGNED = {"grant": '{"v":2,"tenant":"shop-pos.orenzi.test"}', "signature": "c2lnbmF0dXJlLWZvci10ZXN0cw=="}


def pos_app(keep_grant=None):
	"""Stand-in modules for orenzi_pos.entitlement.site, with or without keep_grant."""
	site = types.ModuleType("orenzi_pos.entitlement.site")
	if keep_grant is not None:
		site.keep_grant = keep_grant
	entitlement = types.ModuleType("orenzi_pos.entitlement")
	entitlement.__path__, entitlement.site = [], site
	app = types.ModuleType("orenzi_pos")
	app.__path__, app.entitlement = [], entitlement
	return {"orenzi_pos": app, "orenzi_pos.entitlement": entitlement, "orenzi_pos.entitlement.site": site}


class TestPosBridge(IntegrationTestCase):
	def tearDown(self):
		frappe.db.rollback()

	def test_on_a_site_without_the_pos_it_does_nothing(self):
		self.assertFalse(pos.installed())
		self.assertEqual(pos.usage(), {})
		self.assertEqual(pos.read_only_modules(), ())
		with patch("frappe.installer.update_site_config") as write:
			pos.on_plan({"features": features(*pos.GOLD), "limits": {"terminals": 3}})
		write.assert_not_called()

	def test_usage_reports_every_till_and_the_retail_ones_the_pos_app_counts(self):
		site = types.ModuleType("orenzi_pos.core.pairing.site")
		site.active_terminals = MagicMock(return_value=2)
		modules = {
			"orenzi_pos": types.ModuleType("orenzi_pos"),
			"orenzi_pos.core": types.ModuleType("orenzi_pos.core"),
			"orenzi_pos.core.pairing": types.ModuleType("orenzi_pos.core.pairing"),
			"orenzi_pos.core.pairing.site": site,
		}
		for name in ("orenzi_pos", "orenzi_pos.core", "orenzi_pos.core.pairing"):
			modules[name].__path__ = []
		modules["orenzi_pos"].core = modules["orenzi_pos.core"]
		modules["orenzi_pos.core"].pairing = modules["orenzi_pos.core.pairing"]
		modules["orenzi_pos.core.pairing"].site = site
		with (
			patch.dict(sys.modules, modules),
			patch.object(pos, "installed", return_value=True),
			patch("frappe.db.count", return_value=3),
		):
			self.assertEqual(pos.usage(), {"terminals": 3, "retail_terminals": 2})
		site.active_terminals.assert_called_once_with("retail")

	def test_without_the_pos_apps_count_tills_with_no_segment_are_retail(self):
		meta = MagicMock()
		meta.has_field.return_value = True
		with (
			patch.dict(sys.modules, {"orenzi_pos": None}),
			patch.object(pos, "installed", return_value=True),
			patch("frappe.db.count", return_value=4),
			patch("frappe.get_meta", return_value=meta),
			patch("frappe.get_all", return_value=["retail", None, "", "restaurant"]),
		):
			self.assertEqual(pos.usage(), {"terminals": 4, "retail_terminals": 3})
		meta.has_field.return_value = False
		with (
			patch.dict(sys.modules, {"orenzi_pos": None}),
			patch.object(pos, "installed", return_value=True),
			patch("frappe.db.count", return_value=4),
			patch("frappe.get_meta", return_value=meta),
		):
			self.assertEqual(pos.usage(), {"terminals": 4, "retail_terminals": 4})

	def test_a_retail_count_that_fails_is_left_out_and_logged(self):
		with (
			patch.dict(sys.modules, {"orenzi_pos": None}),
			patch.object(pos, "installed", return_value=True),
			patch("frappe.db.count", return_value=2),
			patch("frappe.get_meta", side_effect=RuntimeError("no table")),
			patch("frappe.log_error") as log,
		):
			self.assertEqual(pos.usage(), {"terminals": 2})
		log.assert_called_once()

	def test_the_tier_follows_the_features_the_plan_switches_on(self):
		self.assertEqual(pos.tier(features(*pos.GOLD)), "gold")
		self.assertEqual(pos.tier(features(*pos.SILVER)), "silver")
		self.assertEqual(pos.tier(features(*pos.SILVER[:-1])), "basic")
		self.assertEqual(pos.tier({"pos.loyalty": {"enabled": False}}), "basic")

	def test_a_snapshot_sets_the_pos_apps_plan_and_terminal_cap(self):
		with (
			patch.object(pos, "installed", return_value=True),
			patch("frappe.installer.update_site_config") as write,
		):
			pos.on_plan({"features": features(*pos.GOLD), "limits": {"terminals": 0}})
			pos.on_plan({"features": features(*pos.SILVER), "limits": {"terminals": 3}})
		self.assertEqual(
			[c.args for c in write.call_args_list],
			[
				("orenzi_pos_plan", "gold"),
				("orenzi_pos_max_terminals", pos.NO_CAP),
				("orenzi_pos_plan", "silver"),
				("orenzi_pos_max_terminals", 3),
			],
		)

	def test_the_till_grant_is_handed_to_the_pos_app_after_the_plan_is_written(self):
		order = MagicMock()
		order.keep.return_value = {"ok": True}
		with (
			patch.object(pos, "installed", return_value=True),
			patch("frappe.installer.update_site_config", order.write),
			patch.dict(sys.modules, pos_app(order.keep)),
			patch("frappe.log_error") as log,
		):
			pos.on_plan({"features": features(*pos.SILVER), "limits": {"terminals": 2}, "pos_grant": SIGNED})
		self.assertEqual(
			[c[0] for c in order.mock_calls], ["write", "write", "keep"]
		)  # the config first, as before
		order.keep.assert_called_once_with(SIGNED)
		log.assert_not_called()

	def test_a_grant_the_pos_app_refuses_or_fails_on_is_logged_and_never_raised(self):
		for keep in (
			MagicMock(return_value={"ok": False, "reason": "grant.bad_signature"}),
			MagicMock(side_effect=ValueError("boom")),
		):
			with (
				patch.object(pos, "installed", return_value=True),
				patch("frappe.installer.update_site_config") as write,
				patch.dict(sys.modules, pos_app(keep)),
				patch("frappe.log_error") as log,
			):
				pos.on_plan({"features": {}, "limits": {}, "pos_grant": SIGNED})
			self.assertEqual(write.call_count, 2)
			log.assert_called_once()

	def test_a_pos_app_without_keep_grant_is_skipped_silently(self):
		for modules in (pos_app(), {"orenzi_pos": None}):  # without keep_grant; without the POS app at all
			with (
				patch.object(pos, "installed", return_value=True),
				patch("frappe.installer.update_site_config") as write,
				patch.dict(sys.modules, modules),
				patch("frappe.log_error") as log,
			):
				pos.on_plan({"features": {}, "limits": {}, "pos_grant": SIGNED})
			self.assertEqual(write.call_count, 2)
			log.assert_not_called()

	def test_a_suspended_shop_cannot_sell_or_change_its_books(self):
		with patch.object(pos, "installed", return_value=True):
			self.assertTrue(plan.is_protected("Sales Invoice", "Accounts"))
			self.assertTrue(plan.is_protected("POS Terminal", "Orenzi POS"))  # an app from before the layers
			for module in ("Orenzi Core", "Orenzi Retail", "Orenzi Restaurant"):
				self.assertTrue(plan.is_protected("POS Sync Event", module), module)
			self.assertTrue(plan.is_protected("Item", "Stock"))
			self.assertFalse(plan.is_protected("User", "Core"))  # people can still sign in
			self.assertFalse(plan.is_protected("Plan Snapshot", "Orenzi License"))

	def test_company_abbreviations_are_what_erpnext_accepts(self):
		self.assertEqual(pos._abbr("Sharma General Store"), "SGS")
		self.assertEqual(pos._abbr("A"), "SHOP")
		self.assertEqual(pos._abbr("Kirana"), "KIR")  # one word: its first letters, not one letter

	def test_a_new_shop_gets_no_tax_class_and_the_owner_picks_the_rates(self):
		# The POS app is stood in for: what the bridge hands its provisioning is what is checked.
		from types import ModuleType, SimpleNamespace

		specs = []
		shop = SimpleNamespace(site="shop.pos", owner_email="owner@example.test")
		shop_spec = ModuleType("orenzi_pos.ops.shop_spec")
		shop_spec.ShopSpecInvalid = type("ShopSpecInvalid", (Exception,), {})
		shop_spec.parse_shop_spec = lambda spec: specs.append(spec) or shop
		provision = ModuleType("orenzi_pos.ops.provision")
		provision.apply = lambda shop, setup_email: None
		provision._owner = lambda shop: None
		stand_ins = {"orenzi_pos.ops.shop_spec": shop_spec, "orenzi_pos.ops.provision": provision}
		customer = {"name": "Sharma General Store", "contact_email": "owner@example.test", "state_code": "27"}
		with (
			patch.dict("sys.modules", stand_ins),
			patch("frappe.set_user"),
			patch("frappe.db.get_single_value", return_value=None),
			patch("frappe.db.set_single_value"),
			patch("frappe.db.sql"),
			patch("frappe.db.commit"),
			patch("frappe.installer.update_site_config") as write,
		):
			self.assertTrue(pos.initialize(customer)["created"])
		# the wizard where the owner picks the rates is in the back office, so it is switched on
		self.assertEqual([c.args for c in write.call_args_list], [("orenzi_pos_backoffice", 1)])
		self.assertEqual(specs[0]["tax_classes"], [])
		self.assertIs(specs[0]["tax_classes_later"], True)
		self.assertFalse(hasattr(pos, "DEFAULT_TAX_CLASSES"))

	def test_configure_puts_a_site_key_in_the_config_from_the_environment_only(self):
		env = {"ORENZI_PLAN_SECRET": "s-not-real", "ORENZI_SITE_KEY": "k-not-real"}
		with patch.dict("os.environ", env), patch("frappe.installer.update_site_config") as write:
			setup.configure("shop.pos", "https://app.example.test", "orenzi_pos_grant_private_key")
		self.assertIn(("orenzi_pos_grant_private_key", "k-not-real"), [c.args for c in write.call_args_list])
		for bad in ("db_password", "orenzi_plan_secret", "Bad Name"):
			with patch.dict("os.environ", env), patch("frappe.installer.update_site_config"):
				with self.assertRaises(frappe.ValidationError):
					setup.configure("shop.pos", "", bad)

	def initialize_with_stand_ins(self, customer):
		"""initialize with the POS app's provisioning stood in: the specs it was given, and the shops it made (also
		kept on self.specs and self.made when initialize stops)."""
		from types import ModuleType, SimpleNamespace

		specs, made = self.specs, self.made = [], []
		shop = SimpleNamespace(site="shop.pos", owner_email="owner@example.test")
		shop_spec = ModuleType("orenzi_pos.ops.shop_spec")
		shop_spec.ShopSpecInvalid = type("ShopSpecInvalid", (Exception,), {})
		shop_spec.parse_shop_spec = lambda spec: specs.append(spec) or shop
		provision = ModuleType("orenzi_pos.ops.provision")
		provision.apply = lambda shop, setup_email: made.append(shop)
		provision._owner = lambda shop: None
		stand_ins = {"orenzi_pos.ops.shop_spec": shop_spec, "orenzi_pos.ops.provision": provision}
		with (
			patch.dict("sys.modules", stand_ins),
			patch("frappe.set_user"),
			patch("frappe.db.get_single_value", return_value=None),
			patch("frappe.db.set_single_value"),
			patch("frappe.db.sql"),
			patch("frappe.db.commit"),
			patch("frappe.installer.update_site_config"),
		):
			pos.initialize(customer)
		return specs, made

	def test_the_shop_gets_the_gst_status_its_customer_chose_and_nothing_is_guessed(self):
		gstin = "27AAPFU0939F1ZV"  # the GSTN's own published example
		customer = {"name": "Sharma General Store", "contact_email": "owner@example.test", "state_code": "27"}
		for category, status in pos.GST_STATUSES.items():
			specs, made = self.initialize_with_stand_ins(
				{**customer, "gstin": gstin, "gst_category": category}
			)
			self.assertEqual((specs[0]["shop"]["gst_status"], len(made)), (status, 1))
		self.assertEqual(
			pos.GST_STATUSES, {"Registered Regular": "regular", "Registered Composition": "composition"}
		)
		specs, _made = self.initialize_with_stand_ins({**customer, "gst_category": "Unregistered"})
		self.assertEqual(specs[0]["shop"]["gst_status"], "unregistered")
		# a GSTIN without Regular or Composition stops before anything is made
		for category in (None, "", "Unregistered", "SEZ", "UIN Holders"):
			with self.assertRaises(frappe.ValidationError, msg=category):
				self.initialize_with_stand_ins({**customer, "gstin": gstin, "gst_category": category})
			self.assertEqual((self.specs, self.made), ([], []))

	def run_initialize_on_a_fake_site(self, customer, entries):
		"""initialize, twice, on a stand-in site that remembers its single values: the POS app's provisioning stood in,
		and its hooks' `add_to_apps_screen` given as `entries`. Returns both answers, the single values, every single
		value written and every site_config key written."""
		from types import ModuleType, SimpleNamespace

		singles, writes, config = {}, [], []
		shop = SimpleNamespace(site="shop.pos", owner_email="owner@example.test")
		shop_spec = ModuleType("orenzi_pos.ops.shop_spec")
		shop_spec.ShopSpecInvalid = type("ShopSpecInvalid", (Exception,), {})
		shop_spec.parse_shop_spec = lambda spec: shop
		provision = ModuleType("orenzi_pos.ops.provision")
		provision.apply = lambda shop, setup_email: singles.update({("POS Shop Settings", "company"): customer["name"]})
		provision._owner = lambda shop: None

		def set_single(doctype, field, value=None, **kwargs):
			writes.append((doctype, field, value))
			singles[(doctype, field)] = value

		def hooks(hook=None, default=None, app_name=None):
			self.assertEqual((hook, app_name), ("add_to_apps_screen", "orenzi_pos"))
			if isinstance(entries, Exception):
				raise entries
			return entries

		stand_ins = {"orenzi_pos.ops.shop_spec": shop_spec, "orenzi_pos.ops.provision": provision}
		with (
			patch.dict("sys.modules", stand_ins),
			patch("frappe.set_user"),
			patch("frappe.get_hooks", side_effect=hooks),
			patch("frappe.db.get_single_value", side_effect=lambda doctype, field, **kw: singles.get((doctype, field))),
			patch("frappe.db.set_single_value", side_effect=set_single),
			patch("frappe.db.sql"),
			patch("frappe.db.commit"),
			patch("frappe.installer.update_site_config", side_effect=lambda key, value: config.append((key, value))),
		):
			answers = (pos.initialize(customer), pos.initialize(customer))
		return answers, singles, writes, config

	def test_the_owner_who_sets_a_password_lands_on_the_back_office_and_a_second_run_changes_nothing(self):
		customer = {"name": "Sharma General Store", "contact_email": "owner@example.test", "state_code": "27"}
		entry = {"name": "orenzi_pos", "route": "/", "title": "Orenzi POS"}
		(first, second), singles, writes, config = self.run_initialize_on_a_fake_site(customer, [entry])
		self.assertEqual((first["created"], second["created"]), (True, False))
		self.assertEqual(singles[("System Settings", "default_app")], "orenzi_pos")
		# Each written once, by the first run; the second finds the shop set up and leaves it as it is.
		self.assertEqual(
			writes, [("System Settings", "default_app", "orenzi_pos"), ("System Settings", "setup_complete", 1)]
		)
		self.assertEqual(config, [("orenzi_pos_backoffice", 1)])

	def test_a_pos_app_without_the_back_office_on_the_apps_screen_keeps_frappes_default(self):
		# Frappe would send the owner to /apps for a default_app with no entry: the desk, as before, is better.
		customer = {"name": "Sharma General Store", "contact_email": "owner@example.test", "state_code": "27"}
		for entries in ([], [{"name": "erpnext", "route": "/desk/home"}], ImportError("no orenzi_pos.hooks")):
			(first, _second), singles, writes, _config = self.run_initialize_on_a_fake_site(customer, entries)
			self.assertTrue(first["created"], entries)
			self.assertNotIn(("System Settings", "default_app"), singles, entries)
			self.assertEqual(writes, [("System Settings", "setup_complete", 1)], entries)

	def test_landing_is_written_only_when_it_is_not_already_set(self):
		entry = [{"name": "orenzi_pos", "route": "/"}]
		for held, written in (("orenzi_pos", False), (None, True), ("", True), ("erpnext", True)):
			with (
				patch("frappe.get_hooks", return_value=entry),
				patch("frappe.db.get_single_value", return_value=held),
				patch("frappe.db.set_single_value") as write,
			):
				self.assertIs(pos.land_on_backoffice(), written, held)
			if written:
				write.assert_called_once_with("System Settings", "default_app", "orenzi_pos")
			else:
				write.assert_not_called()
