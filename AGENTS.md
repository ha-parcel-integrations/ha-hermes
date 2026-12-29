# Working in this repository

Home Assistant custom integration for **Hermes** parcel tracking. Distributed via
the Marketplace; not part of HA core. One carrier in the
[ha-parcel-integrations](https://github.com/ha-parcel-integrations) suite,
**generated from ha-carrier-template** — everything outside *Carrier-specific
notes* is suite-wide; when in doubt check the template or a sibling repo.
Tracking codes or a Hermes account. No DTO layer.

## Shared conventions — fetch when relevant

Suite-wide rules live in
[`.github/CONVENTIONS.md`](https://github.com/ha-parcel-integrations/.github/blob/main/CONVENTIONS.md)
and are **not** repeated here. Don't fetch it every session — fetch it **before**
you act in one of these areas:

| Before you … | Fetch `CONVENTIONS.md` § |
|---|---|
| touch entities, sensors, config/options flow, coordinator, diagnostics, translations | *Home Assistant developer docs* (its table points on to the canonical HA page — don't rely on memory) |
| add/rename a parcel field, a `ParcelStatus`, or a bus event; change the sort/first-refresh; touch unmapped-status logging | *Parcel contract* — key set, units, sort, events + suppression; `test_parcels.py::test_normalize_publishes_exactly_the_canonical_keys` guards the key set |
| consider "fixing" a lint/pattern the skill flags (poll interval, inline client) | *Deliberate skill divergences* |
| commit, bump, tag, release, or write release notes; add a feature without a test | *Workflow / Commits / Versioning / Testing* |

**API mechanics live in `carrier-research/hermes/api/` (private research repo)** — the keyless
`api.my-deliveries.de` endpoint, its headers, the 404/400 "no data yet"
signalling, the `parcelProgress` payload and the `parcelStatus` vocabulary. Do
not duplicate them here.

**Structure, options flow, dynamic polling and module layout are suite-wide**
and identical in every carrier — the authoritative spec is
[`ha-carrier-template/scaffold/AGENTS.md`](https://github.com/ha-parcel-integrations/ha-carrier-template/blob/main/scaffold/AGENTS.md).
This repo follows it exactly.

**Suite-wide tripwires, kept inline on purpose:**
- **First refresh in `__init__.py`, before `async_forward_entry_setups`** — from
  a forwarded platform HA can't catch `ConfigEntryNotReady` and half-sets-up the
  entry. Runtime-only; tests don't catch a regression.
- **Setup stale-entity sweep is scoped to `domain == "sensor"` and skips
  `non_parcel_unique_ids`** — else it deletes the refresh button / the
  summary+diagnostic sensors. Add a new non-parcel sensor's unique_id to the set.
- **Per-parcel sensors are removed by the summary sensor** via
  `entity_registry.async_remove` (self-removal races and leaves ghosts).

## Carrier-specific decisions (integration only)

This is **Hermes Germany — "Hermes Paket"** (mass-market), with two sources in
one domain (`entry.data[CONF_SOURCE]`, every read defaulting to tracking so
1.1.x entries keep working). The *Einrichtungs-Service* (2-man / furniture) is a
different niche service — do not "fix" the integration to use it.

- **`tracking/`** — the keyless code-based source. Endpoint/auth/payload/status
  are confirmed by three independent clients and a real 14-digit parcel.
  Account-less (`track_parcel` / `untrack_parcel` services, tracking hubs only;
  `update_contents` serves every entry).
  The sender is populated when Hermes provides it; `receiver`, `pickup_point`,
  `weight`, `dimensions` stay `None`. `planned_from`/`planned_to` come from the
  payload's `forecast` block — `deliveryTimeFromUTC`/`deliveryTimeToUTC` is the
  real window the tracking widget renders, and `pickupReadyFromUTC` is a point
  estimate for a parcel on its way to a shop, so it fills `planned_from` alone
  (and, like every window, is emptied once the parcel is at the shop).
  `staticForecast` is ignored on purpose: it is a bucket
  (`PARCELSHOP_1_2_DAYS`), not a timestamp. The delivery window was confirmed on
  a real out-for-delivery parcel (#29, alongside `forecastEnum`), so
  `delivery_window` is claimed for tracking; it stays **pending** for the
  account source. `pickupReadyFromUTC` is still unseen on a real parcel.
  `_KNOWN_PAYLOAD_KEYS` lists every other top-level field a real 200 carries
  with the reason it is *not* published — chatbot/customer-service context
  (`ablt`, `latestRelatedBarcode`, `n1*`), the live-map flag
  (`livetrackingOptions`, read by `live_delivery.py` only), a preference booking (`bookedEdl`), or the widget's
  derived view state (`viewParameters`, which only restates `parcelStatus` and
  `parcelAttributes.delivered`). Don't wire one up without saying what it adds
  that we don't already publish, and keep the set complete: anything missing
  from it makes every user's log carry the unconfirmed-fields warning forever.
- **`account/`** — the logged-in inbox source. Login identifier is the account
  **username**, not an email; unique id `account:<lowercased username>`. Only
  the token pair is persisted. An HTML 403 from the gateway arrives before the
  password is checked, so it is never a reauth prompt — branch on the body, not
  the status (error key `request_refused`, raised as
  `HermesAccountCompatibilityError`). Its cause is **not** knowable from the
  response: a rotated app key, a WAF/geo/IP block and a transient refusal all
  look identical, so never tell the user to "wait for a release" — the client
  logs the status + content-type + a truncated body snippet (`_snippet`) so a
  user's debug log can tell them apart. The account coordinator raises
  `ConfigEntryAuthFailed` itself.
  The user-facing `request_refused` text (config error and the coordinator's
  translated `UpdateFailed`) names the official Hermes app as the test: if the
  app can't sign in either, it is a Hermes outage (#19) and recovers unaided.
  `sender` is `atg.companyName` — **ATG is the Auftraggeber, the shipper**, not
  the delivering partner (four real parcels named Flaconi, QVC, Deutsche Telekom
  and "Privatversand"). `pickup_point` is the shop name (`address.lastName`, no street or town) **only when
  `addressType == "PARCELSHOP"`** — that one block describes whatever the
  destination is, so reading it unconditionally would publish the receiver's own
  name as a pickup point. `weight` and `dimensions` stay `None`, and so do
  `planned_from`/`planned_to` in the normaliser: `bookedEdl.deliveryDate` is a *requested* day (two days off on a
  real parcel), not a forecast. `delivered` is `metaInformation.delivered`, never
  inferred from the status. The flag decides the status, shop parcels included (it is folded in; `delivered` is then
  `status is DELIVERED`), and an explicit `false` keeps a mapped `delivered`
  status at `in_transit`. A thin `IN_UNKNOWN` element has no `status` block and must
  normalise to `unknown`.
- **Two status maps, never merged** — `TRACKING_STATUS_MAP` (English) and
  `ACCOUNT_STATUS_MAP` (German) in `status.py`, both under the field name
  `parcelStatus`. The `EDL_*`/`HBX_*`/`TAN_*`/`INVALID_*` account families stay
  unmapped on purpose.
  - **`ZUGESTELLT_PAKETSHOP` is `at_pickup_point`, not `delivered`** — it means
    "abholbereit"; a real parcel reached `VOM_PAKETSHOP_ABGEHOLT` two hours
    later. Do not "correct" it back because the word reads as delivered.
  - **The account vocabulary cannot be enumerated from the app.** A live parcel
    returned `INT_ZUGESTELLT_ABLAGEORT`, which appears nowhere in the app
    binary. Map each new code explicitly as it surfaces; never pattern-match on
    `ZUGESTELLT`, which would swallow a negated form.
- **Every account parcel is treated as incoming — unverified, not decided.**
  Hermes' app has three lists (`ShipmentListType` = `INCOMING`/`OUTGOING`/
  `RETURN`), but no captured parcel was ever outgoing and the response carries
  no `shipmentListType`, so there is no confirmed discriminator. Defaulting to
  incoming is the suite's safe default (an unrecognised value must never make
  parcels disappear), *not* evidence Hermes has no outgoing parcels — a user who
  sends parcels would currently get the full incoming event set for them. Do not
  invent a discriminator from `shipmentType`'s `IN_` prefix without a real
  outgoing parcel; see `carrier-research/hermes/api/account.md`.
- **`contents`** sits right after `receiver` in both normalisers. The tracking
  route never carries it (`None`); the account route fills it from the
  shipment's top-level `description` (ha-hermes#22: a real shipment showed
  `"<product name> × 2"` on a `Privatversand` parcel; most likely only present
  when the sender filled it in on the label, so absent on big-shop parcels).
  The user overrides it through `update_contents` (any loaded entry, hub or
  account; every entry whose `coordinator.known_codes` holds the code, else
  `update_contents_entry_required`, optional `config_entry_id`) or the optional
  field on `track_parcel` (hub only). Each coordinator overlays the stored
  value after normalising, before sorting and events, keyed on the requested
  code (tracking) or the barcode (account). The `ContentsStore` file is removed
  in `async_remove_entry`; `contents.py` is identical in every carrier.
- Root `api.py` / `coordinator.py` / `parcels.py` are re-export shims for old
  import paths — keep them. Assigning module state through `parcels.py` does not
  reach the real module (it copies names); use `tracking.parcels`.
- `CAPABILITIES_BY_VARIANT` carries both sources' optional fields; keep it in
  agreement with the two normalisers.

## Live tracking and the account's public lookup

- **An account parcel `out_for_delivery` gets one public tracking lookup per
  poll, whatever the options**: the inbox has neither the window nor the
  live-map flag. A failed lookup keeps the last window, else every blip would
  fire a `delivery_time_changed` event.
- **The driver tracker is opt-in (`live_tracking`, off by default) and needs
  `postal_code`** (one per entry). `live_delivery.py` asks for the position only
  when *this poll's* answer has `livetrackingAvailableNow: true`, never on a
  cached one. A failed or refused lookup never fails the poll.
- **The position, the destination and the postal code never reach `raw`,
  events, logs or diagnostics**: the position lives in `coordinator.live` and the
  tracker, the postal code in the entry options. The lookup's answer is the
  recipient's address: never log or store it. `raw.stops_away` is the only thing
  published from it.
- **Deliberate exception to CONVENTIONS** ("built only once a real position has
  been seen"): the maintainer chose to build it on the shape read off the website.
  `read_driver` therefore warns once, key names only, whenever an open map has no
  readable position; only an explicitly empty one stays silent.
- **Hermes counts the stops in between, the suite counts the next stop as 1**, so
  one is added. Hermes' 31 means "more than 30" and becomes 31 with
  `stops_away_is_minimum`.
- **Await every lookup before touching shared state** in both coordinators:
  `async_reapply_contents` can run during the wait and swaps `_parcel_codes`.
- A tracker is added once a position is seen and removed when its parcel leaves
  `live` (no longer out for delivery, or the option off), so one empty lookup
  does not remove and re-add it.
- Cadence (`LiveCadence`, plus an offset under a minute, never in the quiet
  window): 2 minutes while a driver is shown; 5 while this poll's answer has
  `livetrackingAvailableLater`, or the map is open without a position, and for
  `LIVE_RETRIES` more polls when the requests after that fail. The
  account uses the hot tier only with the option on; otherwise it stays at 45.

## Next expected update diagnostic

`next_update` (diagnostic timestamp) is last successful poll + the coordinator's
current interval. `poll_paused` is true only when polling is disabled or there is
no interval: the quiet window is not a pause. It is an estimate (stagger,
backoff), never proof of a successful retrieval.

## Running tests

```
python -m pytest tests/ --cov=custom_components.hermes
```

Coverage must stay **above 95%** (silver `test-coverage` rule). Run before
committing. A code change updates the README + this file in the same commit;
the API reference now lives in the private `carrier-research/hermes/api/`,
not in this repo.

## Parcel contract: window, pickup, delivered

- `tracking/parcels.py` holds the shared helpers (`planned_window`,
  `planned_for_status`, `is_pickup`); the account source imports them. The
  forecast is read in `Europe/Berlin`: a lone moment runs to 23:59:59 of that day.
- `parcelAttributes.delivered` (tracking) and `metaInformation.delivered`
  (account) are folded into the status, so a terminal code that is not mapped
  yet still ends the parcel (ha-hermes#1), and it wins over `at_pickup_point`
  (a collected parcel is delivered); no captured parcel showed the flag firing
  on drop-off at the shop, so it is not suppressed there. A return stays `returning` whatever
  the flag says; only `RETURN_DELIVERED_TO_SENDER`/`RETOURE_DELIVERED` (tracking) and
  `RETOURE_AUSGELIEFERT_BEIM_ATG` (account) make it finished (`delivered: true`),
  which fires no `_delivered` event.
- `pickup` is `addressType == PARCELSHOP` (account) or any status/history entry
  that reached `at_pickup_point`, so it stays true once collected.
- Both sources expose `awaiting_pickup` and `en_route_to_pickup_point` (`pickup`
  parcels not yet at the point, returns excluded). The latter is pending: no
  real parcel has been seen on its way to a shop yet, so it reads 0 until then.
- `next_delivery` skips a parcel whose window has ended; the calendar shows a
  whole-day window as an all-day event.
