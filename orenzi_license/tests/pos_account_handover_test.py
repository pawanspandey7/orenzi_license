"""The POS bridge hands the shop's account (trial, open bill, notices) to the POS app, and knows its modules. Pure:

	python -m pytest orenzi_license/tests/pos_account_handover_test.py -q

Named *_test.py, not test_*.py, so `bench run-tests` (which imports every test_*.py) never loads pytest. Frappe and
the POS app are the stand-ins of pos_grant_handover_test.py.
"""

import os
import subprocess
import sys
import types

import pytest

from orenzi_license.tests.pos_grant_handover_test import CONFIG, SIGNED, snapshot, world  # noqa: F401

ACCOUNT = {
	"v": 1,
	"trial_ends_on": "2027-01-15",
	"read_only_on": None,
	"open_bill": {
		"number": "BILL-0001",
		"total_minor": 117882,
		"due_on": "2027-01-15",
		"pay_url": "https://rzp.io/i/x",
	},
	"notices": [{"key": "account.bill_due:BILL-0001", "kind": "account.bill_due", "on": "2027-01-15"}],
}


@pytest.fixture
def notices(world):  # noqa: F811
	"""orenzi_pos.core.notices.site, writing to the same list of events."""
	core = types.ModuleType("orenzi_pos.core")
	core.__path__ = []
	package = types.ModuleType("orenzi_pos.core.notices")
	package.__path__ = []
	site = types.ModuleType("orenzi_pos.core.notices.site")
	site.error = None

	def keep_account(data):
		world.events.append(("account", data))
		if site.error:
			raise site.error

	site.keep_account = keep_account
	package.site = site
	for module in (core, package, site):
		world.monkeypatch.setitem(sys.modules, module.__name__, module)
	return site


def test_the_status_and_account_are_handed_over_as_they_came_after_the_grant(world, notices):  # noqa: F811
	world.bridge.on_plan(snapshot(status="Trial", pos_grant=SIGNED, account=ACCOUNT))
	handed = {"status": "Trial", "account": ACCOUNT}
	assert world.events == [*CONFIG, ("keep", SIGNED), ("account", handed)]


def test_a_refused_grant_does_not_keep_the_account_back(world, notices):  # noqa: F811
	world.site.answer = RuntimeError("boom")
	world.bridge.on_plan(snapshot(status="Suspended", pos_grant=SIGNED, account=ACCOUNT))
	assert world.events[-1] == ("account", {"status": "Suspended", "account": ACCOUNT})


def test_a_snapshot_without_an_account_hands_nothing_over(world, notices):  # noqa: F811
	world.bridge.on_plan(snapshot(status="Trial"))
	world.bridge.on_plan(snapshot(status="Trial", account=None))
	assert world.events == CONFIG + CONFIG


def test_an_error_in_the_pos_app_is_logged_by_its_type_alone(world, notices):  # noqa: F811
	notices.error = RuntimeError("call 98765 43210")
	world.bridge.on_plan(snapshot(status="Trial", account=ACCOUNT))  # does not raise
	assert world.events[-1] == ("log", "Orenzi POS account not kept", "RuntimeError")


def test_an_older_pos_app_is_skipped_silently(world):  # noqa: F811
	world.bridge.on_plan(snapshot(status="Trial", account=ACCOUNT))
	assert world.events == CONFIG


def test_a_pos_app_without_a_callable_keep_account_is_skipped_silently(world, notices):  # noqa: F811
	notices.keep_account = None
	world.bridge.on_plan(snapshot(status="Trial", account=ACCOUNT))
	assert world.events == CONFIG


def test_read_only_covers_each_module_of_the_pos_app_and_the_old_one(world):  # noqa: F811
	assert {"Orenzi Core", "Orenzi Retail", "Orenzi Restaurant", "Orenzi POS"} <= set(
		world.bridge.read_only_modules()
	)


def test_the_modules_are_orenzi_pos_own(world):  # noqa: F811
	folder = os.environ.get("ORENZI_POS_DIR")
	if not folder:
		pytest.skip("no Orenzi POS checkout named in ORENZI_POS_DIR")
	shown = subprocess.run(
		["git", "-C", folder, "show", "HEAD:backend/orenzi_pos/orenzi_pos/modules.txt"],
		capture_output=True,
		text=True,
		check=True,
	).stdout
	assert set(shown.split("\n")) - {""} <= set(world.bridge.read_only_modules())
