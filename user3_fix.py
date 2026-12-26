from telethon import TelegramClient, events
import asyncio
import time
import re

import config
from config import DATABASE_URL_TABLET as DSN
if __package__:
    from . import bank27 as bank
else:
    import bank27 as bank

WITHDRAW_GROUP = config.WITHDRAW_GROUP
MEOWIE = getattr(config, "MEOWIE", "MeowieQIVBot")
ID_GROUP = getattr(config, "ID_GROUP", None)  # historical receipts only
MEOWIE_ID = WITHDRAW_GROUP_ID = None
client = None
normalize_text = bank.normalize_text


async def get_meowie_id():
    return MEOWIE_ID


async def find_meowie_reply(
    reply_to_id,
    must_contain=None,
    button_text=None,
    timeout=30,
    prompt_menu_id=None
):
    # بانک همیشه با MeowieQIVBot کار می‌کند.
    meowie_id = await get_meowie_id()
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        messages = await client.get_messages(
            WITHDRAW_GROUP,
            limit=40
        )

        for message in messages:
            if message.sender_id != meowie_id or message.chat_id != WITHDRAW_GROUP_ID or getattr(message,"fwd_from",None):
                continue

            text = message.raw_text or ""

            if prompt_menu_id is not None:
                if message.chat_id != WITHDRAW_GROUP_ID:
                    continue
                if message.id <= reply_to_id or message.id < prompt_menu_id:
                    continue
                if message.reply_to_msg_id not in (None, reply_to_id, prompt_menu_id):
                    continue

                panel_text = normalize_text(text)
                if not all(
                    normalize_text(phrase) in panel_text
                    for phrase in must_contain
                ):
                    continue
            else:
                if message.reply_to_msg_id != reply_to_id:
                    continue
                if must_contain and not any(
                    phrase in text for phrase in must_contain
                ):
                    continue

            if button_text:
                found = any(
                    button.text and button_text in button.text
                    for row in (message.buttons or [])
                    for button in row
                )

                if not found:
                    continue

            return message

        await asyncio.sleep(1)

    return None

def confirm_button(message):
    matches = []
    for row in message.buttons or []:
        for button in row:
            label = normalize_text(button.text).replace("تائید", "تایید")
            label = re.sub(r"[\ufe0e\ufe0f\u2066-\u2069]", "", label).strip()
            if not getattr(button, "data", None):
                continue
            if re.fullmatch(r"[✅✔✓☑]|[✅✔✓☑]? *(?:تایید|تاییدیه|بله|اره|انتقال بده|انجام بده|تایید انتقال|تایید تراکنش) *[✅✔✓☑]?", label):
                matches.append(button)
    return matches[0] if len(matches) == 1 else None


async def find_confirm_panel(
    card,
    amount,
    amount_msg,
    prompt_id,
    menu_id,
    command_id,
    timeout=30
):
    meowie_id = await get_meowie_id()
    deadline = time.monotonic() + timeout
    reply_ids = {amount_msg.id, prompt_id, menu_id, command_id}


    while time.monotonic() < deadline:
        messages = await client.get_messages(WITHDRAW_GROUP, limit=40)
        for message in messages:
            if (message.sender_id != meowie_id or message.chat_id != WITHDRAW_GROUP_ID
                    or getattr(message, "fwd_from", None)):
                continue
            edited = (message.id == prompt_id and message.edit_date is not None
                      and message.edit_date >= amount_msg.date)
            if not (edited or (message.id > amount_msg.id and message.reply_to_msg_id in reply_ids)):
                continue
            raw = message.raw_text or ""
            if "مطمئنیمیخوایکارتبهکارتکنی" not in normalize_text(raw).replace(" ", ""):
                continue
            if bank.matches_values(raw, card, amount) and message.buttons and message.buttons[0]:
                chosen = confirm_button(message)
                if chosen is not None:
                    return message, chosen
        await asyncio.sleep(1)
    return None


async def click_button_containing(message, text):
    for row in (message.buttons or []):
        for button in row:
            if button.text and text in button.text:
                await button.click()
                return True

    return False

# ================= BANK WITHDRAW =================


async def verify_bank_result(rid, panel, card, amount, timeout=30, receipt_id=None):
    deadline = time.monotonic() + timeout
    while True:
        original = await client.get_messages(WITHDRAW_GROUP, ids=receipt_id or panel)
        if bank.valid_receipt(original, panel, card, amount, MEOWIE_ID, WITHDRAW_GROUP_ID):
            return bank.finish(DSN, rid, original.id)
        if receipt_id:
            return False
        for message in await client.get_messages(WITHDRAW_GROUP, limit=40):
            if bank.valid_receipt(message, panel, card, amount, MEOWIE_ID, WITHDRAW_GROUP_ID):
                return bank.finish(DSN, rid, message.id)
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(2)


STEP_TIMEOUT = 30


async def timed(fn, *args, **kwargs):
    return await asyncio.wait_for(fn(*args, **kwargs), timeout=STEP_TIMEOUT)


async def prepare_panel(request_id, card, amount):
    amount_text = str(amount)
    sent = await timed(client.send_message,
        WITHDRAW_GROUP,
        "بانک میویی"
    )

    menu_msg = await timed(find_meowie_reply,
        sent.id,
        button_text="کارت به کارت",
        timeout=30
    )

    if not menu_msg:
        print("❌ منوی بانک میویی نیومد")
        return

    if not await timed(click_button_containing,
        menu_msg,
        "کارت به کارت"
    ):
        print("❌ دکمه کارت به کارت پیدا نشد")
        return

    prompt_msg = await timed(find_meowie_reply,
        sent.id,
        must_contain=[
            "شماره حساب مقصد",
            "همین پیام بفرست"
        ],
        timeout=30,
        prompt_menu_id=menu_msg.id
    )

    if not prompt_msg:
        print("❌ پنل مبلغ و شماره حساب نیومد")
        return

    amount_msg = await timed(client.send_message,
        WITHDRAW_GROUP,
        f"{amount_text} {card}",
        reply_to=prompt_msg.id
    )

    confirm_msg = await timed(find_confirm_panel,
        card=card,
        amount=amount,
        amount_msg=amount_msg,
        prompt_id=prompt_msg.id,
        menu_id=menu_msg.id,
        command_id=sent.id,
        timeout=30
    )

    if not confirm_msg:
        print("پنل معتبر پیدا نشد، درخواست", request_id)
        return

    return confirm_msg


async def process_bank_card_withdraw(request_id, user_id, card, amount):
    try:
        confirm_msg = await prepare_panel(request_id, card, amount)
    except Exception as error:
        print("خطا پیش از تأیید", request_id, type(error).__name__)
        confirm_msg = None
    if not confirm_msg:
        if bank.finish(DSN, request_id):
            print("برداشت ناموفق قبل از تأیید", request_id)
        else:
            print("شکست ثبت نشد، وضعیت را بررسی کنید", request_id)
        return
    # Authorization may have committed even if the connection failed.
    try:
        confirm_msg, button = confirm_msg
        bank.arm(DSN, request_id, confirm_msg.id)
        await timed(button.click)
        if await timed(verify_bank_result, request_id, confirm_msg.id, card, amount):
            print("تسویه بانکی", request_id)
            return
    except Exception as error:
        print("نتیجه قطعی نیست", request_id, type(error).__name__)
    bank.hold(DSN, request_id)
    print("نیاز به بررسی بانک، بدون تکرار انتقال", request_id)


async def process_withdraw_queue():
    while True:
        try:
            row = bank.claim(DSN)
            if row:
                await process_bank_card_withdraw(*row)
        except Exception as error:
            print("خطا در صف", type(error).__name__)
            await asyncio.sleep(5)
        await asyncio.sleep(2)


async def receipt_handler(event):
    if not event.is_private:
        return
    text = normalize_text(event.raw_text)
    match = re.fullmatch(r"رسیدم رو بده(?: ❤️| (قدیمی|[0-9]{1,10}))?", text)
    if not match:
        return
    uid = event.sender_id
    key = match[1]
    with bank.transaction(DSN) as c:
        c.execute("SELECT request FROM receipt_request WHERE user_id=%s", (uid,))
        enabled = c.fetchone() == (1,)
        receipt = None
        if enabled and key != "قدیمی":
            c.execute("""SELECT a.receipt,'card' FROM mio27.attempts a
                JOIN withdraw_queue q ON q.id=a.request_id
                WHERE q.user_id=%s AND a.phase='paid' AND (%s::bigint IS NULL OR q.id=%s)
                ORDER BY a.finished_at DESC LIMIT 1""", (uid, key, key))
            receipt = c.fetchone()
        if enabled and not receipt and key in (None, "قدیمی"):
            c.execute("SELECT message_id,withdraw_type FROM withdraw_receipts WHERE user_id=%s", (uid,))
            receipt = c.fetchone()
    if not enabled:
        return await event.reply("❌ درخواست رسیدی ثبت نشده.")
    if not receipt or not receipt[0]:
        return await event.reply("❌ رسید پیدا نشد.")
    source = ID_GROUP if receipt[1] == "id" else WITHDRAW_GROUP
    if not source:
        return await event.reply("برای دسترسی به رسید قدیمی با مدیر تماس بگیر.")
    try:
        await client.forward_messages(uid, receipt[0], source)
    except Exception:
        return await event.reply("ارسال رسید ممکن نشد. درخواست شما محفوظ است.")
    with bank.transaction(DSN) as c:
        c.execute("UPDATE receipt_request SET request=0 WHERE user_id=%s", (uid,))


async def main():
    global client, MEOWIE_ID, WITHDRAW_GROUP_ID
    with bank.transaction(DSN) as c:
        c.execute("SELECT count(*) FROM mio27.attempts WHERE phase IN ('claimed','armed','review')")
        print("برداشت‌های نیازمند بررسی", c.fetchone()[0])
    client = TelegramClient("mio_account", config.API_ID, config.API_HASH,
                            request_retries=0, flood_sleep_threshold=0)
    client.add_event_handler(receipt_handler, events.NewMessage(incoming=True))
    import qrcode
    from getpass import getpass
    from telethon.errors import SessionPasswordNeededError

    await client.connect()
    if not await client.is_user_authorized():
        login = await client.qr_login()
        while True:
            qr = qrcode.QRCode(border=2)
            qr.add_data(login.url)
            qr.print_ascii(invert=True)
            try:
                await login.wait()
                break
            except asyncio.TimeoutError:
                print("مهلت اسکن تموم شد. QR تازه رو اسکن کن.")
                await login.recreate()
            except SessionPasswordNeededError:
                await client.sign_in(password=getpass("رمز دومرحله‌ای تلگرام: "))
                break


    entity = await client.get_entity(MEOWIE)
    if not entity.bot or entity.id != getattr(config, "BANK_BOT_ID", entity.id):
        raise RuntimeError("Unexpected bank identity")
    MEOWIE_ID = entity.id
    WITHDRAW_GROUP_ID = await client.get_peer_id(WITHDRAW_GROUP)
    print("FreeMIO V27 · فاصله بانکی", bank.BANK_TRANSFER_DELAY)
    import sys
    if len(sys.argv) > 1:
        if len(sys.argv) not in (3, 4) or sys.argv[1] != "--verify":
            raise SystemExit("Userbot3.py [--verify REQUEST_ID [RECEIPT_ID]]")
        rid = int(sys.argv[2])
        with bank.transaction(DSN) as c:
            c.execute("""SELECT panel,target_username,amount FROM mio27.attempts a
                         JOIN withdraw_queue q ON q.id=a.request_id
                         WHERE request_id=%s AND phase IN ('review','armed') AND panel IS NOT NULL""", (rid,))
            row = c.fetchone()
        if not row or not await verify_bank_result(rid, *row, timeout=0,
                receipt_id=int(sys.argv[3]) if len(sys.argv) == 4 else None):
            raise SystemExit("رسید معتبر پیدا نشد. درخواست همچنان مسدود است.")
        print("رسید تأیید و تسویه شد", rid)
        await client.disconnect()
        return
    task = asyncio.create_task(process_withdraw_queue())
    try:
        await client.run_until_disconnected()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
