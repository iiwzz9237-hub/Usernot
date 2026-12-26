"""Transactional bank queue. No network request occurs inside a transaction."""
import re
import unicodedata
from contextlib import contextmanager
from threading import local

import psycopg2

BANK_TRANSFER_DELAY = 300
_session = local()


@contextmanager
def transaction(dsn):
    # Tablet polling reuses a connection. A failed operation is never replayed.
    db = getattr(_session, 'db', None)
    if db is None or db.closed or _session.dsn != dsn:
        if db is not None:
            db.close()
        db = psycopg2.connect(dsn, connect_timeout=10)
        _session.db, _session.dsn = db, dsn
    try:
        with db, db.cursor() as c:
            c.execute("SET LOCAL lock_timeout='6s'; SET LOCAL statement_timeout='15s'")
            yield c
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        db.close()
        raise


def cooldown(c):
    c.execute("""UPDATE withdraw_transfer_limits SET delay_seconds=%s,
        updated_at=extract(epoch FROM clock_timestamp()),
        next_allowed_at=greatest(next_allowed_at, extract(epoch FROM clock_timestamp())+%s)
        WHERE method='card'""", (BANK_TRANSFER_DELAY, BANK_TRANSFER_DELAY))
    if c.rowcount != 1:
        raise RuntimeError("Bank timer unavailable")


def claim(dsn):
    with transaction(dsn) as c:
        c.execute("""SELECT next_allowed_at FROM withdraw_transfer_limits
                     WHERE method='card' FOR UPDATE""")
        if not c.fetchone():
            raise RuntimeError("Bank timer missing")
        c.execute("""SELECT q.id,q.user_id,q.target_username,q.amount
           FROM withdraw_queue q JOIN users u ON u.user_id=q.user_id
           WHERE q.status=0 AND q.withdraw_type='card' AND q.amount BETWEEN 1 AND u.balance
             AND u.mio_manual_lock IS NULL AND q.target_username ~ '^[0-9]{10,20}$'
             AND NOT EXISTS(SELECT FROM mio_user_bans b WHERE b.user_id=q.user_id AND b.active)
             AND (SELECT next_allowed_at FROM withdraw_transfer_limits WHERE method='card')
                 <= extract(epoch FROM clock_timestamp())
             AND NOT EXISTS(SELECT FROM mio27.attempts WHERE phase IN ('claimed','armed'))
           ORDER BY q.id LIMIT 1 FOR UPDATE OF u,q""")
        row = c.fetchone()
        if row:
            c.execute("INSERT INTO mio27.attempts(request_id,phase) VALUES(%s,'claimed')", (row[0],))
            c.execute("UPDATE withdraw_queue SET status=1 WHERE id=%s AND status=0", (row[0],))
            if c.rowcount != 1:
                raise RuntimeError("Claim lost")
            cooldown(c)
        return row


def arm(dsn, rid, panel):
    # This commit must precede the only financial click. Never retry this operation.
    with transaction(dsn) as c:
        c.execute("""UPDATE mio27.attempts a SET phase='armed',panel=%s
            FROM withdraw_queue q JOIN users u ON u.user_id=q.user_id
            WHERE q.id=a.request_id AND q.status=1 AND a.request_id=%s AND phase='claimed'
              AND q.amount BETWEEN 1 AND u.balance AND u.mio_manual_lock IS NULL
              AND NOT EXISTS(SELECT FROM mio_user_bans b WHERE b.user_id=q.user_id AND b.active)
              AND EXISTS(SELECT FROM mio_cards.profile(q.user_id) WHERE card=q.target_username)""",
                  (panel, rid))
        if c.rowcount != 1:
            raise RuntimeError("Bank authorization no longer valid")
        cooldown(c)


def hold(dsn, rid):
    with transaction(dsn) as c:
        c.execute("""UPDATE mio27.attempts SET phase='review'
                     WHERE request_id=%s AND phase IN ('claimed','armed')""", (rid,))
        if c.rowcount:
            cooldown(c)


def finish(dsn, rid, receipt=None, *, verified_unpaid=False):
    """Only before the click, after verified receipt, or explicit operator reconciliation."""
    with transaction(dsn) as c:
        c.execute("""SELECT q.id FROM withdraw_queue q JOIN users u ON q.user_id=u.user_id
                     WHERE q.id=%s AND q.status=1 AND q.withdraw_type='card' FOR UPDATE OF u,q""", (rid,))
        if not c.fetchone():
            return False
        if receipt is not None:
            c.execute("""UPDATE mio27.attempts SET phase='paid',receipt=%s,
                decision='bank receipt',finished_at=clock_timestamp()
                WHERE request_id=%s AND phase IN ('armed','review') AND panel IS NOT NULL""",
                      (receipt, rid))
        else:
            c.execute("""UPDATE mio27.attempts SET phase='failed',finished_at=clock_timestamp(),
                decision=%s WHERE request_id=%s AND
                (phase='claimed' OR (phase='review' AND %s))""",
                      ('operator verified unpaid' if verified_unpaid else 'before confirmation',
                       rid, verified_unpaid))
        if c.rowcount != 1:
            raise RuntimeError("Unresolved bank attempt")
        c.execute("""UPDATE withdraw_queue SET status=%s,completed_time=extract(epoch FROM clock_timestamp())
                     WHERE id=%s AND status=1""", (2 if receipt is not None else 3, rid))
        if c.rowcount != 1:
            raise RuntimeError("Settlement lost")
        cooldown(c)
        return True


def normalize_text(value):
    text = unicodedata.normalize("NFKC", value or "")
    text = text.translate(str.maketrans({"ي":"ی", "ك":"ک", "آ":"ا", "أ":"ا", "إ":"ا",
        "\u200c":" ", "\u200d":"", "\u200e":"", "\u200f":"", "\ufeff":""}))
    return re.sub(r"\s+", " ", re.sub(r"\d", lambda m: str(int(m[0])), text)).strip()


def matches_values(raw, card, amount):
    # Require two separate, exact fields. A substring of a card or a decimal is not an amount.
    numbers = []
    destination = []
    stated_amount = []
    for line in raw.splitlines():
        for token in re.findall(r"[0-9]+(?:[ ,٬،.٫\-]+[0-9]+)*", normalize_text(line)):
            value = re.sub(r"[ ,٬،\-]", "", token)
            numbers.append(value)
            if re.search("مقصد|گیرنده|به شماره", normalize_text(line)):
                destination.append(value)
            if re.search("مبلغ|مقدار", normalize_text(line)) and "کارمزد" not in line:
                stated_amount.append(value)
    if destination and str(card) not in destination:
        return False
    if stated_amount and str(amount) not in stated_amount:
        return False
    if str(card) not in numbers:
        return False
    numbers.remove(str(card))
    return str(amount) in numbers


def valid_receipt(message, panel, card, amount, sender, chat):
    if (not message or message.sender_id != sender or message.chat_id != chat
            or getattr(message, "fwd_from", None)):
        return False
    if message.id == panel:
        if not message.edit_date:
            return False
    elif message.id <= panel or message.reply_to_msg_id != panel:
        return False
    raw = message.raw_text or ""
    text = normalize_text(raw)
    if re.search(r"ناموفق|نا موفق|نشد|نگرفت|نکرد|لغو|خطا|نیست|ناکام|در حال|منتظر|مطمئن|ایا |برگشت|نامشخص|رد شد|نامعتبر|کافی نیست|❌|[؟?]", text):
        return False
    success = re.search(r"(?:تراکنش موفقیت ?امیز بود|با موفقیت (?:انجام|منتقل|انتقال داده|واریز|پرداخت|ارسال) شد|"
                        r"(?:انتقال|واریز|تراکنش|کارت به کارت) (?:با موفقیت انجام شد|موفق بود))(?=\W|$)", text)
    return bool(success and matches_values(raw, card, amount))
