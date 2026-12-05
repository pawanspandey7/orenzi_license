"""The POS bridge hands the control plane's till grant to the POS app. Pure: Frappe and the POS app are stood in
for, so it runs without a bench:

	python -m pytest orenzi_license/tests/pos_grant_handover_test.py -q

Named *_test.py, not test_*.py, so `bench run-tests` (which imports every test_*.py) never loads pytest.

The bench-level tests are in test_pos_bridge.py.
"""

import hashlib
import hmac
import importlib
import json
import sys
import types

import pytest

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
