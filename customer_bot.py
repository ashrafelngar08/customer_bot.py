import logging
import math
import re
import asyncio
from datetime import datetime

from telegram import (
    Update, InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, CopyTextButton,
)
from telegram.ext import (
    ApplicationBuilder, ContextTypes, CommandHandler,
    CallbackQueryHandler, MessageHandler, filters,
)
from telegram.constants import ParseMode
from telegram.error import TelegramError

import config
import db
import xprostore_api
from i18n import t
from pricing import format_price

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("customer_bot")

STATUS_KEY = {
    "pending": "status_pending",
    "in_progress": "status_in_progress",
    "delivered": "status_delivered",
    "refunded": "status_refunded",
}

STATUS_EMOJI = {
    "pending": "⏳",
    "in_progress": "⏳",
    "delivered": "✅",
    "refunded": "🔁",
}

# ---------------- Persistent bottom menu (Reply Keyboard) ----------------
# This is the always-visible menu under the message box, like a normal
# storefront bot - not attached to any single message, unlike inline
# keyboards. Each button just sends its label as plain text, which on_text
# below recognizes and routes to the right screen.

MENU_LABELS = {
    "services": {"ar": "🛒 الخدمات", "en": "🛒 Services"},
    "profile": {"ar": "⚙️ حسابي", "en": "⚙️ My Account"},
    "orders": {"ar": "📋 طلباتي", "en": "📋 My Orders"},
    "balance": {"ar": "💰 رصيدي", "en": "💰 My Balance"},
    "topup": {"ar": "💳 إضافة رصيد", "en": "💳 Add Balance"},
    "support": {"ar": "📞 الدعم", "en": "📞 Support"},
    "currency": {"ar": "💱 تحويل العملات", "en": "💱 Currency"},
    "lang": {"ar": "🌐 اللغة", "en": "🌐 Language"},
    "referral": {"ar": "💸 الربح عبر الدعوة", "en": "💸 Earn via Referral"},
}

# text -> action, built for both languages so a switch mid-session still matches
MENU_LOOKUP = {}
for _action, _labels in MENU_LABELS.items():
    for _lang_code, _label in _labels.items():
        MENU_LOOKUP[_label] = _action


def main_reply_keyboard(lang) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(MENU_LABELS["services"][lang]), KeyboardButton(MENU_LABELS["profile"][lang])],
        [KeyboardButton(MENU_LABELS["orders"][lang]), KeyboardButton(MENU_LABELS["balance"][lang])],
        [KeyboardButton(MENU_LABELS["topup"][lang]), KeyboardButton(MENU_LABELS["support"][lang])],
        [KeyboardButton(MENU_LABELS["currency"][lang]), KeyboardButton(MENU_LABELS["lang"][lang])],
        [KeyboardButton(MENU_LABELS["referral"][lang])],
    ]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def back_kb(lang, back_to=None):
    """Inline back button used only inside multi-step flows (categories ->
    services -> service detail, currency choice, language choice, topup
    method). The persistent bottom menu handles top-level navigation, so
    this never needs a 'back to main' target."""
    if back_to is None:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(t("back", lang), callback_data=back_to)]])


async def respond(target, text, reply_markup=None, **kwargs):
    """target is either a CallbackQuery (edit in place) or an
    Update.message-like object (send a fresh message)."""
    if hasattr(target, "edit_message_text"):
        await target.edit_message_text(text, reply_markup=reply_markup, **kwargs)
    else:
        await target.reply_text(text, reply_markup=reply_markup, **kwargs)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tg_user = update.effective_user
    ref_code = None
    if context.args:
        ref_code = context.args[0]
    user = db.get_or_create_user(tg_user.id, tg_user.username, ref_code)
    if user["banned"]:
        await update.message.reply_text(t("banned", user["lang"]))
        return
    lang = user["lang"]
    await update.message.reply_text(t("welcome", lang), reply_markup=main_reply_keyboard(lang))


async def guard_banned(update, user) -> bool:
    """Returns True (and notifies) if the user is banned."""
    if user and user["banned"]:
        lang = user["lang"]
        if update.callback_query:
            await update.callback_query.answer(t("banned", lang), show_alert=True)
        else:
            await update.message.reply_text(t("banned", lang))
        return True
    return False


# ---------------- Inline callbacks: category/service browsing, currency,
# language, top-up method choice. All of these live inside a specific bot
# message, so they stay inline (that's what inline keyboards are for).

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    tg_user = update.effective_user
    user = db.get_or_create_user(tg_user.id, tg_user.username)
    if await guard_banned(update, user):
        return
    lang = user["lang"]
    data = query.data
    await query.answer()

    if data == "cats:root":
        await show_categories(query, lang)

    elif data.startswith("cat:"):
        cat_id = int(data.split(":")[1])
        await show_services(query, lang, cat_id)

    elif data.startswith("svc:"):
        svc_id = int(data.split(":")[1])
        await show_variants(query, lang, svc_id)

    elif data.startswith("var:"):
        variant_id = int(data.split(":")[1])
        await show_variant_detail(query, lang, user, variant_id)

    elif data.startswith("buy:"):
        variant_id = int(data.split(":")[1])
        await handle_buy(query, context, lang, user, variant_id)

    elif data.startswith("order:"):
        order_id = int(data.split(":")[1])
        await show_order_detail(query, lang, user, order_id)

    elif data.startswith("setcur:"):
        cur = data.split(":")[1]
        db.set_currency(tg_user.id, cur)
        cur_label = t("egp", lang) if cur == "egp" else t("usd", lang)
        await query.edit_message_text(t("currency_saved", lang, cur=cur_label))

    elif data.startswith("topup:"):
        method = data.split(":")[1]
        context.user_data["awaiting"] = ("topup_amount", method)
        if method == "vf":
            wallet = config.VODAFONE_CASH_NUMBER
            text = t("vf_instructions", lang, number=wallet)
        else:
            wallet = config.BINANCE_PAY_ID
            text = t("bp_instructions", lang, bid=wallet, rate=f"{binance_rate():g}")
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(
            f"📋 {wallet}", copy_text=CopyTextButton(text=wallet),
        )]])
        await query.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
        await context.bot.send_message(query.from_user.id,
                                       t("ask_topup_amount" if method == "vf" else "ask_topup_amount_bp", lang))

    elif data.startswith("setlang:"):
        new_lang = data.split(":")[1]
        db.set_lang(tg_user.id, new_lang)
        await query.edit_message_text(t("lang_saved", new_lang))
        # Bottom keyboard also needs to switch language - resend it
        await context.bot.send_message(
            tg_user.id, t("welcome", new_lang), reply_markup=main_reply_keyboard(new_lang)
        )


def binance_rate() -> float:
    """EGP credited per 1 USD deposited through Binance Pay (owner can change it
    from the admin bot with: rate 52)."""
    try:
        rate = float(db.get_setting("binance_topup_rate", str(config.BINANCE_TOPUP_RATE)))
        return rate if rate > 0 else config.BINANCE_TOPUP_RATE
    except (ValueError, TypeError):
        return config.BINANCE_TOPUP_RATE


def parse_money(text: str):
    """'5', '5.5', '٥', '1,5', '$1', '1 USDT' -> float, or None if not a sane positive number."""
    cleaned = text.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩٫", "0123456789.")).strip().lower()
    for junk in ("$", "usdt", "usd", "egp", "جنيه", "دولار"):
        cleaned = cleaned.replace(junk, "")
    cleaned = cleaned.replace("،", ".").replace(",", ".").strip()
    try:
        value = float(cleaned)
    except ValueError:
        return None
    return value if math.isfinite(value) and 0 < value < 1_000_000 else None


# --- look of the category / service lists --------------------------------
# Buttons per row: 1 = one under another, 2 = two-column grid.
CATEGORY_COLUMNS = 2
SERVICE_COLUMNS = 1
# Button colours (Telegram's own button styles): "primary" = blue,
# "success" = green, "danger" = red. None = Telegram's default look.
CATEGORY_STYLE = "primary"
SERVICE_STYLE_IN_STOCK = "success"
SERVICE_STYLE_OUT_OF_STOCK = "danger"
# Inline buttons are exactly as wide as the message above them. These invisible
# characters stretch a short message ("اختر الصنف:") to full width so the
# buttons fill the screen. More = wider (up to the screen width); 0 = off.
MENU_PAD = 30


def styled_button(text, callback_data, icon_custom_emoji_id=None, style=None):
    """InlineKeyboardButton with an optional colour style. Sent through
    api_kwargs so it works whichever python-telegram-bot version is installed."""
    kwargs = {"api_kwargs": {"style": style}} if style else {}
    return InlineKeyboardButton(text, callback_data=callback_data,
                                icon_custom_emoji_id=icon_custom_emoji_id or None, **kwargs)


def widen(text: str) -> str:
    return text + "\u2800" * MENU_PAD if MENU_PAD else text


async def show_categories(target, lang):
    cats = db.list_categories()
    if not cats:
        await respond(target, t("no_categories", lang))
        return
    buttons = []
    for c in cats:
        name = c["name_ar"] if lang == "ar" else c["name_en"]
        buttons.append(styled_button(
            f"{c['emoji']} {name}".strip(), f"cat:{c['id']}",
            icon_custom_emoji_id=c.get("icon_custom_emoji_id"), style=CATEGORY_STYLE,
        ))
    rows = [buttons[i:i + CATEGORY_COLUMNS] for i in range(0, len(buttons), CATEGORY_COLUMNS)]
    await respond(target, widen(t("choose_category", lang)), reply_markup=InlineKeyboardMarkup(rows))


async def show_services(query, lang, cat_id):
    services = db.list_services(cat_id)
    if not services:
        await respond(query, t("no_services", lang), reply_markup=back_kb(lang, "cats:root"))
        return
    buttons = []
    for s in services:
        name = s["name_ar"] if lang == "ar" else s["name_en"]
        label = name if s["stock"] != 0 else f"{name} ❌"
        buttons.append(styled_button(
            label, f"svc:{s['id']}", icon_custom_emoji_id=s.get("icon_custom_emoji_id"),
            style=SERVICE_STYLE_IN_STOCK if s["stock"] != 0 else SERVICE_STYLE_OUT_OF_STOCK,
        ))
    rows = [buttons[i:i + SERVICE_COLUMNS] for i in range(0, len(buttons), SERVICE_COLUMNS)]
    rows.append([InlineKeyboardButton(t("back", lang), callback_data="cats:root")])
    await query.edit_message_text(widen(t("choose_service", lang)), reply_markup=InlineKeyboardMarkup(rows))


async def show_variants(query, lang, svc_id):
    """Shows the list of variants (durations/options) under a product -
    e.g. product 'جيميناي برو' -> variants '18 شهر' / '12 شهر'."""
    service = db.get_service(svc_id)
    variants = db.list_variants(svc_id)
    if not service or not variants:
        await respond(query, t("no_variants", lang), reply_markup=back_kb(lang, f"cat:{service['category_id']}" if service else "cats:root"))
        return
    buttons = []
    for v in variants:
        name = v["name_ar"] if lang == "ar" else v["name_en"]
        label = f"{name} ❌" if v["stock"] == 0 else name
        buttons.append(InlineKeyboardButton(label, callback_data=f"var:{v['id']}"))
    rows = [[b] for b in buttons]
    rows.append([InlineKeyboardButton(t("back", lang), callback_data=f"cat:{service['category_id']}")])
    await query.edit_message_text(t("choose_variant", lang), reply_markup=InlineKeyboardMarkup(rows))


async def show_variant_detail(query, lang, user, variant_id):
    v = db.get_variant(variant_id)
    if not v:
        await respond(query, t("no_variants", lang), reply_markup=back_kb(lang, "cats:root"))
        return
    service = db.get_service(v["service_id"])
    product_name = service["name_ar"] if lang == "ar" else service["name_en"]
    variant_name = v["name_ar"] if lang == "ar" else v["name_en"]
    name = f"{product_name} — {variant_name}"
    details = v["details_ar"] if lang == "ar" else v["details_en"]
    price = format_price(v["price_egp"], user["currency"])
    text = t("service_details", lang, name=name, details=details, price=price)
    if v["stock"] > 0:
        text += "\n" + (f"📦 الكمية المتاحة: {v['stock']}" if lang == "ar" else f"📦 In stock: {v['stock']}")
    elif v["stock"] < 0:
        text += "\n" + ("📦 الكمية: غير محدود" if lang == "ar" else "📦 Stock: unlimited")
    rows = []
    if v["stock"] != 0:
        rows.append([InlineKeyboardButton(t("buy", lang), callback_data=f"buy:{v['id']}")])
    else:
        text += "\n\n" + t("out_of_stock", lang)
    rows.append([InlineKeyboardButton(t("back", lang), callback_data=f"svc:{v['service_id']}")])
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows))


async def handle_buy(query, context, lang, user, variant_id):
    v = db.get_variant(variant_id)
    if not v or v["hidden"]:
        await respond(query, t("no_variants", lang), reply_markup=back_kb(lang, "cats:root"))
        return
    if v["stock"] == 0:
        await query.answer(t("out_of_stock", lang), show_alert=True)
        return
    if user["balance"] < v["price_egp"]:
        bal = format_price(user["balance"], user["currency"])
        price = format_price(v["price_egp"], user["currency"])
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(t("back", lang), callback_data=f"var:{variant_id}")]])
        await query.edit_message_text(
            t("insufficient_balance", lang, balance=bal, price=price) + "\n\n" + MENU_LABELS["topup"][lang],
            reply_markup=kb,
        )
        return

    if v["requires_email"]:
        context.user_data["awaiting"] = ("email", variant_id)
        await query.edit_message_text(t("ask_email", lang), reply_markup=back_kb(lang, f"var:{variant_id}"))
        return

    if v["requires_link"]:
        context.user_data["awaiting"] = ("link", variant_id)
        await query.edit_message_text(t("ask_link", lang), reply_markup=back_kb(lang, f"var:{variant_id}"))
        return

    await finalize_order(query, context, lang, user, v, email=None)


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


async def finalize_order(target, context, lang, user, variant, email=None, link=None):
    """target can be a CallbackQuery or an Update.message-like object.
    variant is a row from the variants table (what's actually purchased)."""
    service = db.get_service(variant["service_id"])
    db.adjust_balance(user["id"], -variant["price_egp"])
    db.adjust_variant_stock(variant["id"], -1)
    full_name_ar = f"{service['name_ar']} — {variant['name_ar']}"
    order_id = db.create_order(user["id"], service["id"], variant["id"], full_name_ar, variant["price_egp"], email, link)

    # Services linked to the xprostore.store API (see admin bot -> "🔗 ربط API")
    # are fulfilled automatically right here. Anything not linked stays fully
    # manual, exactly like before - an admin actions it from the new-order
    # notification below.
    api_service_id = variant.get("api_service_id")
    delivered_content = None
    if api_service_id:
        ok, error_text, delivered_content = await dispatch_order_to_api(order_id, variant, email, link)
        if not ok:
            # Never keep a customer's money for an order that didn't actually
            # go through - refund immediately and say so plainly, don't show
            # a success message for something that failed.
            db.refund_order(order_id)
            db.adjust_variant_stock(variant["id"], +1)
            text = t("api_order_failed", lang) if _has_key("api_order_failed") else (
                "⚠️ في مشكلة مؤقتة وطلبك فشل، وتم إرجاع فلوسك لرصيدك. جرب تاني بعد شوية، ولو تكرر كلم الدعم."
                if lang == "ar" else
                "⚠️ Something went wrong and your order couldn't go through — you've been refunded. "
                "Please try again shortly, or contact support if it keeps happening."
            )
            await respond(target, text)
            await notify_admin_new_order(context, db.get_user_by_id(user["id"]), service, variant, order_id,
                                          email, link, api_failure=error_text)
            return

    # Pay referral bonus if this is the referred user's first order
    if db.maybe_pay_referral_bonus(user["id"], config.REFERRAL_BONUS_EGP):
        referrer = db.get_user_by_id(user["referred_by"]) if user["referred_by"] else None
        if referrer:
            bonus_msg = (
                f"🎉 حصلت على {config.REFERRAL_BONUS_EGP:.0f} جنيه مكافأة إحالة!"
                if referrer["lang"] == "ar" else
                f"🎉 You earned {config.REFERRAL_BONUS_EGP:.0f} EGP referral bonus!"
            )
            try:
                await context.bot.send_message(referrer["telegram_id"], bonus_msg)
            except TelegramError:
                pass

    full_name = f"{service['name_ar'] if lang == 'ar' else service['name_en']} — {variant['name_ar'] if lang == 'ar' else variant['name_en']}"
    fresh_user = db.get_user_by_id(user["id"])
    price = format_price(variant["price_egp"], fresh_user["currency"])

    if delivered_content:
        # xprostore.store already handed over the goods - mark it delivered
        # right now and send the actual content, instead of the generic
        # "being processed" message.
        db.set_order_status(order_id, "delivered")
        text = (
            f"✅ تم تنفيذ طلبك فورًا!\n"
            f"الخدمة: {full_name}\n"
            f"السعر: {price}\n"
            f"رقم الطلب: #{order_id}\n\n"
            f"📦 التفاصيل:\n{delivered_content}"
            if lang == "ar" else
            f"✅ Your order was fulfilled instantly!\n"
            f"Service: {full_name}\n"
            f"Price: {price}\n"
            f"Order #{order_id}\n\n"
            f"📦 Details:\n{delivered_content}"
        )
    else:
        text = t("order_placed", lang, name=full_name, price=price, order_id=order_id)
    await respond(target, text)

    # Notify admin bot so it can be delivered / actioned
    await notify_admin_new_order(context, fresh_user, service, variant, order_id, email, link,
                                  delivered_instantly=bool(delivered_content))


def _has_key(key):
    try:
        t(key, "ar")
        return True
    except Exception:
        return False


def _is_ambiguous_api_error(e) -> bool:
    """True when we can't tell whether xprostore received/created the order:
    network error or timeout, 408/409/425/429, or any 5xx (e.g. a Cloudflare
    502 from their server). A clean 4xx (422 validation, 401, 402...) is a
    definite rejection and is NOT ambiguous."""
    code = getattr(e, "status_code", None)
    return code is None or code in (408, 409, 425, 429) or code >= 500


async def _create_order_with_retry(candidate_id, idempotency_key, order_id, custom_field_values, attempts=3):
    """create_order, retried on ambiguous failures with the SAME Idempotency-Key.
    Re-sending the same key is what makes a retry safe: if the first request
    did reach xprostore, they hand back that order instead of billing twice."""
    for attempt in range(attempts):
        try:
            return await asyncio.to_thread(
                xprostore_api.create_order, candidate_id, 1, idempotency_key,
                client_reference=f"order-{order_id}",
                custom_field_values=custom_field_values,
            )
        except xprostore_api.XProStoreError as e:
            if not _is_ambiguous_api_error(e):
                raise
            if attempt < attempts - 1:
                log.warning("xprostore order #%s via %s: transient error (%s), retrying with the same "
                            "idempotency key (%d/%d)", order_id, candidate_id, e, attempt + 1, attempts - 1)
                await asyncio.sleep(3 * (attempt + 1))
                continue
            e.ambiguous = True
            raise


async def dispatch_order_to_api(order_id, variant, email=None, link=None):
    """Places the order at xprostore.store for a variant linked via
    api_service_id. api_service_id may be a single ID or a comma-separated
    list ("13,129") for the same product listed under different xprostore
    service IDs (e.g. an EGP-priced and a USDT-priced listing) - each is
    tried in order, falling through to the next on failure, so whichever
    currency you actually have balance in gets used automatically.

    Returns (ok, error_text, delivered_content).

    delivered_content is the actual account/code to hand the customer right
    now, or None if xprostore.store hasn't produced it yet (a slower
    service) - in that case api_sync.py's background polling delivers it
    the moment it's ready.
    """
    candidates = [c.strip() for c in str(variant["api_service_id"]).split(",") if c.strip()]
    # What the customer typed after paying (email or link). It is wrapped per
    # candidate service below, because xprostore wants it in the shape of that
    # service's own declared custom field.
    customer_value = email or link
    preferred_key = (variant.get("api_field_key") or "").strip()

    last_error = None
    for candidate_id in candidates:
        # A distinct idempotency key per candidate service ID - these are
        # genuinely different listings at xprostore, so falling through to
        # the next one must not be treated as a retry of the same request.
        # Re-trying the SAME candidate (e.g. bot restart mid-flight) still
        # reuses this exact key, which is what stops double-billing.
        idempotency_key = f"order-{order_id}-{candidate_id}"
        try:
            custom_field_values = None
            if customer_value:
                custom_field_values = await asyncio.to_thread(
                    xprostore_api.build_custom_field_values, candidate_id, customer_value, preferred_key)
                if custom_field_values is None:
                    # service declares no custom field: keep the original simple form
                    custom_field_values = {"email": email} if email else {"link": link}
            resp = await _create_order_with_retry(
                candidate_id, idempotency_key, order_id, custom_field_values or None)
        except xprostore_api.XProStoreError as e:
            log.warning("xprostore order dispatch failed for local order #%s via service %s: %s",
                        order_id, candidate_id, e)
            last_error = e
            if getattr(e, "ambiguous", False):
                last_error = (f"{e}\n⚠️ ده خطأ من سيرفرهم (مش رفض للطلب)، فممكن الأوردر يكون اتسجل وانخصم عندهم "
                              f"فعلًا. افتح لوحة xprostore وادوّر على client_reference: order-{order_id} "
                              f"قبل أي تسليم يدوي.")
            db.set_order_api_info(order_id, api_status="failed", idempotency_key=idempotency_key,
                                   note=f"api_error (service {candidate_id}): {e}")
            continue  # try the next candidate ID, if any

        api_order_id = str(resp.get("id") or resp.get("order_id") or resp.get("data", {}).get("id") or "")
        api_status = str(resp.get("status") or "submitted")
        db.set_order_api_info(order_id, api_order_id=api_order_id or None, api_status=api_status,
                               idempotency_key=idempotency_key)

        # Most stock-account services (ready-made accounts, activation links)
        # are actually instant - the create-order response often already
        # carries the goods. Check that first.
        delivered = xprostore_api.extract_delivered_content(resp)
        if delivered:
            return True, None, delivered

        # Not in the create response and not already a final status - give
        # it a few short checks (a couple of seconds apart) in case
        # xprostore.store just needs a moment to attach it, so the customer
        # still gets it instantly instead of waiting for the next
        # background sync cycle.
        if api_order_id and api_status.lower() not in ("completed", "delivered", "done",
                                                        "failed", "cancelled", "canceled", "rejected"):
            for _ in range(3):
                await asyncio.sleep(2)
                try:
                    check = await asyncio.to_thread(xprostore_api.get_order, api_order_id)
                except xprostore_api.XProStoreError:
                    break
                delivered = xprostore_api.extract_delivered_content(check)
                new_status = str(check.get("status") or api_status)
                if new_status != api_status:
                    db.set_order_api_info(order_id, api_status=new_status)
                    api_status = new_status
                if delivered:
                    return True, None, delivered
                if api_status.lower() in ("failed", "cancelled", "canceled", "rejected"):
                    db.set_order_api_info(order_id, note=f"api reported: {api_status}")
                    last_error = f"xprostore رجّعت الحالة: {api_status}"
                    break
            else:
                # Genuinely still processing (never hit a terminal status) -
                # api_sync.py will pick it up and deliver it the moment
                # xprostore.store finishes.
                return True, None, None
            if isinstance(last_error, str):
                continue  # that candidate ended up failing too - try the next
            return True, None, None

        # Already a final status right from the create call.
        if api_status.lower() in ("completed", "delivered", "done"):
            return True, None, None
        if api_status.lower() in ("failed", "cancelled", "canceled", "rejected"):
            last_error = f"xprostore رجّعت الحالة: {api_status}"
            continue

    return False, str(last_error) if last_error else "كل محاولات الربط فشلت", None


async def notify_admin_new_order(context, user, service, variant, order_id, email, link=None, api_failure=None,
                                  delivered_instantly=False):
    from telegram import Bot
    admin_bot = Bot(token=config.ADMIN_BOT_TOKEN)
    if api_failure:
        lines = [f"🆕⚠️ طلب #{order_id} فشل تلقائيًا عبر API وتم استرجاع فلوس العميل"]
    elif delivered_instantly:
        lines = [f"🆕✅ طلب #{order_id} اتنفذ وتوصّل للعميل فورًا عبر API (مفيش حاجة تعملها)"]
    elif variant.get("api_service_id"):
        lines = [f"🆕🤖 طلب #{order_id} (تم إرساله تلقائيًا عبر API، لسه بيتنفذ)"]
    else:
        lines = [f"🆕 طلب جديد #{order_id}"]
    lines += [
        f"👤 العميل: {user['telegram_id']} (@{user['username']})",
        f"📦 الخدمة: {service['name_ar']} — {variant['name_ar']}",
        f"💵 السعر: {variant['price_egp']:.2f} EGP",
    ]
    if email:
        lines.append(f"📧 الإيميل: {email}")
    if link:
        lines.append(f"🔗 الرابط: {link}")
    if api_failure:
        lines.append(f"❌ سبب الفشل: {api_failure}")
        lines.append("↩️ الفلوس اترجعت للعميل تلقائيًا. لو الخدمة متاحة، وصّلها له يدويًا وسجّل التسليم يدوي.")
    text = "\n".join(lines)
    if api_failure:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ تم التسليم يدويًا", callback_data=f"admin_deliver:{order_id}")],
            [InlineKeyboardButton("✉️ راسل العميل", callback_data=f"admin_msg_order:{order_id}")],
        ])
    elif delivered_instantly:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✉️ راسل العميل", callback_data=f"admin_msg_order:{order_id}")],
        ])
    else:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ تم التسليم", callback_data=f"admin_deliver:{order_id}"),
             InlineKeyboardButton("♻️ إلغاء واسترجاع", callback_data=f"admin_refund:{order_id}")],
            [InlineKeyboardButton("✉️ راسل العميل", callback_data=f"admin_msg_order:{order_id}")],
        ])
    try:
        await admin_bot.send_message(config.ADMIN_ID, text, reply_markup=kb)
    except TelegramError as e:
        log.error("Failed to notify admin bot of new order: %s", e)


async def show_orders(target, lang, user):
    orders = db.list_orders_for_user(user["id"])
    if not orders:
        await respond(target, t("no_orders", lang))
        return
    rows = []
    for o in orders:
        emoji = STATUS_EMOJI.get(o["status"], "⏳")
        label = t("order_button", lang, id=o["id"], name=o["service_name_ar"], status_emoji=emoji)
        if len(label) > 60:
            label = label[:57] + "..."
        rows.append([InlineKeyboardButton(label, callback_data=f"order:{o['id']}")])
    await respond(target, t("orders_title", lang), reply_markup=InlineKeyboardMarkup(rows))


async def show_order_detail(query, lang, user, order_id):
    """Sends the full detail of a single order as its own message (a reply
    into the chat), not an edit of the orders list - so tapping several
    order buttons leaves a trail of detail messages, same as the X Pro
    Store bot."""
    order = db.get_order(order_id)
    if not order or order["user_id"] != user["id"]:
        await query.answer(t("no_orders", lang), show_alert=True)
        return
    date = datetime.fromtimestamp(order["created_at"]).strftime("%Y-%m-%d")
    price = format_price(order["price_egp"], user["currency"])
    status = t(STATUS_KEY.get(order["status"], "status_pending"), lang)
    extra = ""
    if order.get("email"):
        extra += t("order_email_line", lang, email=order["email"])
    if order.get("link"):
        extra += t("order_link_line", lang, link=order["link"])
    text = t(
        "order_detail", lang,
        id=order["id"], name=order["service_name_ar"], price=price,
        date=date, status=status, extra=extra,
    )
    await query.message.reply_text(text)


async def show_profile(target, lang, user):
    joined = datetime.fromtimestamp(user["join_date"]).strftime("%Y-%m-%d")
    currency_label = t("egp", lang) if user["currency"] == "egp" else t("usd", lang)
    text = t(
        "profile_title", lang,
        id=user["telegram_id"],
        phone=user["phone"] or t("not_set", lang),
        joined=joined,
        currency=currency_label,
        total_orders=user["total_orders"],
        completed=user["completed_orders"],
        spent=format_price(user["total_spent"], user["currency"]),
        balance=format_price(user["balance"], user["currency"]),
        ref_earnings=format_price(user["referral_earnings"], user["currency"]),
    )
    await respond(target, text)


async def show_referral(target, context, lang, user):
    me = await context.bot.get_me()
    link = f"https://t.me/{me.username}?start={user['referral_code']}"
    text = t("referral_title", lang, bonus=f"{config.REFERRAL_BONUS_EGP:.0f} EGP", count=user["referral_count"], link=link)
    await respond(target, text, disable_web_page_preview=True)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tg_user = update.effective_user
    user = db.get_or_create_user(tg_user.id, tg_user.username)
    if await guard_banned(update, user):
        return
    lang = user["lang"]
    text_in = update.message.text.strip()
    awaiting = context.user_data.get("awaiting")

    # Step 1: are we mid-flow waiting for a specific free-text reply?
    if awaiting:
        kind = awaiting[0]

        if kind == "email":
            variant_id = awaiting[1]
            email = text_in
            if not EMAIL_RE.match(email):
                await update.message.reply_text(t("invalid_email", lang))
                return
            variant = db.get_variant(variant_id)
            if not variant:
                context.user_data.pop("awaiting", None)
                return
            context.user_data.pop("awaiting", None)
            await finalize_order(update.message, context, lang, user, variant, email=email)
            return

        elif kind == "link":
            variant_id = awaiting[1]
            link = text_in
            if len(link) < 4 or " " in link:
                await update.message.reply_text(t("invalid_link", lang))
                return
            variant = db.get_variant(variant_id)
            if not variant:
                context.user_data.pop("awaiting", None)
                return
            context.user_data.pop("awaiting", None)
            await finalize_order(update.message, context, lang, user, variant, link=link)
            return

        elif kind == "topup_amount":
            method = awaiting[1]
            amount = parse_money(text_in)
            if amount is None:
                await update.message.reply_text(t("invalid_amount", lang))
                return
            usd = rate = None
            if method == "bp":
                # Binance deposits are in USD: credit EGP at the deposit rate (1$ = 50 EGP by default)
                usd, rate = amount, binance_rate()
                amount = round(usd * rate, 2)
            context.user_data["awaiting"] = ("topup_reference", method, amount, usd, rate)
            ref_prompt = "ask_topup_reference_vf" if method == "vf" else "ask_topup_reference_bp"
            if usd is not None:
                await update.message.reply_text(
                    t("topup_bp_converted", lang, usd=f"{usd:g}", rate=f"{rate:g}", egp=f"{amount:g}"))
            await update.message.reply_text(t(ref_prompt, lang))
            return

        elif kind == "topup_reference":
            method, amount = awaiting[1], awaiting[2]
            usd = awaiting[3] if len(awaiting) > 3 else None
            rate = awaiting[4] if len(awaiting) > 4 else None
            reference = text_in.strip()
            if not reference:
                await update.message.reply_text(t("topup_bad_format", lang))
                return
            context.user_data.pop("awaiting", None)
            topup_id = db.create_topup(user["id"], method, amount, reference)
            await update.message.reply_text(t("topup_submitted", lang))
            await notify_admin_new_topup(context, user, method, amount, reference, topup_id, usd=usd, rate=rate)
            return

    # Step 2: is this one of the persistent bottom-menu buttons?
    action = MENU_LOOKUP.get(text_in)
    if action == "services":
        await show_categories(update.message, lang)
    elif action == "profile":
        await show_profile(update.message, lang, user)
    elif action == "orders":
        await show_orders(update.message, lang, user)
    elif action == "balance":
        bal = format_price(user["balance"], user["currency"])
        await update.message.reply_text(t("balance_title", lang, balance=bal))
    elif action == "topup":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("Vodafone Cash 💵", callback_data="topup:vf")],
            [InlineKeyboardButton("Binance Pay 💰", callback_data="topup:bp")],
        ])
        await update.message.reply_text(t("topup_title", lang), reply_markup=kb)
    elif action == "support":
        text = t("support_title", lang, user=config.SUPPORT_USERNAME, channel=config.SUPPORT_CHANNEL)
        await update.message.reply_text(text)
    elif action == "currency":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(t("egp", lang), callback_data="setcur:egp"),
             InlineKeyboardButton(t("usd", lang), callback_data="setcur:usd")],
        ])
        await update.message.reply_text(t("currency_title", lang), reply_markup=kb)
    elif action == "lang":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🇪🇬 العربية", callback_data="setlang:ar"),
             InlineKeyboardButton("🇬🇧 English", callback_data="setlang:en")],
        ])
        await update.message.reply_text(t("lang_title", lang), reply_markup=kb)
    elif action == "referral":
        await show_referral(update.message, context, lang, user)
    else:
        # Unrecognized free text - just resurface the bottom menu
        await update.message.reply_text(t("welcome", lang), reply_markup=main_reply_keyboard(lang))


async def notify_admin_new_topup(context, user, method, amount, reference, topup_id, usd=None, rate=None):
    from telegram import Bot
    admin_bot = Bot(token=config.ADMIN_BOT_TOKEN)
    method_label = "Vodafone Cash" if method == "vf" else "Binance Pay"
    ref_label = "رقم الهاتف" if method == "vf" else "Order ID"
    text = (
        f"💳 طلب شحن رصيد #{topup_id}\n"
        f"👤 العميل: {user['telegram_id']} (@{user['username']})\n"
        f"💰 الطريقة: {method_label}\n"
        f"{ref_label}: {reference}\n"
        + (f"💵 المبلغ: {usd:g} USD × {rate:g} = {amount:.2f} EGP (هيتضاف بعد التأكيد)"
           if usd is not None else f"💵 المبلغ: {amount:.2f} EGP")
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ تأكيد", callback_data=f"admin_topup_ok:{topup_id}"),
         InlineKeyboardButton("❌ رفض", callback_data=f"admin_topup_no:{topup_id}")],
    ])
    try:
        await admin_bot.send_message(config.ADMIN_ID, text, reply_markup=kb)
    except TelegramError as e:
        log.error("Failed to notify admin bot of new topup: %s", e)


def build_app():
    db.init_db()
    app = ApplicationBuilder().token(config.CUSTOMER_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    return app


if __name__ == "__main__":
    application = build_app()
    log.info("Customer bot starting...")
    application.run_polling()