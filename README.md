# Orenzi License

The small agent every Orenzi product site carries: club sites, the POS, and later the WhatsApp API. It has no
dependency on any product.

- Receives the plan snapshot that the control plane (`app.orenzi.in`, app `orenzi_saas`) signs with the site's
  `orenzi_plan_secret`, and keeps it in the single *Plan Snapshot*.
- `feature_enabled`, `requires_feature`, `limit_value` and `assert_within_limit` gate features and limits.
- Makes the site read-only (no edits, no deletes) when the account is Suspended or Cancelled, or when the snapshot is
  30 days past `valid_until`.
- Pushes the site's usage to the control plane every day.
- Serves `/orenzi-products`, where the people who manage the account see its Orenzi products and ask for another
  one (a trial that an Orenzi officer approves). It is also in the desk's user menu for System Managers.

Each product says what is its own through hooks in its `hooks.py`:

```python
# features that work even with no snapshot
orenzi_core_features = ["members.registry", "directory.basic"]

# dotted paths; each returns {metric: number} and the results are merged
orenzi_usage_collectors = ["my_app.usage.collect"]

# what read-only mode protects: module names ("Orenzi *" matches by prefix) and doctypes
orenzi_read_only_modules = ["Orenzi *"]
orenzi_read_only_doctypes = ["Sales Invoice", "POS Invoice"]

# besides System Managers, who may add a product from /orenzi-products
orenzi_account_roles = ["Platform Admin"]
```

Club code keeps importing `orenzi_core.plan`, which is this module under its old name.

## Orenzi POS till grants

On a POS site, `bridges/pos.py` turns each snapshot into `orenzi_pos_plan` and `orenzi_pos_max_terminals` as
before. When the control plane holds the vendor's grant key (`orenzi_pos_grant_private_key` in **its own** site
config), a POS snapshot also carries `pos_grant`: `{"grant": <text>, "signature": <base64>}`, a version 2 grant
the control plane signed for this shop's tills, inside the HMAC-signed snapshot. The bridge then hands it to the POS
app's `orenzi_pos.entitlement.site.keep_grant`, which checks it with `orenzi_pos_grant_public_key` (the public half,
put in this site's config by the control plane's provisioning) and keeps it for the tills. A refusal or an error is
written to the Error Log and never stops the plan from being stored; a POS app without `keep_grant` is skipped.

The grant names each segment the shop runs (retail, a restaurant or both; Orenzi POS ADR 0051 section 12), each on
its own plan. The bridge hands it over exactly as it came and reads none of it: `orenzi_pos_plan` and
`orenzi_pos_max_terminals` stay the snapshot's own, which is the shop's retail plan when it runs retail. Retail
Silver includes `e_invoicing` since 2026-12-09 (Orenzi POS ADR 0050 section 5), so the bridge's `SILVER` has it, as
the control plane's does.

A snapshot may also carry `account`: when the trial ends, the open bill and the notices about it (Orenzi POS ADR
0055). The bridge hands `{"status", "account"}` to the POS app's `orenzi_pos.core.notices.site.keep_account` in the
same way; a POS app without it is skipped.

A Suspended or Cancelled shop's site refuses every save in the POS app's modules (`Orenzi Core`, `Orenzi Retail`,
`Orenzi Restaurant`, and `Orenzi POS` in older apps) and in ERPNext's, sales included, except by Administrator, which
the scheduled jobs run as. What must still be written there is written without a save, as `store_plan` does.

The bridge's pure tests need no bench (`ORENZI_POS_DIR`, naming an Orenzi POS checkout, adds the ones that load its
own grant code):

    python -m pytest orenzi_license/tests/pos_grant_handover_test.py \
        orenzi_license/tests/pos_account_handover_test.py -q

**Tills first.** Version 2 grants are read only by tills built after `0.1.0-pilot.10`: the key goes on the control
site only after the shops' tills run such a build.
