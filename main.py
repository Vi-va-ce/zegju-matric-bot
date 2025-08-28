import os
import asyncio
import re
from aiogram import Bot, Dispatcher, executor, types
from aiogram.contrib.fsm_storage.memory import MemoryStorage
from aiogram.dispatcher import FSMContext
from aiogram.dispatcher.filters.state import State, StatesGroup
from supabase import create_client
from dotenv import load_dotenv

# --- Load environment ---
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x]

if not BOT_TOKEN or not SUPABASE_URL or not SUPABASE_KEY:
    raise RuntimeError("BOT_TOKEN, SUPABASE_URL, SUPABASE_KEY not found!")

# --- Init ---
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(bot, storage=MemoryStorage())
supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

BATCH_SIZE = 200
RATE_SLEEP = 0.05

# --- FSM States ---
class LanguageForm(StatesGroup):
    choosing = State()

class MatricForm(StatesGroup):
    full_name = State()
    reg_number = State()

# --- Helpers ---
def save_user(telegram_id: int, username: str = None, full_name: str = None, reg_number: str = None, referred_by: int = None, language: str = None):
    """Register or update user. language should be 'en' or 'am' or None."""
    try:
        res = supabase.table("matric").select("*").eq("telegram_user_id", telegram_id).execute()
        if res.data:
            update_data = {}
            if full_name: update_data["name"] = full_name
            if reg_number: update_data["registration_number"] = reg_number
            if referred_by is not None: update_data["referred_by"] = referred_by
            if language is not None: update_data["language"] = language
            if update_data:
                supabase.table("matric").update(update_data).eq("telegram_user_id", telegram_id).execute()
        else:
            # Insert new row. Provide language if available.
            row = {
                "telegram_user_id": telegram_id,
                "username": username,
                "name": full_name,
                "registration_number": reg_number,
                "referred_by": referred_by,
            }
            if language is not None:
                row["language"] = language
            supabase.table("matric").insert(row).execute()
    except Exception as e:
        print(f"[ERROR] Failed to save user {telegram_id}: {e}")

def increase_referral(referrer_id: int):
    try:
        res = supabase.table("matric").select("referral_count").eq("telegram_user_id", referrer_id).execute()
        if res.data:
            current = res.data[0].get("referral_count", 0)
            new_count = current + 1
            supabase.table("matric").update({"referral_count": new_count}).eq("telegram_user_id", referrer_id).execute()
            return new_count
    except Exception as e:
        print(f"[ERROR] Failed to increase referral: {e}")
    return 0

def get_user_lang(telegram_id: int) -> str:
    """Return 'en' or 'am'. Defaults to 'en' if not found."""
    try:
        res = supabase.table("matric").select("language").eq("telegram_user_id", telegram_id).execute()
        if res.data and res.data[0].get("language"):
            lang = res.data[0]["language"]
            if lang in ("en", "am"):
                return lang
    except Exception as e:
        print(f"[ERROR] Failed to fetch language for {telegram_id}: {e}")
    return "en"

# --- /start ---
@dp.message_handler(commands=["start"])
async def start_cmd(message: types.Message):
    telegram_id = message.from_user.id
    username = message.from_user.username or ""
    args = message.get_args()

    # handle referral param if any, but we'll save language later when user chooses
    referred_by = None
    if args.startswith("ref_"):
        try:
            referred_by = int(args.split("_",1)[1])
            if referred_by != telegram_id:  # avoid self-referral
                # If user already exists this will update referred_by
                save_user(telegram_id, username, referred_by=referred_by)
                count = increase_referral(referred_by)
                if count == 3:
                    # Notify referrer in both languages (admin/system message)
                    await bot.send_message(
                        referred_by,
                        "🎉 You are now a top referrer!\n🎉 ዋነኛ አስተዳዳሪ ሆነዋል!"
                    )
        except Exception as e:
            print(f"[ERROR] referral parse failed: {e}")
            save_user(telegram_id, username)
    else:
        save_user(telegram_id, username)

    # Ask language choice with inline buttons
    keyboard = types.InlineKeyboardMarkup(row_width=2)
    keyboard.add(
        types.InlineKeyboardButton("🇬🇧 English", callback_data="lang_en"),
        types.InlineKeyboardButton("🇪🇹 አማርኛ", callback_data="lang_am")
    )

    # bilingual prompt, then language buttons
    await message.answer(
        "🌍 Choose language / ቋንቋ ይምረጡ:", reply_markup=keyboard
    )
    await LanguageForm.choosing.set()

# --- Language selection ---
@dp.callback_query_handler(lambda c: c.data and c.data.startswith("lang_"), state=LanguageForm.choosing)
async def set_language(callback: types.CallbackQuery, state: FSMContext):
    lang = "en" if callback.data == "lang_en" else "am"
    telegram_id = callback.from_user.id
    username = callback.from_user.username or ""

    # Save chosen language in DB (create or update)
    save_user(telegram_id, username, language=lang)

    # Send first prompt according to chosen language
    if lang == "en":
        await callback.message.answer(
            "🎉📌 Welcome to the Matric Bot!\n\n"
            "👉 Please enter your Full Name (Capital Letters, First Middle Last):"
        )
    else:
        await callback.message.answer(
            "🎉📌 እንኳን ወደ Matric Bot በደህና መጡ!\n\n"
            "👉 ሙሉ ስምዎን ከነ አያቶ በ ኢንግሊዘኛ ፊደላት ያአስገቡ "
        )

    await MatricForm.full_name.set()
    await callback.answer()  # answer callback to remove loading spinner in client

# --- Full name handler ---
@dp.message_handler(state=MatricForm.full_name)
async def process_fullname(message: types.Message, state: FSMContext):
    full_name = message.text.strip().upper()
    lang = get_user_lang(message.from_user.id)

    if full_name.count(" ") != 2:
        if lang == "en":
            await message.answer("❌ Invalid full name. Enter 3 parts (First Middle Last).")
        else:
            await message.answer("❌ ስምዎ ትክክል አይደለም። 3 ክፍሎች አስገቡ (ስም የአባት ስም የአያት ስም)")
        return

    save_user(message.from_user.id, message.from_user.username or "", full_name=full_name)
    if lang == "en":
        await message.answer("✅ Full name saved!\n\n📌 Now enter your Admission Number :")
    else:
        await message.answer("✅ ስም ተመዝግቧል።\n\n📌 አሁን የAdmission Number:")
    await MatricForm.reg_number.set()

# --- Registration number handler ---
@dp.message_handler(state=MatricForm.reg_number)
async def process_regnumber(message: types.Message, state: FSMContext):
    reg_number = message.text.strip()
    lang = get_user_lang(message.from_user.id)

    if not re.fullmatch(r"\d{5,}", reg_number):
        if lang == "en":
            await message.answer("❌ Invalid. Please enter at least 5 digits.")
        else:
            await message.answer("❌ የተሳሳተ ቁጥር ነው፣ እባክዎ ቢያንስ 5 አሃዝ ያስገቡ።")
        return


    save_user(message.from_user.id, message.from_user.username or "", reg_number=reg_number)

    # Prepare referral link and final confirmation in chosen language
    referral_link = f"https://t.me/{(await bot.get_me()).username}?start=ref_{message.from_user.id}"
    if lang == "en":
        await message.answer(
            "🙏 Thank you for registering!\n\n"
            "📊 You will receive your result as soon as it is released.\n\n"
            "📢 Join our channel 👉 @Grade12_Matric_Result\n\n"
            "💌 Share this private link with 3 friends to get your result earlier:\n"
            f"{referral_link}\n\n"
            "⚠️ Your friends must click start and fill the form."
        )
    else:
        await message.answer(
            "🙏 እናመሰግናለን!\n\n"
            "📊 ውጤትዎ በተለቀቀ ቅጽበት ይደርሳታል።\n\n"
            "📢 ይህንን ቻናል ይቀላቀሉ 👉 @Grade12_Matric_Result\n\n"
            "💌 ውጤቶ ከሁሉም በፊት እንዲደርሶ፣ ይህንን private link ለ 3 ጓደኛዎ ያጋሩ:\n"
            f"{referral_link}\n\n"
            "⚠️ ጓደኞቻቹ start ብለው ፎርሙን መሙላት አለባቸው።"
        )

    await state.finish()

# --- Media Resolver ---
def _resolve_media_from_reply(reply: types.Message):
    if not reply:
        return None, None
    if reply.photo: return reply.photo[-1].file_id, "photo"
    if reply.video: return reply.video.file_id, "video"
    if reply.document: return reply.document.file_id, "document"
    if reply.animation: return reply.animation.file_id, "animation"
    if reply.audio: return reply.audio.file_id, "audio"
    return None, None

# --- Send one message safely ---
async def _send_one_broadcast(user_id: int, text: str, media_type: str = None, media_file_id: str = None) -> bool:
    try:
        if media_file_id and media_type:
            if media_type == "photo": await bot.send_photo(user_id, media_file_id, caption=text or None)
            elif media_type == "video": await bot.send_video(user_id, media_file_id, caption=text or None)
            elif media_type == "document": await bot.send_document(user_id, media_file_id, caption=text or None)
            elif media_type == "animation": await bot.send_animation(user_id, media_file_id, caption=text or None)
            elif media_type == "audio": await bot.send_audio(user_id, media_file_id, caption=text or None)
            else: await bot.send_message(user_id, text or "📢")
        else:
            await bot.send_message(user_id, text)
        return True
    except Exception:
        return False

# --- Broadcast Batch Sender ---
async def _send_broadcast_batch(progress_row: dict) -> tuple[int,int,int]:
    progress_id = progress_row["id"]
    last_sent_user_id = progress_row.get("last_sent_user_id") or 0
    text_to_send = progress_row.get("message") or ""
    media_file_id = progress_row.get("media_file_id")
    media_type = progress_row.get("media_type")

    res = supabase.table("matric").select("telegram_user_id, username").gt("telegram_user_id", last_sent_user_id).order("telegram_user_id").limit(BATCH_SIZE).execute()
    users = res.data or []
    if not users: return 0,0,0

    success, fail = 0,0
    newest_id = last_sent_user_id

    for row in users:
        telegram_id = row["telegram_user_id"]
        safe_name = (row.get("username") or "").strip()
        # Optional: personalize
        msg = text_to_send.replace("{name}", safe_name) if text_to_send else None
        ok = await _send_one_broadcast(telegram_id, msg, media_type, media_file_id)
        if ok: success += 1
        else: fail += 1
        newest_id = telegram_id
        await asyncio.sleep(RATE_SLEEP)

    # Save progress
    if newest_id != last_sent_user_id:
        supabase.table("broadcast_progress_new").update({"last_sent_user_id": newest_id}).eq("id", progress_id).execute()

    return success, fail, len(users)

# --- Broadcast Handler ---
@dp.message_handler(commands=["broadcast"])
async def handle_broadcast(message: types.Message):
    if message.from_user.id not in ADMIN_IDS:
        # admin-only reply in both languages
        await message.reply("🚫 Admins only. / የአስተዳደር ብቻ።")
        return

    parts = message.text.split(" ",1)
    text_to_send = parts[1].strip() if len(parts) > 1 else ""
    media_file_id, media_type = _resolve_media_from_reply(message.reply_to_message)

    if not text_to_send and not media_file_id:
        await message.reply("⚠️ You must provide text or reply with media.\nUsage: /broadcast Hello {name}\n\n⚠️ ጽሑፍ ወይም ሚዲያ ማስገባት አለብዎት።\nUsage: /broadcast ሰላም {name}")
        return

    insert_res = supabase.table("broadcast_progress_new").insert({
        "last_sent_user_id": 0,
        "message": text_to_send,
        "media_file_id": media_file_id,
        "media_type": media_type
    }).execute()

    if not insert_res.data:
        await message.reply("❌ Failed to start broadcast.\n❌ የBroadcast ሂደት ማመንጨት አልተቻለም።")
        return

    progress_row = insert_res.data[0]
    success, fail, fetched = await _send_broadcast_batch(progress_row)

    if fetched == 0:
        await message.reply("✅ No users found.\n✅ ምንም ተጠቃሚ አልተገኘም።")
        return

    await message.reply(
        f"🚀 Broadcast started (batch ≤ {BATCH_SIZE})\n"
        f"✅ Sent: {success}\n❌ Failed: {fail}\n"
        f"➡️ Use /continue_broadcast to continue.\n\n"
        "🚀 Broadcast ተጀምሯል (batch ≤ {BATCH_SIZE})\n"
        f"✅ ተላከ: {success}\n❌ አልተላከም: {fail}\n"
        f"➡️ /continue_broadcast በመጨረሻ ቀጥሉ።"
    )

# --- Continue Broadcast Handler ---
@dp.message_handler(commands=["continue_broadcast"])
async def continue_broadcast(message: types.Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.reply("🚫 Admins only. / የአስተዳደር ብቻ።")
        return

    res = supabase.table("broadcast_progress_new").select("*").order("id", desc=True).limit(1).execute()
    if not res.data:
        await message.reply("⚠️ No previous broadcast found.\n⚠️ የቀደም ያለ Broadcast አልተገኘም።")
        return

    progress_row = res.data[0]
    success, fail, fetched = await _send_broadcast_batch(progress_row)

    if fetched == 0:
        await message.reply("✅ Broadcast already finished.\n✅ Broadcast ተጠናቀለ።")
        return

    await message.reply(
        f"✅ Batch finished. Sent: {success}, Failed: {fail}\n➡️ /continue_broadcast to continue.\n\n"
        f"✅ Batch ተጠናቀለ። ተላከ: {success}, አልተላከም: {fail}\n➡️ /continue_broadcast እንደገና ቀጥሉ።"
    )

# --- Run Bot ---
if __name__ == "__main__":
    executor.start_polling(dp, skip_updates=True)
