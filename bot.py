# -*- coding: utf-8 -*-
import logging
import sqlite3
import asyncio
import os
import sys
import json
import aiohttp
from datetime import datetime, timedelta
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import (
    Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery,
    ReplyKeyboardMarkup, KeyboardButton, LabeledPrice, PreCheckoutQuery
)
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiohttp import web
from dotenv import load_dotenv

# ---------------------- تحميل الإعدادات ----------------------
load_dotenv()
TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "849959127"))
WEBHOOK_PORT = int(os.getenv("WEBHOOK_PORT", "8080"))

if not TOKEN:
    logging.error("❌ BOT_TOKEN غير موجود في .env")
    sys.exit(1)

# إصلاح: إزالة الجلسة المخصصة لتجنب خطأ "no running event loop"
bot = Bot(token=TOKEN)
storage = MemoryStorage()
dp = Dispatcher(storage=storage)

# ---------------------- دالة إرسال إشعار للمدير (آمنة) ----------------------
async def notify_admin(text: str, parse_mode: str = None):
    try:
        await bot.send_message(ADMIN_ID, text, parse_mode=parse_mode)
    except Exception as e:
        logging.error(f"⚠️ فشل إرسال إشعار للمدير {ADMIN_ID}: {e}")

# ---------------------- إعداد قاعدة البيانات (مع ترقية تلقائية) ----------------------
def setup_db():
    conn = sqlite3.connect("devbot_data.db")
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY, username TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE)''')
    c.execute('''CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, price REAL,
                description TEXT, photo_id TEXT, cat_id INTEGER)''')
    for col, col_type in [('stock', 'INTEGER DEFAULT 0'),
                          ('is_featured', 'INTEGER DEFAULT 0'),
                          ('times_sold', 'INTEGER DEFAULT 0'),
                          ('images', 'TEXT')]:
        try:
            c.execute(f"ALTER TABLE products ADD COLUMN {col} {col_type}")
        except sqlite3.OperationalError:
            pass
    c.execute('''CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
                product_name TEXT, price REAL, status TEXT, order_date DATETIME)''')
    c.execute('''CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY, value TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS invoices (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
                payload TEXT, amount INTEGER, status TEXT, gateway TEXT,
                created_at DATETIME)''')
    try:
        c.execute("ALTER TABLE invoices ADD COLUMN coupon_code TEXT")
    except sqlite3.OperationalError:
        pass
    c.execute('''CREATE TABLE IF NOT EXISTS coupons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE NOT NULL,
                discount_percent INTEGER NOT NULL,
                max_uses INTEGER DEFAULT 1,
                used_count INTEGER DEFAULT 0,
                expires_at DATETIME,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP)''')
    defaults = [
        ('bot_name', 'Devbot'),
        ('support_link', 'https://t.me/Ahmadas9090'),
        ('welcome_msg', 'مرحباً بك في بوت المتجر الرسمي 🤖'),
        ('sub_channel', '@None'),
        ('sub_status', 'OFF'),
        ('payment_enabled', 'OFF'),
        ('payment_gateway', 'none'),
        ('paymob_api_key', ''),
        ('paymob_integration_id', ''),
        ('paymob_iframe_id', ''),
        ('paymob_hmac_secret', ''),
        ('stars_enabled', 'ON'),
        ('stripe_token', '')
    ]
    for k, v in defaults:
        c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
    conn.commit()
    conn.close()

def get_config(key):
    conn = sqlite3.connect("devbot_data.db")
    c = conn.cursor()
    c.execute("SELECT value FROM settings WHERE key = ?", (key,))
    r = c.fetchone()
    conn.close()
    return r[0] if r else ""

def set_config(key, value):
    conn = sqlite3.connect("devbot_data.db")
    c = conn.cursor()
    c.execute("UPDATE settings SET value = ? WHERE key = ?", (value, key))
    conn.commit()
    conn.close()

setup_db()

# ---------------------- حالات FSM ----------------------
class AddProduct(StatesGroup):
    waiting_for_category = State()
    waiting_for_name = State()
    waiting_for_price = State()
    waiting_for_desc = State()
    waiting_for_stock = State()
    waiting_for_photo = State()
    waiting_for_additional_photos = State()

class CategoryState(StatesGroup):
    waiting_for_cat_name = State()

class SettingsState(StatesGroup):
    waiting_for_bot_name = State()
    waiting_for_support_link = State()
    waiting_for_welcome_msg = State()
    waiting_for_sub_channel = State()

class BroadcastState(StatesGroup):
    waiting_for_msg = State()

class GatewaySettings(StatesGroup):
    waiting_for_paymob_api = State()
    waiting_for_paymob_integration = State()
    waiting_for_paymob_iframe = State()
    waiting_for_paymob_hmac = State()
    waiting_for_stripe_token = State()

class CouponState(StatesGroup):
    waiting_for_code = State()
    waiting_for_discount = State()
    waiting_for_max_uses = State()
    waiting_for_expiry_days = State()

class CheckoutState(StatesGroup):
    waiting_for_coupon = State()

# ---------------------- دوال مساعدة ----------------------
async def check_sub(user_id):
    status = get_config('sub_status')
    channel = get_config('sub_channel')
    if status == "OFF" or channel == "@None":
        return True
    try:
        member = await bot.get_chat_member(chat_id=channel, user_id=user_id)
        return member.status in ["member", "administrator", "creator"]
    except:
        return False

def main_user_kb():
    kb = [
        [KeyboardButton(text="🏠 القائمة الرئيسية")],
        [KeyboardButton(text="🔥 الأكثر مبيعاً"), KeyboardButton(text="🛒 تصفح الأقسام")],
        [KeyboardButton(text="📦 طلباتي"), KeyboardButton(text="🛒 عربة التسوق")],
        [KeyboardButton(text="📞 الدعم الفني")]
    ]
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)

def admin_menu():
    pay_status = "🟢 مفعل" if get_config('payment_enabled') == "ON" else "🔴 معطل"
    sub_text = "🟢 مفعل" if get_config('sub_status') == "ON" else "🔴 معطل"
    gateway = get_config('payment_gateway')
    gateway_names = {'none': '🚫 لا يوجد', 'stars': '⭐ Telegram Stars', 'paymob': '🏦 Paymob', 'stripe': '💳 Stripe'}
    gateway_text = gateway_names.get(gateway, gateway)
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ إضافة منتج", callback_data="add_prod"), InlineKeyboardButton(text="📂 إنشاء قسم", callback_data="add_cat")],
        [InlineKeyboardButton(text="📥 إدارة الطلبات", callback_data="manage_orders")],
        [InlineKeyboardButton(text="📊 الإحصائيات", callback_data="stats"), InlineKeyboardButton(text="📢 إذاعة", callback_data="broadcast_start")],
        [InlineKeyboardButton(text=f"🔑 إشتراك إجباري: {sub_text}", callback_data="toggle_sub")],
        [InlineKeyboardButton(text="📢 قناة الاشتراك", callback_data="change_sub"), InlineKeyboardButton(text="📝 رسالة الترحيب", callback_data="change_welcome")],
        [InlineKeyboardButton(text="🤖 اسم البوت", callback_data="change_name"), InlineKeyboardButton(text="🎧 حساب الدعم", callback_data="change_support")],
        [InlineKeyboardButton(text="🗑 حذف منتج", callback_data="manage_delete"), InlineKeyboardButton(text="📂 حذف قسم", callback_data="manage_del_cat")],
        [InlineKeyboardButton(text="⭐ إدارة المنتجات المميزة", callback_data="manage_featured")],
        [InlineKeyboardButton(text="⚠️ حذف كل المنتجات", callback_data="confirm_delete_all")],
        [InlineKeyboardButton(text="🔄 تصفير الطلبات", callback_data="confirm_reset_orders"), InlineKeyboardButton(text="📉 تصفير الإحصائيات", callback_data="confirm_reset_stats")],
        [InlineKeyboardButton(text=f"💳 نظام الدفع: {pay_status}", callback_data="toggle_payment")],
        [InlineKeyboardButton(text=f"🏧 البوابة: {gateway_text}", callback_data="change_gateway")],
        [InlineKeyboardButton(text="🔑 إعدادات البوابة", callback_data="gateway_settings")],
        [InlineKeyboardButton(text="🎫 إدارة الكوبونات", callback_data="manage_coupons")],
        [InlineKeyboardButton(text="🔄 تحديث القائمة", callback_data="back_adm")]
    ])

def validate_coupon(code):
    conn = sqlite3.connect("devbot_data.db")
    c = conn.cursor()
    c.execute("SELECT id, discount_percent, max_uses, used_count, expires_at FROM coupons WHERE code = ?", (code.upper(),))
    coupon = c.fetchone()
    conn.close()
    if not coupon:
        return None, "❌ الكود غير صالح"
    now = datetime.now()
    if coupon[4]:
        expires_at = datetime.strptime(coupon[4], "%Y-%m-%d %H:%M:%S")
        if now > expires_at:
            return None, "❌ انتهت صلاحية الكود"
    if coupon[3] >= coupon[2]:
        return None, "❌ تم استخدام الكود بالكامل"
    return coupon, None

def apply_coupon(coupon_id, code):
    conn = sqlite3.connect("devbot_data.db")
    c = conn.cursor()
    c.execute("UPDATE coupons SET used_count = used_count + 1 WHERE id = ?", (coupon_id,))
    conn.commit()
    conn.close()

# ---------------------- متغيرات عامة ----------------------
user_carts = {}
user_temp_coupon = {}

# ---------------------- أوامر أساسية ----------------------
@dp.message(Command("admin"))
async def cmd_admin(m: Message):
    if m.from_user.id == ADMIN_ID:
        await m.answer("🛠 أهلاً بك في لوحة الإدارة:", reply_markup=admin_menu())
    else:
        await m.answer("⚠️ هذا الأمر مخصص للمدير فقط.")

@dp.message(Command("start"))
async def cmd_start(m: Message):
    if not await check_sub(m.from_user.id):
        channel = get_config('sub_channel')
        btn = [[InlineKeyboardButton(text="✅ إضغط هنا للاشتراك", url=f"https://t.me/{channel.replace('@','')}")],
               [InlineKeyboardButton(text="🔄 تم الاشتراك (تفعيل)", callback_data="check_again")]]
        return await m.answer(f"⚠️ يجب الاشتراك بالقناة أولاً:\n{channel}", reply_markup=InlineKeyboardMarkup(inline_keyboard=btn))
    conn = sqlite3.connect("devbot_data.db")
    conn.execute("INSERT OR IGNORE INTO users (user_id, username) VALUES (?, ?)", (m.from_user.id, m.from_user.username))
    conn.commit()
    conn.close()
    await m.answer(get_config('welcome_msg'), reply_markup=main_user_kb())

@dp.callback_query(F.data == "check_again")
async def cb_check_again(c: CallbackQuery):
    if await check_sub(c.from_user.id):
        await c.message.delete()
        await cmd_start(c.message)
    else:
        await c.answer("❌ لم تشترك بعد!", show_alert=True)

@dp.message(F.text == "🏠 القائمة الرئيسية")
async def msg_home(m: Message):
    await cmd_start(m)

@dp.message(F.text == "📞 الدعم الفني")
async def msg_support(m: Message):
    await m.answer(f"للتواصل مع الدعم:\n{get_config('support_link')}")

@dp.callback_query(F.data == "back_adm")
async def cb_back_adm(c: CallbackQuery):
    await c.message.edit_text("🛠 لوحة الإدارة:", reply_markup=admin_menu())

@dp.callback_query(F.data == "toggle_sub")
async def cb_toggle_sub(c: CallbackQuery):
    new = "ON" if get_config('sub_status') == "OFF" else "OFF"
    set_config('sub_status', new)
    await c.message.edit_reply_markup(reply_markup=admin_menu())
    await c.answer(f"الاشتراك الإجباري: {new}")

# ---------------------- إدارة الكوبونات ----------------------
@dp.callback_query(F.data == "manage_coupons")
async def cb_manage_coupons(c: CallbackQuery):
    conn = sqlite3.connect("devbot_data.db")
    coupons = conn.execute("SELECT id, code, discount_percent, max_uses, used_count, expires_at FROM coupons ORDER BY id DESC").fetchall()
    conn.close()
    text = "🎫 إدارة الكوبونات\n\n"
    if coupons:
        for cp in coupons[:10]:
            exp = cp[5] if cp[5] else "لا نهائي"
            text += f"• <code>{cp[1]}</code> - خصم {cp[2]}% (استخدم {cp[4]}/{cp[3]} مرة) - ينتهي: {exp}\n"
    else:
        text += "لا توجد كوبونات حالياً."
    btns = [
        [InlineKeyboardButton(text="➕ إنشاء كوبون جديد", callback_data="create_coupon")],
        [InlineKeyboardButton(text="🗑 حذف كوبون", callback_data="delete_coupon_select")],
        [InlineKeyboardButton(text="⬅️ عودة", callback_data="back_adm")]
    ]
    await c.message.edit_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))

@dp.callback_query(F.data == "create_coupon")
async def cb_create_coupon(c: CallbackQuery, state: FSMContext):
    await c.message.edit_text("📝 أرسل كود الكوبون (أحرف إنجليزية وأرقام فقط):")
    await state.set_state(CouponState.waiting_for_code)

@dp.message(CouponState.waiting_for_code)
async def msg_coupon_code(m: Message, state: FSMContext):
    code = m.text.strip().upper()
    if not code.isalnum():
        return await m.answer("❌ الكود يجب أن يحتوي على أحرف وأرقام فقط.")
    conn = sqlite3.connect("devbot_data.db")
    exists = conn.execute("SELECT id FROM coupons WHERE code = ?", (code,)).fetchone()
    conn.close()
    if exists:
        return await m.answer("❌ هذا الكود مستخدم بالفعل.")
    await state.update_data(code=code)
    await m.answer("💰 أدخل نسبة الخصم (رقم صحيح بين 1 و 100):")
    await state.set_state(CouponState.waiting_for_discount)

@dp.message(CouponState.waiting_for_discount)
async def msg_coupon_discount(m: Message, state: FSMContext):
    try:
        discount = int(m.text.strip())
        if not 1 <= discount <= 100:
            raise ValueError
    except:
        return await m.answer("❌ النسبة يجب أن تكون رقماً بين 1 و 100.")
    await state.update_data(discount=discount)
    await m.answer("🔢 أقصى عدد مرات استخدام (اتركه فارغاً لاستخدام واحد فقط):")
    await state.set_state(CouponState.waiting_for_max_uses)

@dp.message(CouponState.waiting_for_max_uses)
async def msg_coupon_max_uses(m: Message, state: FSMContext):
    txt = m.text.strip()
    max_uses = 1
    if txt:
        try:
            max_uses = int(txt)
            if max_uses < 1:
                raise ValueError
        except:
            return await m.answer("❌ يجب أن يكون رقماً صحيحاً أكبر من 0.")
    await state.update_data(max_uses=max_uses)
    await m.answer("📅 عدد أيام الصلاحية (اتركه فارغاً لعدم الانتهاء):")
    await state.set_state(CouponState.waiting_for_expiry_days)

@dp.message(CouponState.waiting_for_expiry_days)
async def msg_coupon_expiry(m: Message, state: FSMContext):
    data = await state.get_data()
    days = m.text.strip()
    expires_at = None
    if days:
        try:
            days = int(days)
            if days <= 0:
                raise ValueError
            expires_at = (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        except:
            return await m.answer("❌ أدخل رقماً صحيحاً موجباً.")
    conn = sqlite3.connect("devbot_data.db")
    conn.execute("INSERT INTO coupons (code, discount_percent, max_uses, expires_at) VALUES (?, ?, ?, ?)",
                 (data['code'], data['discount'], data['max_uses'], expires_at))
    conn.commit()
    conn.close()
    await m.answer(f"✅ تم إنشاء الكوبون <code>{data['code']}</code> بنجاح!", reply_markup=admin_menu(), parse_mode="HTML")
    await state.clear()

@dp.callback_query(F.data == "delete_coupon_select")
async def cb_delete_coupon_select(c: CallbackQuery):
    conn = sqlite3.connect("devbot_data.db")
    coupons = conn.execute("SELECT id, code FROM coupons").fetchall()
    conn.close()
    if not coupons:
        return await c.answer("لا توجد كوبونات للحذف.", show_alert=True)
    btns = [[InlineKeyboardButton(text=f"❌ {cp[1]}", callback_data=f"delcoupon_{cp[0]}")] for cp in coupons]
    btns.append([InlineKeyboardButton(text="⬅️ عودة", callback_data="manage_coupons")])
    await c.message.edit_text("اختر الكوبون المراد حذفه:", reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))

@dp.callback_query(F.data.startswith("delcoupon_"))
async def cb_del_coupon_exec(c: CallbackQuery):
    cid = c.data.split("_")[1]
    conn = sqlite3.connect("devbot_data.db")
    conn.execute("DELETE FROM coupons WHERE id = ?", (cid,))
    conn.commit()
    conn.close()
    await c.answer("✅ تم حذف الكوبون")
    await cb_manage_coupons(c)

# ---------------------- إدارة الطلبات ----------------------
@dp.message(F.text == "📦 طلباتي")
async def msg_my_orders(m: Message):
    conn = sqlite3.connect("devbot_data.db")
    orders = conn.execute("SELECT id, product_name, status FROM orders WHERE user_id=? ORDER BY id DESC", (m.from_user.id,)).fetchall()
    conn.close()
    if not orders:
        return await m.answer("لا توجد طلبات سابقة.")
    text = "📦 قائمة طلباتك:\n" + "\n".join([f"🆔 #{o[0]} | {o[1]} | الحالة: {o[2]}" for o in orders])
    await m.answer(text)

@dp.callback_query(F.data == "manage_orders")
async def cb_manage_orders(c: CallbackQuery):
    conn = sqlite3.connect("devbot_data.db")
    orders = conn.execute("SELECT id, product_name, status FROM orders ORDER BY id DESC LIMIT 20").fetchall()
    conn.close()
    if not orders:
        return await c.answer("لا توجد طلبات حالياً.")
    btns = [[InlineKeyboardButton(text=f"#{o[0]} - {o[1]}", callback_data=f"vieworder_{o[0]}")] for o in orders]
    btns.append([InlineKeyboardButton(text="⬅️ عودة", callback_data="back_adm")])
    await c.message.edit_text("📥 قائمة الطلبات الواردة:", reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))

@dp.callback_query(F.data.startswith("vieworder_"))
async def cb_view_order(c: CallbackQuery):
    oid = c.data.split("_")[1]
    conn = sqlite3.connect("devbot_data.db")
    o = conn.execute("SELECT id, user_id, product_name, price, status, order_date FROM orders WHERE id=?", (oid,)).fetchone()
    conn.close()
    if not o:
        return await c.answer("الطلب غير موجود", show_alert=True)
    text = f"🆔 رقم الطلب: {o[0]}\n👤 ID الزبون: {o[1]}\n📦 المنتج: {o[2]}\n💰 السعر: {o[3]}$\n📊 الحالة: {o[4]}"
    btns = [
        [InlineKeyboardButton(text="✅ مكتمل", callback_data=f"status_{o[0]}_مكتمل"), InlineKeyboardButton(text="❌ ملغى", callback_data=f"status_{o[0]}_ملغى")],
        [InlineKeyboardButton(text="⏳ قيد المعالجة", callback_data=f"status_{o[0]}_قيد المعالجة")],
        [InlineKeyboardButton(text="⬅️ عودة", callback_data="manage_orders")]
    ]
    await c.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))

@dp.callback_query(F.data.startswith("status_"))
async def cb_update_status(c: CallbackQuery):
    _, oid, new_s = c.data.split("_")
    conn = sqlite3.connect("devbot_data.db")
    conn.execute("UPDATE orders SET status=? WHERE id=?", (new_s, oid))
    uid = conn.execute("SELECT user_id FROM orders WHERE id=?", (oid,)).fetchone()[0]
    conn.commit()
    conn.close()
    try:
        await bot.send_message(uid, f"🔔 تم تحديث حالة طلبك #{oid} إلى: {new_s}")
    except:
        pass
    await cb_view_order(c)

# ---------------------- تصفير البيانات ----------------------
@dp.callback_query(F.data == "confirm_reset_orders")
async def cb_confirm_reset_orders(c: CallbackQuery):
    btns = [[InlineKeyboardButton(text="⚠️ نعم، حذف كل الطلبات", callback_data="reset_orders_now")], [InlineKeyboardButton(text="❌ إلغاء", callback_data="back_adm")]]
    await c.message.edit_text("❗ هل أنت متأكد من حذف جميع سجلات الطلبات نهائياً؟", reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))

@dp.callback_query(F.data == "reset_orders_now")
async def cb_reset_orders_now(c: CallbackQuery):
    conn = sqlite3.connect("devbot_data.db")
    conn.execute("DELETE FROM orders")
    conn.commit()
    conn.close()
    await c.answer("✅ تم تصفير جميع الطلبات", show_alert=True)
    await cb_back_adm(c)

@dp.callback_query(F.data == "confirm_reset_stats")
async def cb_confirm_reset_stats(c: CallbackQuery):
    btns = [[InlineKeyboardButton(text="⚠️ نعم، تصفير الإحصائيات", callback_data="reset_stats_now")], [InlineKeyboardButton(text="❌ إلغاء", callback_data="back_adm")]]
    await c.message.edit_text("❗ تصفير الإحصائيات سيؤدي لحذف سجل المبيعات والطلبات لحساب الأرباح من جديد. استمرار؟", reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))

@dp.callback_query(F.data == "reset_stats_now")
async def cb_reset_stats_now(c: CallbackQuery):
    conn = sqlite3.connect("devbot_data.db")
    conn.execute("DELETE FROM orders")
    conn.commit()
    conn.close()
    await c.answer("✅ تم تصفير الإحصائيات بنجاح", show_alert=True)
    await cb_back_adm(c)

# ---------------------- إدارة الأقسام والمنتجات ----------------------
@dp.callback_query(F.data == "add_cat")
async def cb_add_cat(c: CallbackQuery, state: FSMContext):
    await c.message.edit_text("📂 أرسل اسم القسم الجديد:")
    await state.set_state(CategoryState.waiting_for_cat_name)

@dp.message(CategoryState.waiting_for_cat_name)
async def msg_cat_name(m: Message, state: FSMContext):
    name = m.text.strip()
    if not name:
        return await m.answer("❌ لا يمكن أن يكون الاسم فارغاً.")
    conn = sqlite3.connect("devbot_data.db")
    try:
        conn.execute("INSERT INTO categories (name) VALUES (?)", (name,))
        conn.commit()
        await m.answer("✅ تم إنشاء القسم", reply_markup=admin_menu())
    except sqlite3.IntegrityError:
        await m.answer("❌ هذا القسم موجود بالفعل.")
    finally:
        conn.close()
        await state.clear()

@dp.callback_query(F.data == "manage_del_cat")
async def cb_manage_del_cat(c: CallbackQuery):
    conn = sqlite3.connect("devbot_data.db")
    cats = conn.execute("SELECT id, name FROM categories").fetchall()
    conn.close()
    if not cats:
        return await c.answer("لا توجد أقسام لحذفها.", show_alert=True)
    btns = [[InlineKeyboardButton(text=f"🗑 حذف: {cat[1]}", callback_data=f"delcat_{cat[0]}")] for cat in cats]
    btns.append([InlineKeyboardButton(text="⬅️ عودة", callback_data="back_adm")])
    await c.message.edit_text("⚠️ تحذير: حذف القسم سيحذف جميع المنتجات بداخله أيضاً!", reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))

@dp.callback_query(F.data.startswith("delcat_"))
async def cb_del_cat_exec(c: CallbackQuery):
    cid = c.data.split("_")[1]
    conn = sqlite3.connect("devbot_data.db")
    conn.execute("DELETE FROM categories WHERE id=?", (cid,))
    conn.execute("DELETE FROM products WHERE cat_id=?", (cid,))
    conn.commit()
    conn.close()
    await c.answer("✅ تم حذف القسم ومنتجاته")
    await cb_manage_del_cat(c)

# إضافة منتج مع صور متعددة
@dp.callback_query(F.data == "add_prod")
async def cb_add_prod(c: CallbackQuery, state: FSMContext):
    conn = sqlite3.connect("devbot_data.db")
    cats = conn.execute("SELECT id, name FROM categories").fetchall()
    conn.close()
    if not cats:
        return await c.answer("أنشئ قسماً أولاً!", show_alert=True)
    btns = [[InlineKeyboardButton(text=cat[1], callback_data=f"setcat_{cat[0]}")] for cat in cats]
    await c.message.edit_text("📁 اختر القسم:", reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))
    await state.set_state(AddProduct.waiting_for_category)

@dp.callback_query(F.data.startswith("setcat_"), AddProduct.waiting_for_category)
async def cb_setcat(c: CallbackQuery, state: FSMContext):
    await state.update_data(cat_id=c.data.split("_")[1])
    await c.message.edit_text("📦 اسم المنتج:")
    await state.set_state(AddProduct.waiting_for_name)

@dp.message(AddProduct.waiting_for_name)
async def msg_prod_name(m: Message, state: FSMContext):
    name = m.text.strip()
    if not name:
        return await m.answer("❌ الاسم مطلوب.")
    await state.update_data(name=name)
    await m.answer("💰 السعر:")
    await state.set_state(AddProduct.waiting_for_price)

@dp.message(AddProduct.waiting_for_price)
async def msg_prod_price(m: Message, state: FSMContext):
    try:
        price = float(m.text.strip())
        if price < 0:
            raise ValueError
    except:
        return await m.answer("❌ السعر يجب أن يكون رقماً موجباً.")
    await state.update_data(price=price)
    await m.answer("📝 الوصف:")
    await state.set_state(AddProduct.waiting_for_desc)

@dp.message(AddProduct.waiting_for_desc)
async def msg_prod_desc(m: Message, state: FSMContext):
    desc = m.text.strip()
    await state.update_data(desc=desc if desc else "لا يوجد وصف")
    await m.answer("📦 الكمية المتوفرة (عدد صحيح):")
    await state.set_state(AddProduct.waiting_for_stock)

@dp.message(AddProduct.waiting_for_stock)
async def msg_prod_stock(m: Message, state: FSMContext):
    try:
        stock = int(m.text.strip())
        if stock < 0:
            raise ValueError
    except:
        return await m.answer("❌ الكمية يجب أن تكون رقماً صحيحاً موجباً.")
    await state.update_data(stock=stock)
    await m.answer("🖼 أرسل الصورة الرئيسية للمنتج (أو أرسل 'لا' إذا لا توجد صورة):")
    await state.set_state(AddProduct.waiting_for_photo)

@dp.message(AddProduct.waiting_for_photo)
async def msg_prod_photo(m: Message, state: FSMContext):
    if m.photo:
        photo_id = m.photo[-1].file_id
        await state.update_data(photo_id=photo_id)
    else:
        if m.text and m.text.strip().lower() == 'لا':
            await state.update_data(photo_id=None)
        else:
            return await m.answer("❌ أرسل صورة صالحة أو كلمة 'لا'.")
    await m.answer("📸 يمكنك الآن إرسال صور إضافية للمنتج (حتى 5 صور). أرسل الصور واحدة تلو الأخرى، ثم أرسل 'تم' عند الانتهاء.")
    await state.update_data(additional_photos=[])
    await state.set_state(AddProduct.waiting_for_additional_photos)

@dp.message(AddProduct.waiting_for_additional_photos)
async def msg_prod_additional_photos(m: Message, state: FSMContext):
    data = await state.get_data()
    additional_photos = data.get('additional_photos', [])
    if m.text and m.text.strip().lower() == 'تم':
        images_json = json.dumps(additional_photos) if additional_photos else None
        conn = sqlite3.connect("devbot_data.db")
        conn.execute(
            "INSERT INTO products (name, price, description, photo_id, cat_id, stock, images, is_featured) VALUES (?,?,?,?,?,?,?,?)",
            (data['name'], data['price'], data['desc'], data.get('photo_id'), data['cat_id'], data['stock'], images_json, 0)
        )
        conn.commit()
        conn.close()
        await m.answer("✅ تم إضافة المنتج بنجاح مع الصور الإضافية!", reply_markup=admin_menu())
        await state.clear()
    elif m.photo:
        if len(additional_photos) >= 5:
            return await m.answer("⚠️ يمكنك إضافة 5 صور كحد أقصى. أرسل 'تم' للحفظ.")
        photo_id = m.photo[-1].file_id
        additional_photos.append(photo_id)
        await state.update_data(additional_photos=additional_photos)
        await m.answer(f"✅ تمت إضافة الصورة ({len(additional_photos)}/5). أرسل صورة أخرى أو 'تم' للحفظ.")
    else:
        await m.answer("❌ أرسل صورة صالحة أو كلمة 'تم' للإنهاء.")

# ---------------------- حذف المنتجات ----------------------
@dp.callback_query(F.data == "manage_delete")
async def cb_manage_delete(c: CallbackQuery):
    conn = sqlite3.connect("devbot_data.db")
    prods = conn.execute("SELECT id, name FROM products").fetchall()
    conn.close()
    if not prods:
        return await c.answer("لا توجد منتجات.", show_alert=True)
    btns = [[InlineKeyboardButton(text=f"❌ {p[1]}", callback_data=f"delprod_{p[0]}")] for p in prods]
    btns.append([InlineKeyboardButton(text="⬅️ عودة", callback_data="back_adm")])
    await c.message.edit_text("🗑 اختر منتجاً لحذفه:", reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))

@dp.callback_query(F.data.startswith("delprod_"))
async def cb_del_prod(c: CallbackQuery):
    pid = c.data.split("_")[1]
    conn = sqlite3.connect("devbot_data.db")
    conn.execute("DELETE FROM products WHERE id=?", (pid,))
    conn.commit()
    conn.close()
    await c.answer("✅ تم حذف المنتج")
    await cb_manage_delete(c)

@dp.callback_query(F.data == "confirm_delete_all")
async def cb_confirm_delete_all(c: CallbackQuery):
    btns = [[InlineKeyboardButton(text="✅ نعم", callback_data="da_now")], [InlineKeyboardButton(text="❌ لا", callback_data="back_adm")]]
    await c.message.edit_text("❗ هل تريد حذف كل المنتجات من المتجر؟", reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))

@dp.callback_query(F.data == "da_now")
async def cb_delete_all_now(c: CallbackQuery):
    conn = sqlite3.connect("devbot_data.db")
    conn.execute("DELETE FROM products")
    conn.commit()
    conn.close()
    await c.message.edit_text("🛠 لوحة الإدارة:", reply_markup=admin_menu())

# ---------------------- المنتجات المميزة ----------------------
@dp.callback_query(F.data == "manage_featured")
async def cb_manage_featured(c: CallbackQuery):
    conn = sqlite3.connect("devbot_data.db")
    prods = conn.execute("SELECT id, name, is_featured FROM products ORDER BY name").fetchall()
    conn.close()
    if not prods:
        return await c.answer("لا توجد منتجات حالياً.", show_alert=True)
    text = "⭐ إدارة المنتجات المميزة\n\nالمنتجات المميزة تظهر في قسم 'الأكثر مبيعاً'.\n"
    btns = []
    for p in prods:
        status = "✅ مميز" if p[2] else "⭕ عادي"
        btns.append([InlineKeyboardButton(text=f"{p[1]} - {status}", callback_data=f"toggle_featured_{p[0]}")])
    btns.append([InlineKeyboardButton(text="⬅️ عودة", callback_data="back_adm")])
    await c.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))

@dp.callback_query(F.data.startswith("toggle_featured_"))
async def cb_toggle_featured(c: CallbackQuery):
    pid = c.data.split("_")[2]
    conn = sqlite3.connect("devbot_data.db")
    cur = conn.cursor()
    cur.execute("UPDATE products SET is_featured = 1 - is_featured WHERE id = ?", (pid,))
    conn.commit()
    conn.close()
    await c.answer("✅ تم تحديث حالة المنتج")
    await cb_manage_featured(c)

# ---------------------- نهاية القسم الأول ----------------------
# -*- coding: utf-8 -*-
# استكمال القسم الأول - واجهة المستخدم، العربة، الدفع، الإعدادات العامة، Webhook، الدالة الرئيسية

# ---------------------- واجهة المستخدم (الأقسام والمنتجات) ----------------------
@dp.message(F.text == "🔥 الأكثر مبيعاً")
async def msg_best_selling(m: Message):
    conn = sqlite3.connect("devbot_data.db")
    prods = conn.execute("""
        SELECT id, name, price, stock, is_featured, times_sold, photo_id, images 
        FROM products WHERE stock > 0 
        ORDER BY is_featured DESC, times_sold DESC, name LIMIT 20
    """).fetchall()
    conn.close()
    if not prods:
        return await m.answer("لا توجد منتجات متاحة حالياً.")
    btns = []
    for p in prods:
        featured_mark = "⭐ " if p[4] else ""
        btns.append([InlineKeyboardButton(text=f"{featured_mark}{p[1]} - {p[2]}$", callback_data=f"info_{p[0]}")])
    btns.append([InlineKeyboardButton(text="⬅️ عودة للقائمة", callback_data="back_to_main")])
    await m.answer("🔥 <b>الأكثر مبيعاً</b>\nاختر منتجاً لعرض التفاصيل:", parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))

@dp.callback_query(F.data == "back_to_main")
async def cb_back_to_main(c: CallbackQuery):
    await c.message.delete()
    await cmd_start(c.message)

@dp.message(F.text == "🛒 تصفح الأقسام")
async def msg_browse_cats(m: Message):
    conn = sqlite3.connect("devbot_data.db")
    cats = conn.execute("SELECT id, name FROM categories").fetchall()
    conn.close()
    if not cats:
        return await m.answer("المتجر فارغ حالياً.")
    btns = [[InlineKeyboardButton(text=cat[1], callback_data=f"showcat_{cat[0]}")] for cat in cats]
    await m.answer("📁 اختر القسم:", reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))

@dp.callback_query(F.data.startswith("showcat_"))
async def cb_showcat(c: CallbackQuery):
    cid = c.data.split("_")[1]
    conn = sqlite3.connect("devbot_data.db")
    prods = conn.execute("SELECT id, name, price, stock FROM products WHERE cat_id=?", (cid,)).fetchall()
    conn.close()
    if not prods:
        return await c.answer("القسم فارغ.", show_alert=True)
    btns = []
    for p in prods:
        stock_text = " (🚫 نفد)" if p[3] <= 0 else ""
        btns.append([InlineKeyboardButton(text=f"{p[1]} - {p[2]}$ {stock_text}", callback_data=f"info_{p[0]}")])
    btns.append([InlineKeyboardButton(text="⬅️ عودة للأقسام", callback_data="back_to_cats")])
    await c.message.edit_text("📦 المنتجات المتوفرة:", reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))

@dp.callback_query(F.data == "back_to_cats")
async def cb_back_to_cats(c: CallbackQuery):
    await c.message.delete()
    await msg_browse_cats(c.message)

# عرض المنتج مع معرض الصور
@dp.callback_query(F.data.startswith("info_"))
async def cb_product_info(c: CallbackQuery):
    pid = c.data.split("_")[1]
    conn = sqlite3.connect("devbot_data.db")
    p = conn.execute("SELECT name, price, description, photo_id, stock, images, times_sold, is_featured FROM products WHERE id=?", (pid,)).fetchone()
    conn.close()
    if not p:
        return await c.answer("المنتج غير موجود", show_alert=True)
    name, price, desc, main_photo, stock, images_json, times_sold, is_featured = p
    featured_mark = "⭐ " if is_featured else ""
    txt = f"{featured_mark}<b>{name}</b>\n💰 <b>السعر:</b> {price}$\n📦 <b>الكمية المتاحة:</b> {stock}\n📊 <b>تم بيعه:</b> {times_sold} مرة\n\n📝 {desc}"
    all_photos = []
    if main_photo:
        all_photos.append(main_photo)
    if images_json:
        try:
            extra = json.loads(images_json)
            all_photos.extend(extra)
        except:
            pass
    btns = []
    if len(all_photos) > 1:
        nav_btns = [
            InlineKeyboardButton(text="◀️", callback_data=f"prevphoto_{pid}_0"),
            InlineKeyboardButton(text=f"1/{len(all_photos)}", callback_data="noop"),
            InlineKeyboardButton(text="▶️", callback_data=f"nextphoto_{pid}_0")
        ]
        btns.append(nav_btns)
    # زر الشراء يظهر دائماً (سواء الدفع مفعل أو لا)
    if stock > 0:
        btns.append([InlineKeyboardButton(text="💳 شراء الآن", callback_data=f"buy_{pid}")])
    btns.append([InlineKeyboardButton(text="🛒 أضف للعربة", callback_data=f"addtocart_{pid}")])
    btns.append([InlineKeyboardButton(text="⬅️ عودة", callback_data="back_to_cats")])
    if all_photos:
        await c.message.delete()
        await c.message.answer_photo(all_photos[0], caption=txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=btns), parse_mode="HTML")
    else:
        await c.message.edit_text(txt, reply_markup=InlineKeyboardMarkup(inline_keyboard=btns), parse_mode="HTML")

@dp.callback_query(F.data.startswith("prevphoto_"))
async def cb_prev_photo(c: CallbackQuery):
    _, pid, idx = c.data.split("_")
    idx = int(idx)
    conn = sqlite3.connect("devbot_data.db")
    p = conn.execute("SELECT photo_id, images FROM products WHERE id=?", (pid,)).fetchone()
    conn.close()
    all_photos = []
    if p[0]:
        all_photos.append(p[0])
    if p[1]:
        try:
            all_photos.extend(json.loads(p[1]))
        except:
            pass
    new_idx = (idx - 1) % len(all_photos) if all_photos else 0
    await update_photo_message(c, pid, new_idx, all_photos)

@dp.callback_query(F.data.startswith("nextphoto_"))
async def cb_next_photo(c: CallbackQuery):
    _, pid, idx = c.data.split("_")
    idx = int(idx)
    conn = sqlite3.connect("devbot_data.db")
    p = conn.execute("SELECT photo_id, images FROM products WHERE id=?", (pid,)).fetchone()
    conn.close()
    all_photos = []
    if p[0]:
        all_photos.append(p[0])
    if p[1]:
        try:
            all_photos.extend(json.loads(p[1]))
        except:
            pass
    new_idx = (idx + 1) % len(all_photos) if all_photos else 0
    await update_photo_message(c, pid, new_idx, all_photos)

async def update_photo_message(c: CallbackQuery, pid, idx, all_photos):
    conn = sqlite3.connect("devbot_data.db")
    p = conn.execute("SELECT name, price, description, stock, times_sold, is_featured FROM products WHERE id=?", (pid,)).fetchone()
    conn.close()
    name, price, desc, stock, times_sold, is_featured = p
    featured_mark = "⭐ " if is_featured else ""
    txt = f"{featured_mark}<b>{name}</b>\n💰 <b>السعر:</b> {price}$\n📦 <b>الكمية المتاحة:</b> {stock}\n📊 <b>تم بيعه:</b> {times_sold} مرة\n\n📝 {desc}"
    btns = []
    if len(all_photos) > 1:
        nav_btns = [
            InlineKeyboardButton(text="◀️", callback_data=f"prevphoto_{pid}_{idx}"),
            InlineKeyboardButton(text=f"{idx+1}/{len(all_photos)}", callback_data="noop"),
            InlineKeyboardButton(text="▶️", callback_data=f"nextphoto_{pid}_{idx}")
        ]
        btns.append(nav_btns)
    if stock > 0:
        btns.append([InlineKeyboardButton(text="💳 شراء الآن", callback_data=f"buy_{pid}")])
    btns.append([InlineKeyboardButton(text="🛒 أضف للعربة", callback_data=f"addtocart_{pid}")])
    btns.append([InlineKeyboardButton(text="⬅️ عودة", callback_data="back_to_cats")])
    media = types.InputMediaPhoto(media=all_photos[idx], caption=txt, parse_mode="HTML")
    await c.message.edit_media(media=media, reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))

# ---------------------- عربة التسوق ----------------------
@dp.callback_query(F.data.startswith("addtocart_"))
async def cb_add_to_cart(c: CallbackQuery):
    pid = int(c.data.split("_")[1])
    user_id = c.from_user.id
    if user_id not in user_carts:
        user_carts[user_id] = []
    user_carts[user_id].append(pid)
    await c.answer("✅ تمت الإضافة إلى العربة")

@dp.message(F.text == "🛒 عربة التسوق")
async def msg_view_cart(m: Message):
    cart = user_carts.get(m.from_user.id, [])
    if not cart:
        return await m.answer("🛒 العربة فارغة")
    conn = sqlite3.connect("devbot_data.db")
    products = []
    subtotal = 0.0
    for pid in cart:
        prod = conn.execute("SELECT name, price FROM products WHERE id=?", (pid,)).fetchone()
        if prod:
            products.append(f"{prod[0]} - {prod[1]}$")
            subtotal += prod[1]
    conn.close()
    discount = 0
    coupon_code = user_temp_coupon.get(m.from_user.id)
    discount_percent = 0
    if coupon_code:
        coupon, _ = validate_coupon(coupon_code)
        if coupon:
            discount_percent = coupon[1]
            discount = subtotal * (discount_percent / 100)
    total = subtotal - discount
    text = f"🛒 محتويات العربة:\n" + "\n".join(products) + f"\n\n💰 الإجمالي الفرعي: {subtotal:.2f}$"
    if discount > 0:
        text += f"\n🎫 خصم ({discount_percent}%): -{discount:.2f}$"
    text += f"\n💵 الإجمالي النهائي: {total:.2f}$"
    btns = []
    payment_enabled = get_config('payment_enabled') == "ON"
    gateway_configured = get_config('payment_gateway') not in ['none', '']
    if payment_enabled and gateway_configured:
        btns.append([InlineKeyboardButton(text="💳 إتمام الشراء", callback_data="checkout_cart")])
    else:
        btns.append([InlineKeyboardButton(text="📝 تسجيل طلب شراء", callback_data="manual_order_cart")])
    btns.append([InlineKeyboardButton(text="🎫 إدخال كود خصم", callback_data="enter_coupon")])
    btns.append([InlineKeyboardButton(text="🗑 تفريغ العربة", callback_data="clear_cart")])
    await m.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))

@dp.callback_query(F.data == "clear_cart")
async def cb_clear_cart(c: CallbackQuery):
    user_carts.pop(c.from_user.id, None)
    user_temp_coupon.pop(c.from_user.id, None)
    await c.message.edit_text("🛒 تم تفريغ العربة")

@dp.callback_query(F.data == "enter_coupon")
async def cb_enter_coupon(c: CallbackQuery, state: FSMContext):
    await c.message.edit_text("🎫 أرسل كود الخصم:")
    await state.set_state(CheckoutState.waiting_for_coupon)

@dp.message(CheckoutState.waiting_for_coupon)
async def msg_apply_coupon(m: Message, state: FSMContext):
    code = m.text.strip().upper()
    coupon, err = validate_coupon(code)
    if not coupon:
        await m.answer(err)
        await state.clear()
        return
    user_temp_coupon[m.from_user.id] = code
    await m.answer(f"✅ تم تطبيق كود الخصم {code} ({coupon[1]}%)")
    await state.clear()
    await msg_view_cart(m)

async def calc_cart_total_with_coupon(user_id, cart):
    subtotal = 0.0
    conn = sqlite3.connect("devbot_data.db")
    for pid in cart:
        prod = conn.execute("SELECT price FROM products WHERE id=?", (pid,)).fetchone()
        if prod:
            subtotal += prod[0]
    conn.close()
    discount = 0
    coupon_id = None
    code = user_temp_coupon.get(user_id)
    if code:
        coupon, _ = validate_coupon(code)
        if coupon:
            coupon_id = coupon[0]
            discount = subtotal * (coupon[1] / 100)
    total = subtotal - discount
    return subtotal, discount, total, coupon_id, code

@dp.callback_query(F.data == "checkout_cart")
async def cb_checkout_cart(c: CallbackQuery):
    user_id = c.from_user.id
    cart = user_carts.get(user_id, [])
    if not cart:
        return await c.answer("العربة فارغة", show_alert=True)
    subtotal, discount, total, coupon_id, coupon_code = await calc_cart_total_with_coupon(user_id, cart)
    gateway = get_config('payment_gateway')
    await notify_admin(f"🛒 العميل {c.from_user.full_name or user_id} بدأ عملية دفع لعربة بقيمة {total:.2f}$")
    if gateway == 'stars':
        await bot.send_invoice(user_id, title="طلب عربة تسوق", description="شراء محتويات العربة",
                               payload="cart_order", provider_token="", currency="XTR",
                               prices=[LabeledPrice(label="الإجمالي", amount=int(total))])
    elif gateway == 'stripe':
        token = get_config('stripe_token')
        if not token:
            return await c.answer("❌ لم يتم إعداد Stripe", show_alert=True)
        await bot.send_invoice(user_id, title="طلب عربة تسوق", description="شراء محتويات العربة",
                               payload="cart_order", provider_token=token, currency="USD",
                               prices=[LabeledPrice(label="الإجمالي", amount=int(total * 100))])
    elif gateway == 'paymob':
        amount_cents = int(total * 100)
        conn = sqlite3.connect("devbot_data.db")
        cur = conn.cursor()
        cur.execute("INSERT INTO invoices (user_id, payload, amount, status, gateway, coupon_code, created_at) VALUES (?,?,?,?,?,?,?)",
                    (user_id, "cart_order", amount_cents, "pending", "paymob", coupon_code, datetime.now().strftime("%Y-%m-%d %H:%M")))
        invoice_id = cur.lastrowid
        conn.commit()
        conn.close()
        payment_url = await create_paymob_payment(amount_cents, f"cart_{invoice_id}", user_name=c.from_user.full_name or "Customer")
        if payment_url:
            btns = [[InlineKeyboardButton(text="💳 اضغط للدفع", url=payment_url)]]
            await c.message.answer("🔐 اضغط للانتقال إلى صفحة الدفع الآمن:", reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))
        else:
            await c.message.answer("❌ حدث خطأ في إعداد الدفع.")
    await c.answer()

# شراء يدوي (عند تعطيل الدفع) - للعربة
@dp.callback_query(F.data == "manual_order_cart")
async def cb_manual_order_cart(c: CallbackQuery):
    user_id = c.from_user.id
    cart = user_carts.get(user_id, [])
    if not cart:
        return await c.answer("العربة فارغة", show_alert=True)
    subtotal, discount, total, _, _ = await calc_cart_total_with_coupon(user_id, cart)
    conn = sqlite3.connect("devbot_data.db")
    for pid in cart:
        prod = conn.execute("SELECT name, price, stock FROM products WHERE id=?", (pid,)).fetchone()
        if prod and prod[2] > 0:
            conn.execute("INSERT INTO orders (user_id, product_name, price, status, order_date) VALUES (?,?,?,?,?)",
                         (user_id, prod[0], prod[1], "قيد المراجعة", datetime.now().strftime("%Y-%m-%d %H:%M")))
    conn.commit()
    conn.close()
    user_carts.pop(user_id, None)
    user_temp_coupon.pop(user_id, None)
    await notify_admin(f"📋 طلب جديد من المستخدم {c.from_user.full_name or user_id} (عربة تسوق) بقيمة {total:.2f}$ - بحاجة للمراجعة.")
    await c.message.edit_text("✅ تم تسجيل طلبك بنجاح! سيقوم مدير المتجر بالتواصل معك قريباً.")
    await c.answer()

# ---------------------- شراء منتج واحد (مع زر تخطي الكوبون) ----------------------
@dp.callback_query(F.data.startswith("buy_"))
async def cb_buy_product(c: CallbackQuery, state: FSMContext):
    pid = c.data.split("_")[1]
    conn = sqlite3.connect("devbot_data.db")
    prod = conn.execute("SELECT name, price, stock FROM products WHERE id=?", (pid,)).fetchone()
    conn.close()
    if not prod or prod[2] <= 0:
        return await c.answer("❌ المنتج غير متوفر", show_alert=True)
    price = prod[1]
    await state.update_data(buy_pid=pid, buy_price=price, buy_name=prod[0])

    payment_enabled = get_config('payment_enabled') == "ON"
    gateway_configured = get_config('payment_gateway') not in ['none', '']

    if payment_enabled and gateway_configured:
        # الدفع مفعل: عرض خيار إدخال كود الخصم أو التخطي
        await notify_admin(f"🛍️ العميل {c.from_user.full_name or c.from_user.id} بدأ عملية شراء {prod[0]} بسعر {price}$")
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎫 لدي كود خصم", callback_data="have_coupon")],
            [InlineKeyboardButton(text="⏭️ تخطي", callback_data="skip_coupon")]
        ])
        await c.message.edit_text("هل لديك كود خصم؟", reply_markup=kb)
    else:
        # الدفع معطل: تسجيل الطلب يدوياً مباشرة
        await notify_admin(f"🛒 المستخدم {c.from_user.full_name or c.from_user.id} (@{c.from_user.username or 'بدون'}) قام بتسجيل طلب شراء للمنتج: {prod[0]} بسعر {price}$")
        conn = sqlite3.connect("devbot_data.db")
        conn.execute("INSERT INTO orders (user_id, product_name, price, status, order_date) VALUES (?,?,?,?,?)",
                     (c.from_user.id, prod[0], price, "قيد المراجعة", datetime.now().strftime("%Y-%m-%d %H:%M")))
        conn.commit()
        conn.close()
        await c.message.edit_text("✅ تم تسجيل طلبك بنجاح! سيقوم مدير المتجر بالتواصل معك قريباً.")
        await c.answer()

@dp.callback_query(F.data == "have_coupon")
async def cb_have_coupon(c: CallbackQuery, state: FSMContext):
    await c.message.edit_text("🎫 أرسل كود الخصم:")
    await state.set_state(CheckoutState.waiting_for_coupon)

@dp.callback_query(F.data == "skip_coupon")
async def cb_skip_coupon(c: CallbackQuery, state: FSMContext):
    await process_payment(c.from_user.id, c.message, state, coupon_code=None, discount_percent=0)

async def process_payment(user_id, message, state, coupon_code, discount_percent):
    data = await state.get_data()
    pid = data['buy_pid']
    price = float(data['buy_price'])
    if discount_percent > 0:
        price = price * (1 - discount_percent / 100)
    gateway = get_config('payment_gateway')
    if gateway == 'stars':
        await bot.send_invoice(user_id, title=data['buy_name'], description=f"شراء {data['buy_name']}",
                               payload=f"order_{pid}", provider_token="", currency="XTR",
                               prices=[LabeledPrice(label=data['buy_name'], amount=int(price))])
    elif gateway == 'stripe':
        token = get_config('stripe_token')
        if not token:
            await message.answer("❌ لم يتم إعداد Stripe")
            return await state.clear()
        await bot.send_invoice(user_id, title=data['buy_name'], description=f"شراء {data['buy_name']}",
                               payload=f"order_{pid}", provider_token=token, currency="USD",
                               prices=[LabeledPrice(label=data['buy_name'], amount=int(price * 100))])
    elif gateway == 'paymob':
        amount_cents = int(price * 100)
        conn = sqlite3.connect("devbot_data.db")
        cur = conn.cursor()
        cur.execute("INSERT INTO invoices (user_id, payload, amount, status, gateway, coupon_code, created_at) VALUES (?,?,?,?,?,?,?)",
                    (user_id, f"order_{pid}", amount_cents, "pending", "paymob", coupon_code, datetime.now().strftime("%Y-%m-%d %H:%M")))
        invoice_id = cur.lastrowid
        conn.commit()
        conn.close()
        payment_url = await create_paymob_payment(amount_cents, f"order_{invoice_id}", user_name=message.chat.full_name or "Customer")
        if payment_url:
            await message.answer("🔐 اضغط للدفع:", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="💳 اضغط للدفع", url=payment_url)]]))
        else:
            await message.answer("❌ حدث خطأ في إعداد الدفع.")
    await message.delete()
    await state.clear()

@dp.message(CheckoutState.waiting_for_coupon)
async def msg_buy_coupon_input(m: Message, state: FSMContext):
    code = m.text.strip().upper()
    coupon, err = validate_coupon(code)
    if not coupon:
        await m.answer(err)
        return
    discount_percent = coupon[1]
    user_temp_coupon[m.from_user.id] = code
    await m.answer(f"✅ تم تطبيق الخصم {discount_percent}%")
    await process_payment(m.from_user.id, m, state, coupon_code=code, discount_percent=discount_percent)

# ---------------------- نظام الدفع (باستخدام aiohttp غير متزامن) ----------------------
async def create_paymob_payment(amount_cents, order_id, user_email="test@test.com", user_name="Customer"):
    api_key = get_config('paymob_api_key')
    integration_id = get_config('paymob_integration_id')
    iframe_id = get_config('paymob_iframe_id')
    if not all([api_key, integration_id, iframe_id]):
        return None
    async with aiohttp.ClientSession() as session:
        # Step 1: Auth
        async with session.post("https://accept.paymob.com/api/auth/tokens", json={"api_key": api_key}) as resp:
            auth_data = await resp.json()
        auth_token = auth_data.get("token")
        if not auth_token:
            return None
        # Step 2: Create Order
        order_data = {"auth_token": auth_token, "delivery_needed": "false", "amount_cents": str(amount_cents),
                      "currency": "EGP", "items": [], "merchant_order_id": str(order_id)}
        async with session.post("https://accept.paymob.com/api/ecommerce/orders", json=order_data) as resp:
            order_resp = await resp.json()
        paymob_order_id = order_resp.get("id")
        if not paymob_order_id:
            return None
        # Step 3: Payment Key
        payment_key_data = {
            "auth_token": auth_token, "amount_cents": str(amount_cents), "expiration": 3600,
            "order_id": paymob_order_id, "billing_data": {"apartment": "NA", "email": user_email, "floor": "NA",
            "first_name": user_name, "street": "NA", "building": "NA", "phone_number": "NA",
            "shipping_method": "NA", "postal_code": "NA", "city": "NA", "country": "NA", "last_name": "NA", "state": "NA"},
            "currency": "EGP", "integration_id": int(integration_id), "lock_order_when_paid": "false"
        }
        async with session.post("https://accept.paymob.com/api/acceptance/payment_keys", json=payment_key_data) as resp:
            key_resp = await resp.json()
        payment_key = key_resp.get("token")
        if not payment_key:
            return None
        return f"https://accept.paymob.com/api/acceptance/iframes/{iframe_id}?payment_token={payment_key}"

@dp.pre_checkout_query()
async def pre_checkout(pre: PreCheckoutQuery):
    await bot.answer_pre_checkout_query(pre.id, ok=True)

@dp.message(F.successful_payment)
async def success_payment(m: Message):
    user_id = m.from_user.id
    payload = m.successful_payment.invoice_payload
    coupon_code = user_temp_coupon.get(user_id)
    if coupon_code:
        coupon, _ = validate_coupon(coupon_code)
        if coupon:
            apply_coupon(coupon[0], coupon_code)
        user_temp_coupon.pop(user_id, None)
    if payload == "cart_order":
        cart = user_carts.pop(user_id, [])
        if cart:
            conn = sqlite3.connect("devbot_data.db")
            for pid in cart:
                prod = conn.execute("SELECT name, price, stock FROM products WHERE id=?", (pid,)).fetchone()
                if prod and prod[2] > 0:
                    conn.execute("UPDATE products SET stock=stock-1, times_sold=times_sold+1 WHERE id=?", (pid,))
                    conn.execute("INSERT INTO orders (user_id, product_name, price, status, order_date) VALUES (?,?,?,?,?)",
                                 (user_id, prod[0], prod[1], "مدفوع", datetime.now().strftime("%Y-%m-%d %H:%M")))
            conn.commit()
            conn.close()
    else:
        pid = payload.split("_")[1]
        conn = sqlite3.connect("devbot_data.db")
        prod = conn.execute("SELECT name, price, stock FROM products WHERE id=?", (pid,)).fetchone()
        if prod and prod[2] > 0:
            conn.execute("UPDATE products SET stock=stock-1, times_sold=times_sold+1 WHERE id=?", (pid,))
            conn.execute("INSERT INTO orders (user_id, product_name, price, status, order_date) VALUES (?,?,?,?,?)",
                         (user_id, prod[0], prod[1], "مدفوع", datetime.now().strftime("%Y-%m-%d %H:%M")))
        conn.commit()
        conn.close()
    await m.answer("✅ تم الدفع بنجاح! شكراً لشرائك.")
    await notify_admin(f"💰 طلب جديد مدفوع من @{m.from_user.username or user_id}")

# ---------------------- إعدادات البوابة والإدارة العامة ----------------------
@dp.callback_query(F.data == "toggle_payment")
async def cb_toggle_payment(c: CallbackQuery):
    new = "ON" if get_config('payment_enabled') == "OFF" else "OFF"
    set_config('payment_enabled', new)
    await c.message.edit_reply_markup(reply_markup=admin_menu())
    await c.answer(f"نظام الدفع: {new}")

@dp.callback_query(F.data == "change_gateway")
async def cb_change_gateway(c: CallbackQuery):
    btns = [[InlineKeyboardButton(text="⭐ Telegram Stars", callback_data="set_gateway_stars")],
            [InlineKeyboardButton(text="🏦 Paymob", callback_data="set_gateway_paymob")],
            [InlineKeyboardButton(text="💳 Stripe", callback_data="set_gateway_stripe")],
            [InlineKeyboardButton(text="🚫 تعطيل", callback_data="set_gateway_none")],
            [InlineKeyboardButton(text="⬅️ عودة", callback_data="back_adm")]]
    await c.message.edit_text("اختر بوابة الدفع:", reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))

@dp.callback_query(F.data.startswith("set_gateway_"))
async def cb_set_gateway(c: CallbackQuery):
    gateway = c.data.split("_")[2]
    set_config('payment_gateway', gateway)
    await c.answer(f"✅ تم تعيين البوابة: {gateway}")
    await cb_back_adm(c)

@dp.callback_query(F.data == "gateway_settings")
async def cb_gateway_settings(c: CallbackQuery):
    gateway = get_config('payment_gateway')
    if gateway == 'paymob':
        text = (f"🔧 إعدادات Paymob:\n\n"
                f"API Key: {'✅' if get_config('paymob_api_key') else '❌'}\n"
                f"Integration ID: {'✅' if get_config('paymob_integration_id') else '❌'}\n"
                f"IFrame ID: {'✅' if get_config('paymob_iframe_id') else '❌'}\n"
                f"HMAC Secret: {'✅' if get_config('paymob_hmac_secret') else '❌ (اختياري)'}")
        btns = [[InlineKeyboardButton(text="📝 إدخال API Key", callback_data="set_paymob_api")],
                [InlineKeyboardButton(text="📝 إدخال Integration ID", callback_data="set_paymob_int")],
                [InlineKeyboardButton(text="📝 إدخال IFrame ID", callback_data="set_paymob_iframe")],
                [InlineKeyboardButton(text="📝 إدخال HMAC Secret", callback_data="set_paymob_hmac")],
                [InlineKeyboardButton(text="⬅️ عودة", callback_data="back_adm")]]
    elif gateway == 'stripe':
        text = f"🔧 إعدادات Stripe:\n\nProvider Token: {'✅' if get_config('stripe_token') else '❌'}"
        btns = [[InlineKeyboardButton(text="📝 إدخال Provider Token", callback_data="set_stripe_token")],
                [InlineKeyboardButton(text="⬅️ عودة", callback_data="back_adm")]]
    else:
        text = "⭐ Telegram Stars لا تحتاج إعدادات."
        btns = [[InlineKeyboardButton(text="⬅️ عودة", callback_data="back_adm")]]
    await c.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))

# معالجات إدخال بيانات البوابة
@dp.callback_query(F.data == "set_paymob_api")
async def cb_set_paymob_api(c: CallbackQuery, state: FSMContext):
    await c.message.edit_text("📝 أرسل Paymob API Key:"); await state.set_state(GatewaySettings.waiting_for_paymob_api)
@dp.message(GatewaySettings.waiting_for_paymob_api)
async def msg_save_paymob_api(m: Message, state: FSMContext):
    set_config('paymob_api_key', m.text.strip()); await m.answer("✅ تم الحفظ"); await state.clear(); await cb_back_adm(m)
@dp.callback_query(F.data == "set_paymob_int")
async def cb_set_paymob_int(c: CallbackQuery, state: FSMContext):
    await c.message.edit_text("📝 أرسل Integration ID:"); await state.set_state(GatewaySettings.waiting_for_paymob_integration)
@dp.message(GatewaySettings.waiting_for_paymob_integration)
async def msg_save_paymob_int(m: Message, state: FSMContext):
    set_config('paymob_integration_id', m.text.strip()); await m.answer("✅ تم الحفظ"); await state.clear(); await cb_back_adm(m)
@dp.callback_query(F.data == "set_paymob_iframe")
async def cb_set_paymob_iframe(c: CallbackQuery, state: FSMContext):
    await c.message.edit_text("📝 أرسل IFrame ID:"); await state.set_state(GatewaySettings.waiting_for_paymob_iframe)
@dp.message(GatewaySettings.waiting_for_paymob_iframe)
async def msg_save_paymob_iframe(m: Message, state: FSMContext):
    set_config('paymob_iframe_id', m.text.strip()); await m.answer("✅ تم الحفظ"); await state.clear(); await cb_back_adm(m)
@dp.callback_query(F.data == "set_paymob_hmac")
async def cb_set_paymob_hmac(c: CallbackQuery, state: FSMContext):
    await c.message.edit_text("📝 أرسل HMAC Secret:"); await state.set_state(GatewaySettings.waiting_for_paymob_hmac)
@dp.message(GatewaySettings.waiting_for_paymob_hmac)
async def msg_save_paymob_hmac(m: Message, state: FSMContext):
    set_config('paymob_hmac_secret', m.text.strip()); await m.answer("✅ تم الحفظ"); await state.clear(); await cb_back_adm(m)
@dp.callback_query(F.data == "set_stripe_token")
async def cb_set_stripe_token(c: CallbackQuery, state: FSMContext):
    await c.message.edit_text("📝 أرسل Stripe Provider Token:"); await state.set_state(GatewaySettings.waiting_for_stripe_token)
@dp.message(GatewaySettings.waiting_for_stripe_token)
async def msg_save_stripe_token(m: Message, state: FSMContext):
    set_config('stripe_token', m.text.strip()); await m.answer("✅ تم الحفظ"); await state.clear(); await cb_back_adm(m)

# إعدادات عامة
@dp.callback_query(F.data == "change_welcome")
async def cb_change_welcome(c: CallbackQuery, state: FSMContext):
    await c.message.edit_text("📝 نص الترحيب:"); await state.set_state(SettingsState.waiting_for_welcome_msg)
@dp.message(SettingsState.waiting_for_welcome_msg)
async def msg_save_welcome(m: Message, state: FSMContext):
    set_config('welcome_msg', m.text.strip()); await m.answer("✅ تم التحديث", reply_markup=admin_menu()); await state.clear()
@dp.callback_query(F.data == "change_sub")
async def cb_change_sub(c: CallbackQuery, state: FSMContext):
    await c.message.edit_text("📢 أرسل معرف قناة الاشتراك (@channel):"); await state.set_state(SettingsState.waiting_for_sub_channel)
@dp.message(SettingsState.waiting_for_sub_channel)
async def msg_save_sub(m: Message, state: FSMContext):
    set_config('sub_channel', m.text.strip()); await m.answer("✅ تم التحديث", reply_markup=admin_menu()); await state.clear()
@dp.callback_query(F.data == "change_name")
async def cb_change_name(c: CallbackQuery, state: FSMContext):
    await c.message.edit_text("🤖 أرسل اسم البوت الجديد:"); await state.set_state(SettingsState.waiting_for_bot_name)
@dp.message(SettingsState.waiting_for_bot_name)
async def msg_save_name(m: Message, state: FSMContext):
    set_config('bot_name', m.text.strip()); await m.answer("✅ تم التحديث", reply_markup=admin_menu()); await state.clear()
@dp.callback_query(F.data == "change_support")
async def cb_change_support(c: CallbackQuery, state: FSMContext):
    await c.message.edit_text("🎧 أرسل رابط حساب الدعم:"); await state.set_state(SettingsState.waiting_for_support_link)
@dp.message(SettingsState.waiting_for_support_link)
async def msg_save_support(m: Message, state: FSMContext):
    set_config('support_link', m.text.strip()); await m.answer("✅ تم التحديث", reply_markup=admin_menu()); await state.clear()

# إحصائيات وإذاعة
@dp.callback_query(F.data == "stats")
async def cb_stats(c: CallbackQuery):
    conn = sqlite3.connect("devbot_data.db")
    cur = conn.cursor()
    users = cur.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    prods = cur.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    orders = cur.execute("SELECT COUNT(*), SUM(price) FROM orders WHERE status IN ('مكتمل','مدفوع')").fetchone()
    conn.close()
    text = f"📊 إحصائيات:\n👤 مستخدمين: {users}\n📦 منتجات: {prods}\n💰 مبيعات مكتملة: {orders[0]}\n💵 أرباح صافية: {orders[1] or 0}$"
    await c.message.edit_text(text, reply_markup=admin_menu())

@dp.callback_query(F.data == "broadcast_start")
async def cb_broadcast_start(c: CallbackQuery, state: FSMContext):
    await c.message.edit_text("📢 نص الإذاعة:"); await state.set_state(BroadcastState.waiting_for_msg)
@dp.message(BroadcastState.waiting_for_msg)
async def msg_broadcast_send(m: Message, state: FSMContext):
    conn = sqlite3.connect("devbot_data.db")
    users = conn.execute("SELECT user_id FROM users").fetchall()
    conn.close()
    success = 0
    for u in users:
        try:
            await bot.send_message(u[0], m.text)
            success += 1
        except:
            continue
        await asyncio.sleep(0.05)
    await m.answer(f"✅ تمت الإذاعة إلى {success} مستخدم.")
    await state.clear()

# ---------------------- Webhook لـ Paymob (مع aiohttp) ----------------------
async def paymob_webhook_handler(request):
    try:
        data = await request.json()
        logging.info(f"Paymob Webhook: {data}")
        obj = data.get('obj', {})
        success = obj.get('success')
        order_info = obj.get('order', {})
        merchant_order_id = order_info.get('merchant_order_id')
        if success and merchant_order_id:
            parts = merchant_order_id.split('_')
            if len(parts) == 2:
                order_type, identifier = parts
                conn = sqlite3.connect("devbot_data.db")
                cur = conn.cursor()
                cur.execute("SELECT id, user_id, payload, amount, coupon_code FROM invoices WHERE id=? AND gateway='paymob' AND status='pending'", (identifier,))
                inv = cur.fetchone()
                if inv:
                    cur.execute("UPDATE invoices SET status='paid' WHERE id=?", (inv[0],))
                    conn.commit()
                    user_id, payload, coupon_code = inv[1], inv[2], inv[4]
                    if coupon_code:
                        coupon, _ = validate_coupon(coupon_code)
                        if coupon:
                            apply_coupon(coupon[0], coupon_code)
                    if payload == "cart_order":
                        cart = user_carts.pop(user_id, [])
                        if cart:
                            for pid in cart:
                                prod = cur.execute("SELECT name, price, stock FROM products WHERE id=?", (pid,)).fetchone()
                                if prod and prod[2] > 0:
                                    cur.execute("UPDATE products SET stock=stock-1, times_sold=times_sold+1 WHERE id=?", (pid,))
                                    cur.execute("INSERT INTO orders (user_id, product_name, price, status, order_date) VALUES (?,?,?,?,?)",
                                                (user_id, prod[0], prod[1], "مدفوع", datetime.now().strftime("%Y-%m-%d %H:%M")))
                            conn.commit()
                            try: await bot.send_message(user_id, "✅ تم استلام دفعتك بنجاح عبر Paymob! شكراً لشرائك.")
                            except: pass
                            await notify_admin(f"💰 طلب Paymob جديد مدفوع من المستخدم {user_id} (عربة)")
                    else:
                        pid = payload.split("_")[1]
                        prod = cur.execute("SELECT name, price, stock FROM products WHERE id=?", (pid,)).fetchone()
                        if prod and prod[2] > 0:
                            cur.execute("UPDATE products SET stock=stock-1, times_sold=times_sold+1 WHERE id=?", (pid,))
                            cur.execute("INSERT INTO orders (user_id, product_name, price, status, order_date) VALUES (?,?,?,?,?)",
                                        (user_id, prod[0], prod[1], "مدفوع", datetime.now().strftime("%Y-%m-%d %H:%M")))
                            conn.commit()
                            try: await bot.send_message(user_id, "✅ تم استلام دفعتك بنجاح عبر Paymob! شكراً لشرائك.")
                            except: pass
                            await notify_admin(f"💰 طلب Paymob جديد مدفوع من المستخدم {user_id} (منتج {prod[0]})")
                conn.close()
        return web.Response(text="OK")
    except Exception as e:
        logging.error(f"Webhook error: {e}")
        return web.Response(text="Error", status=500)

async def run_webhook_server():
    app = web.Application()
    app.router.add_post('/paymob/callback', paymob_webhook_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', WEBHOOK_PORT)
    await site.start()
    logging.info(f"🌐 Webhook server on port {WEBHOOK_PORT}")

# ---------------------- الدالة الرئيسية ----------------------
async def main():
    webhook_task = asyncio.create_task(run_webhook_server())
    retry_count = 0
    while True:
        try:
            logging.info(f"🔄 تشغيل البوت (محاولة {retry_count+1})...")
            await bot.delete_webhook(drop_pending_updates=True)
            await dp.start_polling(bot)
        except Exception as e:
            retry_count += 1
            logging.error(f"⚠️ خطأ: {e}")
            wait = min(retry_count * 5, 30)
            logging.info(f"⏳ إعادة المحاولة بعد {wait} ثانية...")
            await asyncio.sleep(wait)
            if retry_count > 10:
                logging.critical("♻️ إعادة تشغيل كاملة...")
                os.execv(sys.executable, ['python'] + sys.argv)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.info("🛑 تم إيقاف البوت.")