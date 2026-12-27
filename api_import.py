"""
Automatic import/sync of the whole xprostore.store catalogue into the bot.

For every xprostore service this keeps ONE product + ONE variant in the bot,
linked through variants.api_service_id and flagged variants.api_auto=1:

  * name / description (ar + en) and category follow xprostore,
  * selling price = xprostore cost in EGP * (1 + markup%), rounded UP to a
    whole EGP (so rounding can only ever add margin, never remove it),
  * a service that disappears or is switched off at xprostore is HIDDEN here
    (never deleted - orders reference variants, deleting would break order
    history),
  * a brand-new service is added (hidden until you publish, or visible at
    once when auto-publish is on).

Per-service opt-out: variants.api_auto=2 (the "stop auto-sync" button, also
set automatically when you edit a service by hand) - the importer never
touches those again. api_auto=0 rows (everything created manually) are never
touched either.

Stock is NOT handled here - api_sync.sync_stock already mirrors it for every
linked variant, imported ones included.

The planning step (build_plan) is a pure function with no DB access so it can
be tested on its own; apply_plan does the writes in ONE transaction.
"""
import logging
import math

import config
import db
import xprostore_api

log = logging.getLogger("api_import")

DEFAULT_MARKUP = 30.0
# If xprostore suddenly returns far fewer services than we manage, assume an
# API glitch and do NOT hide anything this pass.
MIN_LIST_RATIO = 0.7

EMAIL_WORDS = ("email", "e-mail", "mail", "إيميل", "ايميل", "الإيميل", "الايميل", "بريد")
LINK_WORDS = ("link", "url", "رابط", "لينك")


# ---------------------------------------------------------------- settings

def get_markup() -> float:
    try:
        return float(db.get_setting("markup_percent", str(DEFAULT_MARKUP)))
    except ValueError:
        return DEFAULT_MARKUP


def is_enabled() -> bool:
    return db.get_setting("import_enabled", "0") == "1"


def is_publishing() -> bool:
    return db.get_setting("auto_publish", "0") == "1"


def manual_inputs() -> bool:
    """True = services that ask the customer for an email/link are handled by
    hand (not sent through the API, not imported)."""
    return db.get_setting("input_mode", "api") == "manual"


def get_excluded() -> set:
    """xprostore service ids the importer must never (re)create - e.g. ones the
    owner turned into manual services."""
    return {x for x in db.get_setting("import_excluded", "").split(",") if x}


def exclude_ids(ids) -> None:
    db.set_setting("import_excluded", ",".join(sorted(get_excluded() | {str(i) for i in ids if str(i)})))


# ----------------------------------------------------------------- parsing

def _clean(v) -> str:
    return "" if v is None else str(v).strip()


def sell_price(cost_egp: float, markup_percent: float) -> float:
    """Cost + markup, rounded UP to a whole EGP (never below 1)."""
    return float(max(1, math.ceil(round(cost_egp * (1 + markup_percent / 100.0), 4))))


def parse_service(s: dict, markup_percent: float):
    """Returns (info, reason). info is None when the service can't be
    imported safely (reason says why)."""
    sid = _clean(s.get("id") or s.get("service_id"))
    if not sid:
        return None, "بدون ID"
    name_ar = _clean(s.get("name_ar") or s.get("name_en") or s.get("name"))
    name_en = _clean(s.get("name_en") or s.get("name_ar") or s.get("name"))
    if not name_ar:
        return None, "بدون اسم"

    if s.get("conversion_error"):
        return None, "خطأ في تحويل السعر عندهم"
    try:
        cost = float(s.get("price_amount"))
    except (TypeError, ValueError):
        return None, "السعر مش رقم"
    if cost <= 0:
        return None, "السعر صفر"
    currency = _clean(s.get("price_currency_code")).upper()
    wallet = _clean(config.XPROSTORE_WALLET_CURRENCY).upper()
    if currency and wallet and currency != wallet:
        return None, f"عملة السعر {currency} غير عملة المحفظة {wallet}"

    requires_email = requires_link = 0
    field_key = None
    fields = s.get("custom_fields") or []
    if fields:
        if not isinstance(fields, list) or len(fields) != 1 or not isinstance(fields[0], dict):
            return None, "فيها أكتر من حقل مطلوب من العميل (غير مدعوم)"
        f = fields[0]
        label = " ".join(_clean(f.get(k)) for k in ("labelAr", "labelEn", "label", "type", "key")).lower()
        is_email = any(w in label for w in EMAIL_WORDS)
        is_link = any(w in label for w in LINK_WORDS)
        if is_email and not is_link:
            requires_email = 1
        elif is_link and not is_email:
            requires_link = 1
        else:
            return None, "الحقل المطلوب من العميل مش واضح (إيميل ولا رابط؟)"
        field_key = _clean(f.get("key")) or None

    if s.get("track_inventory") is False:
        stock = -1
    elif _clean(s.get("stock_status")).lower() == "out_of_stock":
        stock = 0
    else:
        try:
            stock = int(s.get("available_inventory_count"))
        except (TypeError, ValueError):
            stock = 0

    cat = s.get("category")
    if isinstance(cat, dict):
        cat_id = _clean(cat.get("id")) or _clean(cat.get("name_en")) or "0"
        cat_ar = _clean(cat.get("name_ar") or cat.get("name") or cat.get("name_en")) or "xprostore"
        cat_en = _clean(cat.get("name_en") or cat.get("name_ar") or cat.get("name")) or "xprostore"
        cat_emoji = _clean(cat.get("emoji"))
        cat_sort = cat.get("sort_order")
    elif cat not in (None, ""):
        cat_id = cat_ar = cat_en = _clean(cat)
        cat_emoji, cat_sort = "", None
    else:
        cat_id, cat_ar, cat_en, cat_emoji, cat_sort = "0", "xprostore", "xprostore", "", None

    try:
        sort_order = int(s.get("sort_order"))
    except (TypeError, ValueError):
        sort_order = 0

    return {
        "api_id": sid,
        "name_ar": name_ar, "name_en": name_en or name_ar,
        "details_ar": _clean(s.get("description_ar") or s.get("description_en")),
        "details_en": _clean(s.get("description_en") or s.get("description_ar")),
        "cost": cost,
        "price": sell_price(cost, markup_percent),
        "stock": stock,
        "active": bool(s.get("is_active", True)),
        "requires_email": requires_email, "requires_link": requires_link, "field_key": field_key,
        "cat": {"api_id": cat_id, "name_ar": cat_ar, "name_en": cat_en, "emoji": cat_emoji, "sort": cat_sort},
        "sort_order": sort_order,
    }, None


# ---------------------------------------------------------------- planning

def build_plan(api_services: list, auto_rows: dict, present_ids: set, markup: float, publishing: bool,
               skip_inputs: bool = False, force_removals: bool = False) -> dict:
    """Pure function: decides what to do, touches nothing.

    auto_rows:   {api_id: row} for variants with api_auto=1; each row needs
                 id, service_id, hidden, price_egp, name_ar, name_en,
                 details_ar, details_en, requires_email, requires_link,
                 api_field_key, cat_api_id (the api id of its category).
    present_ids: api ids already in the shop some other way (manual live link,
                 or detached api_auto=2) - never imported a second time.
    """
    active_rows = {k: r for k, r in auto_rows.items() if not r["hidden"]}
    plan = {"create": [], "update": [], "hide": [], "unhide": [], "skipped": [], "removal_blocked": False,
            "listed": 0, "managed": len(active_rows), "missing": 0, "missing_ids": []}
    seen = set()
    for s in api_services:
        sid = _clean(s.get("id") or s.get("service_id"))
        if not sid:
            continue
        seen.add(sid)
        info, reason = parse_service(s, markup)
        row = auto_rows.get(sid)

        if row is None:
            if sid in present_ids:
                continue
            if bool(s.get("is_active", True)) is False:
                continue  # inactive and we never had it: nothing to do
            if info is None:
                plan["skipped"].append((sid, _clean(s.get("name_ar") or s.get("name_en")), reason))
                continue
            if skip_inputs and (info["requires_email"] or info["requires_link"]):
                continue  # owner handles services that need customer input by hand
            plan["create"].append(info)
            continue

        # ---- a service we manage
        if info is None:
            # can't trust the data (e.g. price error): leave price/name alone,
            # but still honour "switched off at xprostore".
            if bool(s.get("is_active", True)) is False and not row["hidden"]:
                plan["hide"].append((row, "اتقفلت عندهم"))
            else:
                plan["skipped"].append((sid, row["name_ar"], reason))
            continue

        changes = {}
        for f in ("name_ar", "name_en", "details_ar", "details_en"):
            if _clean(row.get(f)) != info[f]:
                changes[f] = (row.get(f), info[f])
        if abs(float(row["price_egp"]) - info["price"]) > 0.001:
            changes["price_egp"] = (float(row["price_egp"]), info["price"])
        for f_row, f_info in (("requires_email", "requires_email"), ("requires_link", "requires_link")):
            if int(row.get(f_row) or 0) != info[f_info]:
                changes[f_row] = (row.get(f_row), info[f_info])
        if _clean(row.get("api_field_key")) != _clean(info["field_key"]):
            changes["api_field_key"] = (row.get("api_field_key"), info["field_key"])
        if _clean(row.get("cat_api_id")) != info["cat"]["api_id"]:
            changes["category"] = (row.get("cat_api_id"), info["cat"]["api_id"])
        if changes:
            plan["update"].append((row, changes, info))

        if not info["active"]:
            if not row["hidden"]:
                plan["hide"].append((row, "اتقفلت عندهم"))
        elif row["hidden"] and publishing:
            plan["unhide"].append(row)

    # services that vanished from the list
    plan["listed"] = len(seen)
    plan["missing_ids"] = sorted(api_id for api_id in active_rows if api_id not in seen)
    plan["missing"] = len(plan["missing_ids"])
    short_list = len(active_rows) >= 5 and len(seen) < MIN_LIST_RATIO * len(active_rows)
    if (short_list and not force_removals) or (not seen and auto_rows):
        # An empty list is never trusted, even when forced.
        plan["removal_blocked"] = True
    else:
        for api_id, row in auto_rows.items():
            if api_id not in seen and not row["hidden"]:
                plan["hide"].append((row, "اتشالت من عندهم"))
    return plan


# ---------------------------------------------------------------- applying

def _load_state(conn):
    rows = conn.execute(
        """SELECT v.*, c.api_category_id AS cat_api_id
           FROM variants v
           JOIN services s ON s.id = v.service_id
           JOIN categories c ON c.id = s.category_id
           WHERE v.api_service_id IS NOT NULL AND v.api_service_id != ''"""
    ).fetchall()
    auto_rows, present = {}, set()
    for r in rows:
        r = dict(r)
        ids = [x.strip() for x in str(r["api_service_id"]).split(",") if x.strip()]
        mode = int(r.get("api_auto") or 0)
        if mode == 1:
            auto_rows[ids[0]] = r
        elif mode == 2 or (mode == 0 and not r["hidden"]):
            present.update(ids)
    cats = {}
    for c in conn.execute("SELECT * FROM categories WHERE api_category_id IS NOT NULL").fetchall():
        cats[str(c["api_category_id"])] = dict(c)
    return auto_rows, present, cats


def _ensure_category(conn, cats: dict, info_cat: dict, publishing: bool) -> int:
    existing = cats.get(info_cat["api_id"])
    if existing:
        # xprostore usually sends no emoji for a category - never wipe one you set by hand
        emoji = info_cat["emoji"] or existing.get("emoji") or ""
        if (existing["name_ar"], existing["name_en"], existing.get("emoji") or "") != \
                (info_cat["name_ar"], info_cat["name_en"], emoji):
            conn.execute("UPDATE categories SET name_ar=?, name_en=?, emoji=? WHERE id=?",
                         (info_cat["name_ar"], info_cat["name_en"], emoji, existing["id"]))
            existing.update(name_ar=info_cat["name_ar"], name_en=info_cat["name_en"], emoji=emoji)
        return existing["id"]
    cur = conn.execute(
        """INSERT INTO categories (name_ar, name_en, emoji, sort_order, hidden, api_category_id)
           VALUES (?, ?, ?, ?, ?, ?) RETURNING id""",
        (info_cat["name_ar"], info_cat["name_en"], info_cat["emoji"],
         int(info_cat["sort"]) if str(info_cat["sort"] or "").lstrip("-").isdigit() else 0,
         0 if publishing else 1, info_cat["api_id"]),
    )
    cat_id = cur.lastrowid
    cats[info_cat["api_id"]] = {"id": cat_id, "name_ar": info_cat["name_ar"], "name_en": info_cat["name_en"],
                                "emoji": info_cat["emoji"]}
    return cat_id


def apply_plan(conn, plan: dict, cats: dict, publishing: bool) -> dict:
    report = {"created": [], "updated": [], "price_changes": [], "hidden": [], "unhidden": [],
              "skipped": plan["skipped"], "removal_blocked": plan["removal_blocked"],
              "listed": plan["listed"], "managed": plan["managed"], "missing": plan["missing"]}

    for info in plan["create"]:
        cat_id = _ensure_category(conn, cats, info["cat"], publishing)
        hidden = 0 if publishing else 1
        cur = conn.execute(
            """INSERT INTO services (category_id, name_ar, name_en, details_ar, details_en, price_egp, stock,
                                     requires_email, hidden, sort_order, api_auto)
               VALUES (?, ?, ?, ?, ?, ?, -1, ?, ?, ?, 1) RETURNING id""",
            (cat_id, info["name_ar"], info["name_en"], info["details_ar"], info["details_en"], info["price"],
             info["requires_email"], hidden, info["sort_order"]),
        )
        product_id = cur.lastrowid
        conn.execute(
            """INSERT INTO variants (service_id, name_ar, name_en, details_ar, details_en, price_egp, stock,
                                     requires_email, requires_link, hidden, api_service_id, api_auto, api_field_key)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)""",
            (product_id, info["name_ar"], info["name_en"], info["details_ar"], info["details_en"], info["price"],
             info["stock"], info["requires_email"], info["requires_link"], hidden, info["api_id"], info["field_key"]),
        )
        report["created"].append((info["api_id"], info["name_ar"], info["price"]))

    for row, changes, info in plan["update"]:
        cat_id = _ensure_category(conn, cats, info["cat"], publishing)
        conn.execute(
            """UPDATE variants SET name_ar=?, name_en=?, details_ar=?, details_en=?, price_egp=?,
                   requires_email=?, requires_link=?, api_field_key=? WHERE id=?""",
            (info["name_ar"], info["name_en"], info["details_ar"], info["details_en"], info["price"],
             info["requires_email"], info["requires_link"], info["field_key"], row["id"]),
        )
        conn.execute(
            """UPDATE services SET name_ar=?, name_en=?, details_ar=?, details_en=?, price_egp=?,
                   requires_email=?, category_id=? WHERE id=?""",
            (info["name_ar"], info["name_en"], info["details_ar"], info["details_en"], info["price"],
             info["requires_email"], cat_id, row["service_id"]),
        )
        report["updated"].append((row["api_service_id"], info["name_ar"], sorted(changes)))
        if "price_egp" in changes:
            old, new = changes["price_egp"]
            report["price_changes"].append((row["api_service_id"], info["name_ar"], old, new))

    for row, reason in plan["hide"]:
        conn.execute("UPDATE variants SET hidden=1 WHERE id=?", (row["id"],))
        conn.execute(
            """UPDATE services SET hidden=1 WHERE id=?
               AND NOT EXISTS (SELECT 1 FROM variants WHERE service_id=? AND hidden=0)""",
            (row["service_id"], row["service_id"]),
        )
        report["hidden"].append((row["api_service_id"], row["name_ar"], reason))

    for row in plan["unhide"]:
        conn.execute("UPDATE variants SET hidden=0 WHERE id=?", (row["id"],))
        conn.execute("UPDATE services SET hidden=0 WHERE id=?", (row["service_id"],))
        report["unhidden"].append((row["api_service_id"], row["name_ar"]))

    if publishing:
        # an imported category is visible exactly when it has a visible product
        conn.execute(
            """UPDATE categories SET hidden = CASE WHEN EXISTS
                   (SELECT 1 FROM services s WHERE s.category_id = categories.id AND s.hidden = 0)
               THEN 0 ELSE 1 END
               WHERE api_category_id IS NOT NULL"""
        )
    return report


STABLE_PASSES = 3  # identical "short list" this many passes in a row (~10 min) = it's real, not a glitch


def _short_list_is_stable(plan: dict) -> bool:
    """Counts consecutive passes that saw the very same short list. A glitch
    rarely repeats identically three times; a real catalogue cut does."""
    import hashlib
    sig = hashlib.md5(f"{plan['listed']}|{','.join(plan['missing_ids'])}".encode()).hexdigest()[:12]
    count = int(db.get_setting("import_short_count", "0") or 0)
    count = count + 1 if db.get_setting("import_short_sig", "") == sig else 1
    db.set_setting("import_short_sig", sig)
    db.set_setting("import_short_count", str(count))
    return count >= STABLE_PASSES


def _reset_short_list_counter():
    if db.get_setting("import_short_count", "0") != "0":
        db.set_setting("import_short_count", "0")
        db.set_setting("import_short_sig", "")


def run_import(dry_run: bool = False, force_removals: bool = False) -> dict:
    """Fetch the catalogue and bring the shop in line with it. Raises
    XProStoreError if the catalogue can't be fetched (nothing is changed)."""
    api_services = xprostore_api.list_services()
    markup = get_markup()
    publishing = is_publishing()
    with db.get_conn() as conn:
        auto_rows, present, cats = _load_state(conn)
        present = present | get_excluded()
        plan = build_plan(api_services, auto_rows, present, markup, publishing, skip_inputs=manual_inputs(),
                          force_removals=force_removals)
        auto_forced = False
        if not dry_run and not force_removals:
            if plan["removal_blocked"] and plan["listed"]:
                if _short_list_is_stable(plan):
                    plan = build_plan(api_services, auto_rows, present, markup, publishing,
                                      skip_inputs=manual_inputs(), force_removals=True)
                    auto_forced = True
                    _reset_short_list_counter()
            else:
                _reset_short_list_counter()
        if dry_run:
            return {"created": [(i["api_id"], i["name_ar"], i["price"]) for i in plan["create"]],
                    "updated": [(r["api_service_id"], i["name_ar"], sorted(c)) for r, c, i in plan["update"]],
                    "price_changes": [], "hidden": [(r["api_service_id"], r["name_ar"], why) for r, why in plan["hide"]],
                    "unhidden": [(r["api_service_id"], r["name_ar"]) for r in plan["unhide"]],
                    "skipped": plan["skipped"], "removal_blocked": plan["removal_blocked"], "dry_run": True,
                    "listed": plan["listed"], "managed": plan["managed"], "missing": plan["missing"]}
        report = apply_plan(conn, plan, cats, publishing)
        report["auto_forced"] = auto_forced
    log.info("import: +%d new, %d updated, %d hidden, %d shown, %d skipped%s",
             len(report["created"]), len(report["updated"]), len(report["hidden"]),
             len(report["unhidden"]), len(report["skipped"]),
             " (removals blocked: short list)" if report["removal_blocked"] else "")
    return report


# ------------------------------------------------------------ admin actions

def archive_everything() -> dict:
    """'Start fresh': hides every category, product and variant that isn't
    managed by the importer. Nothing is deleted - order history and the
    ability to bring things back by hand stay intact."""
    with db.get_conn() as conn:
        counts = {}
        counts["categories"] = conn.execute(
            "SELECT COUNT(*) c FROM categories WHERE hidden=0 AND api_category_id IS NULL").fetchone()["c"]
        counts["products"] = conn.execute(
            "SELECT COUNT(*) c FROM services WHERE hidden=0 AND NOT EXISTS (SELECT 1 FROM variants v WHERE v.service_id = services.id AND v.api_auto IN (1, 2))").fetchone()["c"]
        counts["variants"] = conn.execute(
            "SELECT COUNT(*) c FROM variants WHERE hidden=0 AND api_auto=0").fetchone()["c"]
        conn.execute("UPDATE categories SET hidden=1 WHERE api_category_id IS NULL")
        conn.execute("UPDATE services SET hidden=1 WHERE NOT EXISTS (SELECT 1 FROM variants v WHERE v.service_id = services.id AND v.api_auto IN (1, 2))")
        conn.execute("UPDATE variants SET hidden=1 WHERE api_auto=0")
        return counts


def count_visible_old() -> dict:
    with db.get_conn() as conn:
        return {
            "categories": conn.execute(
                "SELECT COUNT(*) c FROM categories WHERE hidden=0 AND api_category_id IS NULL").fetchone()["c"],
            "products": conn.execute(
                "SELECT COUNT(*) c FROM services WHERE hidden=0 AND NOT EXISTS (SELECT 1 FROM variants v WHERE v.service_id = services.id AND v.api_auto IN (1, 2))").fetchone()["c"],
        }


def stats() -> dict:
    with db.get_conn() as conn:
        def n(q):
            return conn.execute(q).fetchone()["c"]
        return {
            "auto": n("SELECT COUNT(*) c FROM variants WHERE api_auto=1"),
            "auto_visible": n("SELECT COUNT(*) c FROM variants WHERE api_auto=1 AND hidden=0"),
            "detached": n("SELECT COUNT(*) c FROM variants WHERE api_auto=2"),
        }


def detach_variant(variant_id: int) -> bool:
    """Owner edited an auto-managed service by hand -> stop auto-syncing it.
    Returns True if it was actually auto before."""
    with db.get_conn() as conn:
        row = conn.execute("SELECT api_auto FROM variants WHERE id=?", (variant_id,)).fetchone()
        if not row or int(row["api_auto"] or 0) != 1:
            return False
        conn.execute("UPDATE variants SET api_auto=2 WHERE id=?", (variant_id,))
        return True


def detach_service(service_id: int) -> bool:
    with db.get_conn() as conn:
        rows = conn.execute("SELECT id FROM variants WHERE service_id=? AND api_auto=1", (service_id,)).fetchall()
        for r in rows:
            conn.execute("UPDATE variants SET api_auto=2 WHERE id=?", (r["id"],))
        return bool(rows)


# --------------------------------------------------------------- reporting

FIELD_LABELS = {
    "name_ar": "الاسم", "name_en": "الاسم", "details_ar": "الوصف", "details_en": "الوصف",
    "price_egp": "السعر", "requires_email": "المطلوب من العميل", "requires_link": "المطلوب من العميل",
    "api_field_key": "حقل العميل", "category": "الصنف",
}


def _short(text, n=45) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n] + "…"


def format_report(report: dict, only_notable: bool = False, big_price_jump: float = 0.10) -> str:
    """Human-readable summary. only_notable=True (used for the automatic
    background passes) drops routine noise: small price moves from the
    exchange rate and 'skipped' services that were already reported."""
    lines = []
    if report["created"]:
        lines.append(f"🆕 خدمات اتضافت ({len(report['created'])}):")
        for sid, name, price in report["created"][:40]:
            lines.append(f"  • ID {sid}: {_short(name)} — {price:g} EGP")
        if len(report["created"]) > 40:
            lines.append(f"  … و {len(report['created']) - 40} غيرهم")
        lines.append("")
    if report["unhidden"]:
        lines.append(f"👁️ ظهرت للعملاء ({len(report['unhidden'])}):")
        for sid, name in report["unhidden"][:25]:
            lines.append(f"  • ID {sid}: {_short(name)}")
        if len(report["unhidden"]) > 25:
            lines.append(f"  … و {len(report['unhidden']) - 25} غيرهم")
        lines.append("")
    if report["hidden"]:
        lines.append(f"🙈 اتخفت ({len(report['hidden'])}):")
        for sid, name, why in report["hidden"][:25]:
            lines.append(f"  • ID {sid}: {_short(name)} — {why}")
        lines.append("")

    price_moves = report["price_changes"]
    shown = [p for p in price_moves if p[2] and abs(p[3] - p[2]) / p[2] >= big_price_jump] if only_notable else price_moves
    if shown:
        lines.append(f"💵 تغيير أسعار بيع ({len(shown)}" + (f" من {len(price_moves)}" if only_notable else "") + "):")
        for sid, name, old, new in shown[:25]:
            lines.append(f"  • ID {sid}: {_short(name)} — {old:g} ← {new:g} EGP")
        lines.append("")
    other = [u for u in report["updated"] if set(u[2]) - {"price_egp"}]
    if other:
        lines.append(f"✏️ اسم/وصف/صنف اتحدث ({len(other)}):")
        for sid, name, fields in other[:25]:
            labels = sorted({FIELD_LABELS.get(f, f) for f in fields if f != "price_egp"})
            lines.append(f"  • ID {sid}: {_short(name)} — {'، '.join(labels)}")
        lines.append("")
    if report["skipped"] and not only_notable:
        lines.append(f"⏭️ اتخطّت ({len(report['skipped'])}) - مش آمن أضيفها تلقائي:")
        for sid, name, why in report["skipped"][:25]:
            lines.append(f"  • ID {sid}: {_short(name)} — {why}")
        lines.append("")
    if report["removal_blocked"] and not only_notable:
        lines.append(blocked_text(report))
    return "\n".join(lines).strip()


def blocked_text(report: dict) -> str:
    return (
        f"⚠️ قائمة xprostore رجعت {report.get('listed', '?')} خدمة بس، وبوتك بيدير {report.get('managed', '?')} "
        f"(ناقص {report.get('missing', '?')}). فمخفتش ولا خدمة (احتياط من عطل عندهم).\n"
        "لو القائمة فضلت زي ما هي 3 دورات ورا بعض (حوالي 10 دقايق) هخفي الناقص تلقائي. "
        "ولو عايز حالًا: 🤖 الاستيراد ← 🔄 استيراد دلوقتي ← 🙈 إخفاء الناقصة.")


def skipped_signature(report: dict) -> str:
    return ",".join(sorted(sid for sid, _, _ in report["skipped"]))


def format_skipped(report: dict) -> str:
    if not report["skipped"]:
        return ""
    lines = [f"⏭️ خدمات مش آمن تتضاف/تتحدث تلقائي ({len(report['skipped'])}):"]
    for sid, name, why in report["skipped"][:25]:
        lines.append(f"  • ID {sid}: {_short(name)} — {why}")
    return "\n".join(lines)


# ----------------------------------------------- manual handling of "input" services

def list_input_variants() -> list:
    """Imported (or detached) variants that are sent to xprostore AND ask the
    customer for an email/link."""
    with db.get_conn() as conn:
        return [dict(r) for r in conn.execute(
            """SELECT id, name_ar, api_service_id FROM variants
               WHERE api_auto IN (1, 2) AND api_service_id IS NOT NULL AND api_service_id != ''
                 AND (requires_email = 1 OR requires_link = 1) ORDER BY id""").fetchall()]


def unlink_variant(variant_id: int) -> bool:
    """Takes a variant off the API (it becomes a normal manual service: the
    order comes to you to deliver). If it was imported, its xprostore id is
    remembered so the importer doesn't just add it again. Returns True if it
    was an imported one."""
    with db.get_conn() as conn:
        row = conn.execute("SELECT api_service_id, api_auto FROM variants WHERE id=?", (variant_id,)).fetchone()
        if not row:
            return False
        was_auto = int(row["api_auto"] or 0) in (1, 2)
        ids = [x.strip() for x in str(row["api_service_id"] or "").split(",") if x.strip()]
        conn.execute("UPDATE variants SET api_service_id=NULL, api_auto=0 WHERE id=?", (variant_id,))
    if was_auto and ids:
        exclude_ids(ids)
    return was_auto


def convert_inputs_to_manual() -> list:
    """One tap: every service that needs customer input becomes manual, and
    the importer stops adding such services. Returns the converted rows."""
    rows = list_input_variants()
    for r in rows:
        unlink_variant(r["id"])
    db.set_setting("input_mode", "manual")
    return rows


# ---------------------------------------------------------------- diagnostics

def diagnose() -> str:
    """Why is some service not (yet) in the shop / not updating? Compares the
    live xprostore list with the shop and explains every difference."""
    api_services = xprostore_api.list_services()
    fetch = dict(xprostore_api.LAST_FETCH_INFO)
    markup = get_markup()
    with db.get_conn() as conn:
        auto_rows, present, cats = _load_state(conn)
        detached = {}
        manual_live = set()
        for r in conn.execute("SELECT api_service_id, api_auto, hidden FROM variants "
                              "WHERE api_service_id IS NOT NULL AND api_service_id != ''").fetchall():
            ids = [x.strip() for x in str(r["api_service_id"]).split(",") if x.strip()]
            if int(r["api_auto"] or 0) == 2:
                detached[ids[0]] = True
            elif int(r["api_auto"] or 0) == 0 and not r["hidden"]:
                manual_live.update(ids)
    excluded = get_excluded()
    manual_mode = manual_inputs()

    api_ids, reasons = set(), {}

    def put(reason, sid):
        reasons.setdefault(reason, []).append(sid)

    price_off = []
    for s_ in api_services:
        sid = _clean(s_.get("id") or s_.get("service_id"))
        if not sid:
            continue
        api_ids.add(sid)
        info, why = parse_service(s_, markup)
        if sid in auto_rows:
            row = auto_rows[sid]
            if info is None:
                put(f"مدارة تلقائي لكن بياناتها عندهم مش سليمة فمش بتتحدث ({why})", sid)
            elif abs(float(row["price_egp"]) - info["price"]) > 0.001:
                price_off.append(sid)
            continue
        if sid in detached:
            put("🔓 فصلتها عن المزامنة (أو عدّلتها بإيدك)", sid)
        elif sid in excluded:
            put("🖐️ حوّلتها ليدوي ومستبعدة من الاستيراد", sid)
        elif sid in manual_live:
            put("🔗 مربوطة عندك يدوي (مش مستوردة)", sid)
        elif bool(s_.get("is_active", True)) is False:
            put("⛔ مقفولة عند xprostore", sid)
        elif info is None:
            put(f"⏭️ مش آمن تتضاف: {why}", sid)
        elif manual_mode and (info["requires_email"] or info["requires_link"]):
            put("🖐️ بتطلب إيميل/رابط (وضع اليدوي شغال فمش بتتضاف)", sid)
        else:
            put("🆕 المفروض تتضاف في الدورة الجاية", sid)

    missing_all = [sid for sid in auto_rows if sid not in api_ids]
    missing = [sid for sid in missing_all if not auto_rows[sid]["hidden"]]
    already_hidden = len(missing_all) - len(missing)
    visible = sum(1 for r in auto_rows.values() if not r["hidden"])
    lines = ["🔍 تشخيص المزامنة", ""]
    req = fetch.get("requests") or []
    lines.append(f"• xprostore رجّعت {len(api_services)} خدمة في {len(req)} طلب"
                 + (f" (الرقم المعلن عندهم: {fetch['declared_total']})" if fetch.get("declared_total") is not None else
                    " (الـ API مش بيعلن إجمالي)"))
    limit_probe = [(p, c) for p, c, _ in req if isinstance(p, dict) and "limit" in p and isinstance(c, int)]
    if limit_probe and all(c < p["limit"] for p, c in limit_probe):
        lines.append(f"✅ القائمة كاملة (طلب limit={limit_probe[0][0]['limit']} رجّع {limit_probe[0][1]} بس، يعني ده كل اللي عندهم)")
    if fetch.get("incomplete"):
        lines.append("⚠️ القائمة ناقصة عن الإجمالي المعلن! ده سبب إن خدمات مش بتتحدث.")
    if fetch.get("envelope_keys"):
        lines.append(f"• مفاتيح الرد: {', '.join(map(str, fetch['envelope_keys']))}")
    for params, count, new in req[:12]:
        lines.append(f"   - {params}: {count} خدمة" + (f" (جديد {new})" if isinstance(new, int) else ""))
    lines.append("")
    lines.append(f"• عندك: تلقائية {len(auto_rows)} | موقوفة المزامنة {len(detached)} | "
                 f"يدوية مربوطة {len(manual_live)} | مستبعدة {len(excluded)}")
    lines.append(f"• الاستيراد: {'شغال' if is_enabled() else '⏸️ متوقف'} | النشر: "
                 f"{'تلقائي' if is_publishing() else 'يدوي'} | الربح: {markup:g}%")
    lines.append("")
    if already_hidden:
        lines.append(f"🙈 مخفية بالفعل لأنها مش في قائمة xprostore: {already_hidden}")
    if missing:
        lines.append(f"🗑️ ظاهرة عندك ومش في قائمة xprostore: {len(missing)}")
        lines.append("   ids: " + ", ".join(missing[:15]) + (" …" if len(missing) > 15 else ""))
        if visible >= 5 and len(api_ids) < MIN_LIST_RATIO * visible:
            lines.append("   (الإخفاء التلقائي مستني القائمة تثبت 3 دورات، أو استخدم 🙈 إخفاء الناقصة.)")
        lines.append("")
    elif already_hidden:
        lines.append("")
    if price_off:
        lines.append(f"💵 أسعار مش متطابقة هتتصلح في الدورة الجاية: {len(price_off)} (ids: {', '.join(price_off[:12])})")
        lines.append("")
    if reasons:
        lines.append("خدمات في xprostore مش بتتزامن، حسب السبب:")
        for reason, ids in sorted(reasons.items(), key=lambda kv: -len(kv[1])):
            lines.append(f"• {reason}: {len(ids)}")
            lines.append("   ids: " + ", ".join(ids[:12]) + (" …" if len(ids) > 12 else ""))
    else:
        lines.append("✅ كل خدمات xprostore مدارة عندك.")
    return "\n".join(lines)
