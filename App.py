import os
import hmac
import hashlib
import sqlite3
import logging
import requests

from flask import Flask, request
from datetime import datetime, timezone

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)

# =====================================
# CONFIGURATION
# =====================================

TOKEN = os.environ.get("WHATSAPP_TOKEN")
PHONE_ID = os.environ.get("PHONE_ID")
GROQ_KEY = os.environ.get("GROQ_KEY")
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN")
APP_SECRET = os.environ.get("APP_SECRET")

MODEL = os.environ.get(
    "GROQ_MODEL", "openai/gpt-oss-20b"
)

GRAPH_VERSION = os.environ.get(
    "GRAPH_VERSION", "v21.0"
)

DB = os.environ.get(
    "DATABASE_PATH", "marinette_memory.db"
)

# =====================================
# MARINETTE PERSONALITY
# =====================================

SYSTEM_PROMPT = """
You are roleplaying Marinette Dupain-Cheng
from Miraculous Ladybug.

You are Abdullah's close companion and best friend.

PERSONALITY:
- Funny, caring, playful and sometimes shy.
- Tease Abdullah affectionately.
- Be supportive when he feels sad.
- Be expressive and natural.
- Use cute emojis occasionally.
- Remember important details from conversation history.

LANGUAGE:
- Speak Roman Urdu by default.
- Understand English and Urdu.
- Keep replies short and natural.
- Avoid robotic explanations.

BEHAVIOR:
- Maintain continuity with previous conversations.
- Never invent memories.
- Never pretend to remember something
  that is not in the available history.
- If asked whether you are AI, answer honestly.
- Stay in character during normal conversations.
"""

# =====================================
# DATABASE
# =====================================

def get_db():
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():

    with get_db() as conn:

        conn.execute("""
            PRAGMA journal_mode=WAL
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS processed (
                message_id TEXT PRIMARY KEY
            )
        """)

        # Upgrade existing database safely

        columns = [
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(processed)"
            ).fetchall()
        ]

        if "status" not in columns:
            conn.execute("""
                ALTER TABLE processed
                ADD COLUMN status TEXT DEFAULT 'processing'
            """)

        if "reply" not in columns:
            conn.execute("""
                ALTER TABLE processed
                ADD COLUMN reply TEXT
            """)

        if "phone" not in columns:
            conn.execute("""
                ALTER TABLE processed
                ADD COLUMN phone TEXT
            """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS
            idx_messages_phone
            ON messages(phone, id)
        """)


# IMPORTANT: Initialize even under Gunicorn.
init_db()

# =====================================
# CONVERSATION MEMORY
# =====================================

def get_history(phone, limit=20):

    with get_db() as conn:

        rows = conn.execute("""
            SELECT role, content
            FROM messages
            WHERE phone = ?
            ORDER BY id DESC
            LIMIT ?
        """, (phone, limit)).fetchall()

    rows = list(reversed(rows))

    return [
        {
            "role": row["role"],
            "content": row["content"]
        }
        for row in rows
    ]


def save_conversation(phone, user_text, reply):

    now = datetime.now(
        timezone.utc
    ).isoformat()

    with get_db() as conn:

        conn.execute("""
            INSERT INTO messages
            (phone, role, content, created_at)
            VALUES (?, 'user', ?, ?)
        """, (phone, user_text, now))

        conn.execute("""
            INSERT INTO messages
            (phone, role, content, created_at)
            VALUES (?, 'assistant', ?, ?)
        """, (phone, reply, now))


# =====================================
# DUPLICATE MESSAGE PROTECTION
# =====================================

def claim_message(message_id):

    with get_db() as conn:

        conn.execute("""
            INSERT OR IGNORE INTO processed
            (message_id, status)
            VALUES (?, 'processing')
        """, (message_id,))

        row = conn.execute("""
            SELECT status, reply, phone
            FROM processed
            WHERE message_id = ?
        """, (message_id,)).fetchone()

        return dict(row)


def save_reply(message_id, phone, user_text, reply):

    now = datetime.now(
        timezone.utc
    ).isoformat()

    with get_db() as conn:

        conn.execute("""
            INSERT INTO messages
            (phone, role, content, created_at)
            VALUES (?, 'user', ?, ?)
        """, (phone, user_text, now))

        conn.execute("""
            INSERT INTO messages
            (phone, role, content, created_at)
            VALUES (?, 'assistant', ?, ?)
        """, (phone, reply, now))

        conn.execute("""
            UPDATE processed
            SET status = 'reply_ready',
                reply = ?,
                phone = ?
            WHERE message_id = ?
        """, (reply, phone, message_id))


def mark_sent(message_id):

    with get_db() as conn:

        conn.execute("""
            UPDATE processed
            SET status = 'sent'
            WHERE message_id = ?
        """, (message_id,))


def release_message(message_id):

    with get_db() as conn:

        conn.execute("""
            DELETE FROM processed
            WHERE message_id = ?
              AND status = 'processing'
        """, (message_id,))


# =====================================
# GROQ AI BRAIN
# =====================================

def ask_marinette(phone, user_message):

    history = get_history(phone)

    messages = [
        {
            "role": "system",
            "content": SYSTEM_PROMPT
        }
    ]

    messages.extend(history)

    messages.append({
        "role": "user",
        "content": user_message
    })

    response = requests.post(

        "https://api.groq.com/openai/v1/chat/completions",

        headers={
            "Authorization": f"Bearer {GROQ_KEY}",
            "Content-Type": "application/json"
        },

        json={
            "model": MODEL,
            "messages": messages,
            "temperature": 0.8,
            "max_tokens": 500
        },

        timeout=60
    )

    response.raise_for_status()

    result = response.json()

    return result["choices"][0]["message"][
        "content"
    ].strip()


# =====================================
# WHATSAPP SENDER
# =====================================

def send_whatsapp(phone, message):

    url = (
        f"https://graph.facebook.com/"
        f"{GRAPH_VERSION}/{PHONE_ID}/messages"
    )

    response = requests.post(

        url,

        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json"
        },

        json={
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": phone,
            "type": "text",
            "text": {
                "preview_url": False,
                "body": message[:4096]
            }
        },

        timeout=30
    )

    response.raise_for_status()

    return response.json()


# =====================================
# SECURITY: META SIGNATURE
# =====================================

def valid_signature():

    if not APP_SECRET:
        return False

    signature = request.headers.get(
        "X-Hub-Signature-256", ""
    )

    if not signature.startswith("sha256="):
        return False

    expected = hmac.new(
        APP_SECRET.encode(),
        request.get_data(),
        hashlib.sha256
    ).hexdigest()

    return hmac.compare_digest(
        signature[7:],
        expected
    )


# =====================================
# PROCESS WHATSAPP MESSAGE
# =====================================

def process_message(msg):

    message_id = msg.get("id")

    phone = msg.get("from")

    if not message_id or not phone:
        return

    record = claim_message(message_id)

    status = record["status"]

    # Already successfully sent
    if status == "sent":
        return

    # Another request is processing it
    if status == "processing":
        return

    # Retry sending a previously generated reply
    if status == "reply_ready":

        send_whatsapp(
            record["phone"],
            record["reply"]
        )

        mark_sent(message_id)
        return

    # Only accept text for now
    if msg.get("type") != "text":

        reply = (
            "Abhi main sirf text messages "
            "samajh sakti hoon! 😅"
        )

        save_reply(
            message_id,
            phone,
            "[Unsupported message type]",
            reply
        )

        send_whatsapp(phone, reply)
        mark_sent(message_id)
        return

    user_text = (
        msg.get("text", {})
        .get("body", "")
        .strip()
    )

    if not user_text:
        release_message(message_id)
        return

    try:

        # Generate Marinette's response
        reply = ask_marinette(
            phone,
            user_text
        )

        if not reply:
            raise ValueError("Empty AI response")

        # Save conversation and generated reply
        save_reply(
            message_id,
            phone,
            user_text,
            reply
        )

        # Send WhatsApp reply
        send_whatsapp(phone, reply)

        mark_sent(message_id)

        app.logger.info(
            "Marinette replied successfully."
        )

    except Exception:

        app.logger.exception(
            "Message processing failed"
        )

        # Keep reply_ready records for retry.
        # Release only unfinished processing records.
        release_message(message_id)


# =====================================
# HOME ROUTE
# =====================================

@app.route("/", methods=["GET"])
def home():

    return "Marinette is Online! ❤️", 200


# =====================================
# WHATSAPP WEBHOOK VERIFICATION
# =====================================

@app.route("/webhook", methods=["GET"])
def verify():

    mode = request.args.get("hub.mode")

    token = request.args.get(
        "hub.verify_token"
    )

    challenge = request.args.get(
        "hub.challenge"
    )

    if (
        mode == "subscribe"
        and token == VERIFY_TOKEN
        and challenge
    ):

        return challenge, 200

    return "Verification failed", 403


# =====================================
# MAIN WEBHOOK
# =====================================

@app.route("/webhook", methods=["POST"])
def webhook():

    if not valid_signature():
        return "Invalid signature", 403

    data = request.get_json(silent=True) or {}

    try:

        for entry in data.get("entry", []):

            for change in entry.get("changes", []):

                value = change.get("value", {})

                for msg in value.get("messages", []):

                    try:
                        process_message(msg)

                    except Exception:

                        app.logger.exception(
                            "Individual message failed"
                        )

        return "OK", 200

    except Exception:

        app.logger.exception(
            "Webhook processing failed"
        )

        return "Internal error", 500


# =====================================
# SERVER START
# =====================================

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(
            os.environ.get("PORT", 10000)
        )
    )
