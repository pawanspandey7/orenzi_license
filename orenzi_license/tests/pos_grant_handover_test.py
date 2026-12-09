"""The POS bridge hands the control plane's till grant to the POS app. Pure: Frappe and the POS app are stood in
for, so it runs without a bench:

	python -m pytest orenzi_license/tests/pos_grant_handover_test.py -q

Named *_test.py, not test_*.py, so `bench run-tests` (which imports every test_*.py) never loads pytest.

The bench-level tests are in test_pos_bridge.py.
"""

import base64
import hashlib
import hmac
import importlib
import json
import os
import sys
import types
from datetime import UTC, datetime
from pathlib import Path

import pytest

# Orenzi POS's golden grants: a byte-for-byte copy of crates/pos-sync/tests/vectors/grants.json at Orenzi POS
# 7328f479 (also copied in orenzi_saas/tests/vectors/grants.json), signed with the throwaway test seed (bytes 0 to
# 31), which signs nothing real.
VECTORS = Path(__file__).resolve().parent / "vectors" / "grants.json"
VECTORS_SHA256 = "1702da445424fb7da249185ce98526c184e92043f79f0dcf195636271acee21d"
TWO_SEGMENTS = "version 2, retail on Gold with a third till bought, and a restaurant on Basic"
TEST_SEED = base64.b64encode(bytes(range(32))).decode("ascii")
# An Orenzi POS checkout, for the tests that load its own code; without one they are skipped
POS_DIR = os.environ.get("ORENZI_POS_DIR")
# Retail Silver before 2026-12-09, when the product owner moved e_invoicing into it (Orenzi POS ADR 0050 section 5)
OLD_SILVER = ("batch_expiry", "loyalty", "messaging", "dynamic_upi_qr", "tally_import", "erp_accounting")

SIGNED = {"grant": '{"v":2,"tenant":"shop-pos.orenzi.test"}', "signature": "c2lnbmF0dXJlLWZvci10ZXN0cw=="}
SECRET = "plan-secret-for-tests-only"


class Local(types.SimpleNamespace):
	pass


@pytest.fixture
def world(monkeypatch):
	"""Stand-ins for frappe, frappe.installer and orenzi_pos.entitlement.site, all writing to one list of
	events, and orenzi_license loaded afresh against them (and taken out again afterwards)."""
	events = []
	frappe = types.ModuleType("frappe")
	frappe.PermissionError = type("PermissionError", (Exception,), {})
	frappe.ValidationError = type("ValidationError", (Exception,), {})
	frappe._ = lambda text: text
	frappe.whitelist = lambda **kw: lambda fn: fn
	frappe.get_installed_apps = lambda: ["frappe", "erpnext", "orenzi_pos", "orenzi_license"]
	frappe.log_error = lambda title=None, message=None, **kw: events.append(("log", title, message))
	frappe.conf = {"orenzi_plan_secret": SECRET}
	frappe.local = Local()
	singles = {}
	frappe.db = types.SimpleNamespace(
		sql=lambda query, values=None: list(singles.items()),
		set_single_value=lambda doctype, field, value: singles.__setitem__(field, value),
	)

	def throw(message, exc=None):
		raise (exc or frappe.ValidationError)(message)

	frappe.throw = throw
	installer = types.ModuleType("frappe.installer")
	installer.update_site_config = lambda key, value: events.append(("config", key, value))
	rate_limiter = types.ModuleType("frappe.rate_limiter")
	rate_limiter.rate_limit = lambda **kw: lambda fn: fn
	utils = types.ModuleType("frappe.utils")
	utils.now_datetime = lambda: "2026-12-05 15:00:00"
	utils.get_datetime = lambda value: value
	frappe.installer, frappe.rate_limiter, frappe.utils = installer, rate_limiter, utils

	pos_app = types.ModuleType("orenzi_pos")
	pos_app.__path__ = []
	entitlement = types.ModuleType("orenzi_pos.entitlement")
	entitlement.__path__ = []
	site = types.ModuleType("orenzi_pos.entitlement.site")
	site.answer = {"ok": True}

	def keep_grant(signed):
		events.append(("keep", signed))
		if isinstance(site.answer, Exception):
			raise site.answer
		return site.answer

	site.keep_grant = keep_grant
	entitlement.site = site
	pos_app.entitlement = entitlement

	before = set(sys.modules)
	for name, module in {
		"frappe": frappe,
		"frappe.installer": installer,
		"frappe.rate_limiter": rate_limiter,
		"frappe.utils": utils,
		"orenzi_pos": pos_app,
		"orenzi_pos.entitlement": entitlement,
		"orenzi_pos.entitlement.site": site,
	}.items():
		monkeypatch.setitem(sys.modules, name, module)
	for name in ("orenzi_license.bridges.pos", "orenzi_license.bridges.wa", "orenzi_license.plan"):
		monkeypatch.delitem(sys.modules, name, raising=False)
	bridge = importlib.import_module("orenzi_license.bridges.pos")
	world = types.SimpleNamespace(
		events=events,
		frappe=frappe,
		site=site,
		entitlement=entitlement,
		bridge=bridge,
		monkeypatch=monkeypatch,
	)
	yield world
	for name in set(sys.modules) - before:
		sys.modules.pop(name, None)
	import orenzi_license
	import orenzi_license.bridges

	monkeypatch.delattr(orenzi_license, "plan", raising=False)
	monkeypatch.delattr(orenzi_license.bridges, "pos", raising=False)
	monkeypatch.delattr(orenzi_license.bridges, "wa", raising=False)


def snapshot(**kw):
	return {"features": {"pos.loyalty": {"enabled": True}}, "limits": {"terminals": 3}, **kw}


CONFIG = [("config", "orenzi_pos_plan", "basic"), ("config", "orenzi_pos_max_terminals", 3)]


def test_the_grant_is_handed_over_after_the_plan_and_cap_are_written(world):
	world.bridge.on_plan(snapshot(pos_grant=SIGNED))
	assert world.events == [*CONFIG, ("keep", SIGNED)]


def test_without_a_grant_only_the_plan_and_cap_are_written(world):
	world.bridge.on_plan(snapshot())
	world.bridge.on_plan(snapshot(pos_grant=None))
	assert world.events == CONFIG + CONFIG


def test_a_refused_grant_is_logged_and_nothing_raises(world):
	world.site.answer = {"ok": False, "reason": "grant.bad_signature"}
	world.bridge.on_plan(snapshot(pos_grant=SIGNED))
	assert world.events[:3] == [*CONFIG, ("keep", SIGNED)]
	(kind, title, message), *rest = world.events[3:]
	assert (kind, title, rest) == ("log", "Orenzi POS grant not kept", [])
	assert json.loads(message) == {"ok": False, "reason": "grant.bad_signature"}


def test_a_site_not_yet_given_the_public_key_is_not_logged(world):
	world.site.answer = {"ok": False, "reason": "grant.no_public_key"}
	world.bridge.on_plan(snapshot(pos_grant=SIGNED))
	assert world.events == [*CONFIG, ("keep", SIGNED)]


@pytest.mark.parametrize("answer", [None, "done", {"reason": "no ok in it"}])
def test_an_answer_that_is_not_ok_is_logged_too(world, answer):
	world.site.answer = answer
	world.bridge.on_plan(snapshot(pos_grant=SIGNED))
	assert [e[0] for e in world.events] == ["config", "config", "keep", "log"]


def test_an_exception_in_the_pos_app_is_swallowed_and_logged(world):
	world.site.answer = RuntimeError("boom")
	world.bridge.on_plan(snapshot(pos_grant=SIGNED))  # does not raise
	assert world.events == [*CONFIG, ("keep", SIGNED), ("log", "Orenzi POS grant not kept", None)]


def test_an_older_pos_app_without_keep_grant_is_skipped_silently(world):
	world.monkeypatch.delattr(world.site, "keep_grant")
	world.bridge.on_plan(snapshot(pos_grant=SIGNED))
	assert world.events == CONFIG


def test_a_keep_grant_that_is_not_callable_is_skipped_silently(world):
	world.site.keep_grant = None
	world.bridge.on_plan(snapshot(pos_grant=SIGNED))
	assert world.events == CONFIG


def test_an_older_pos_app_without_the_site_module_is_skipped_silently(world):
	world.monkeypatch.delattr(world.entitlement, "site")
	world.monkeypatch.delitem(sys.modules, "orenzi_pos.entitlement.site")
	world.bridge.on_plan(snapshot(pos_grant=SIGNED))
	assert world.events == CONFIG


def test_a_site_without_the_pos_app_does_nothing(world):
	world.frappe.get_installed_apps = lambda: ["frappe", "orenzi_license"]
	world.bridge.on_plan(snapshot(pos_grant=SIGNED))
	assert world.events == []


def test_store_plan_stores_the_plan_and_runs_later_hooks_even_when_keeping_fails(world):
	plan = importlib.import_module("orenzi_license.plan")
	later = []
	hooks = {"orenzi_on_plan": ["orenzi_license.bridges.pos.on_plan", "other_app.on_plan"]}
	world.frappe.get_hooks = lambda name: hooks.get(name, [])
	world.frappe.get_attr = lambda path: (
		world.bridge.on_plan if path.startswith("orenzi_license") else later.append
	)
	world.site.answer = RuntimeError("boom")
	text = json.dumps(
		{
			"seq": 5,
			"plan": "POS",
			"status": "Active",
			"valid_until": "2026-12-19",
			**snapshot(pos_grant=SIGNED),
		},
		sort_keys=True,
		separators=(",", ":"),
	)
	signature = hmac.new(SECRET.encode(), text.encode(), hashlib.sha256).hexdigest()
	assert plan.store_plan(text, signature) == {"ok": True, "seq": 5}
	assert [e[0] for e in world.events] == ["config", "config", "keep", "log"]
	assert later and later[0]["pos_grant"] == SIGNED


# ---- the segments a grant names, and retail Silver with e_invoicing (Orenzi POS ADR 0051, ADR 0050) -------
def vector(name: str) -> dict:
	return next(v for v in json.loads(VECTORS.read_text(encoding="utf-8"))["grants"] if v["name"] == name)


def on(*names):
	return {f"pos.{name}": {"enabled": True} for name in names}


def test_the_golden_grants_are_orenzi_pos_own():
	assert hashlib.sha256(VECTORS.read_bytes()).hexdigest() == VECTORS_SHA256


def test_a_grant_for_retail_and_a_restaurant_is_handed_over_exactly_as_it_came(world):
	golden = vector(TWO_SEGMENTS)
	signed = {"grant": golden["grant"], "signature": golden["signature"]}
	world.bridge.on_plan(
		{"features": on(*world.bridge.GOLD), "limits": {"terminals": 3}, "pos_grant": signed}
	)
	assert world.events == [
		("config", "orenzi_pos_plan", "gold"),  # the site's plan and cap are still the snapshot's, retail's
		("config", "orenzi_pos_max_terminals", 3),
		("keep", signed),
	]
	(kind, handed), *_ = world.events[2:]
	assert handed["grant"] == golden["grant"] and handed["signature"] == golden["signature"]
	assert [p["segment"] for p in json.loads(handed["grant"])["segments"]] == ["retail", "restaurant"]


def test_retail_silver_has_e_invoicing_and_gold_keeps_its_order(world):
	bridge = world.bridge
	# Orenzi POS's backend/orenzi_pos/orenzi_pos/core/entitlement/grant.py, PLAN_FEATURES["retail"], at 7328f479
	assert bridge.SILVER == (*OLD_SILVER, "e_invoicing")
	assert bridge.GOLD == (*OLD_SILVER, "erp_hr", "online_ordering", "e_invoicing", "multi_store")
	assert bridge.tier(on(*bridge.SILVER)) == "silver"
	assert bridge.tier(on(*OLD_SILVER)) == "basic"  # Silver without e_invoicing is no longer Silver
	assert bridge.tier(on(*bridge.GOLD)) == "gold"


def test_a_restaurant_only_shop_is_basic_retail_with_its_restaurants_tills(world):
	# The snapshot of a shop that runs only a restaurant is its restaurant plan's: none of a restaurant's plans has
	# batch_expiry or tally_import, so the site's retail plan is Basic, and its one till cap is the restaurant's.
	restaurant_gold = (
		"captain_devices", "kitchen_display", "messaging", "dynamic_upi_qr", "loyalty", "erp_accounting",
		"reservations", "qr_ordering", "recipes", "online_ordering", "aggregator_channels", "floor_plan", "coursing",
		"erp_hr", "e_invoicing", "multi_store",
	)  # fmt: skip
	world.bridge.on_plan({"features": on(*restaurant_gold), "limits": {"terminals": 3, "captain_devices": 5}})
	assert world.events == [("config", "orenzi_pos_plan", "basic"), ("config", "orenzi_pos_max_terminals", 3)]


@pytest.fixture
def pos_code():
	"""Orenzi POS's own grant and kept_grant modules, from the checkout in ORENZI_POS_DIR."""
	if not POS_DIR:
		pytest.skip("no Orenzi POS checkout named in ORENZI_POS_DIR")
	backend = str(Path(POS_DIR) / "backend" / "orenzi_pos")
	before = set(sys.modules)
	sys.path.insert(0, backend)
	try:
		yield types.SimpleNamespace(
			grant=importlib.import_module("orenzi_pos.core.entitlement.grant"),
			kept=importlib.import_module("orenzi_pos.core.entitlement.kept_grant"),
			signed=importlib.import_module("orenzi_pos.core.entitlement.signed_grant"),
		)
	finally:
		sys.path.remove(backend)
		for name in set(sys.modules) - before:
			sys.modules.pop(name, None)


def test_the_tiers_are_orenzi_pos_retail_plans(
	pos_code, world
):  # the real POS code first: world stands it in
	grant = pos_code.grant
	assert world.bridge.SILVER == tuple(grant.PLAN_FEATURES["retail"]["silver"])
	assert world.bridge.GOLD == tuple(grant.PLAN_FEATURES["retail"]["gold"])


def test_what_the_bridge_hands_over_is_what_the_shops_site_keeps(pos_code, world):
	kept, signed = pos_code.kept, pos_code.signed
	golden = vector(TWO_SEGMENTS)
	pair = {"grant": golden["grant"], "signature": golden["signature"]}
	world.bridge.on_plan({"features": {}, "limits": {}, "pos_grant": pair})
	handed = world.events[-1][1]
	conf = {kept.CONF_PUBLIC_KEY: signed.public_key_text(signed.load_private_key(TEST_SEED))}
	now = datetime(2026, 11, 20, 0, 0, 0, tzinfo=UTC)
	offer = kept.offer(conf, None, handed, golden["tenant"], now)
	assert (offer.ok, offer.reason) == (True, None)
	assert kept.entitlement(conf, offer.keep, golden["tenant"], now).plan == "gold"
