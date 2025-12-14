"""
Telegram Lottery Game Bot (single-file prototype)

Features implemented (prototype):
- User registration via /start or /register
- Persistent storage using SQLite: users, transactions, tickets, withdrawals
- Deposit flow (placeholders): credit/debit card (Stripe Checkout) and Crypto (Coinbase Commerce)
  - The code prepares payment session creation endpoints but leaves API keys/secret configuration and provisioning to you
- Buy lottery tickets (pay from wallet balance)
- Manual draw (admin-only) that selects winners and credits prize
- Withdrawals: create withdraw requests for Crypto (provide an address) or Card (placeholder)
- Admin commands: /draw, /pots, /payout (to mark withdrawals processed)

Important notes (read before running):
1) This is a prototype meant to demonstrate the logic and flows. It is NOT production-ready.
   - Do NOT use it to handle real card payments or store card data without proper PCI compliance.
   - For card payments use a PCI-compliant provider (Stripe Checkout, Stripe Elements, or a third-party provider) and never pass raw card numbers through your bot.
2) You must add API keys and configure webhooks for the payment providers you choose.
3) Withdrawals to credit/debit cards require payout providers and KYC/AML compliance (Stripe Connect, PayPal payouts, or banking rails). This example leaves card withdrawals as admin-manual.
4) Crypto deposits/withdrawals can be automated using Coinbase Commerce, BitPay, or running your own node — requires secure keys and careful handling.

Dependencies:
- python-telegram-bot (v13+ or v20+; this code uses the v13-style synchronous handlers)
- requests
- sqlite3 (std lib)

Install:
    pip install python-telegram-bot==13.15 requests

Run locally (polling):
    TELEGRAM_BOT_TOKEN=your_token_here python telegram_lottery_bot.py

Configuration (set these env vars or edit the top of the file):
  TELEGRAM_BOT_TOKEN
  ADMIN_TELEGRAM_IDS (comma separated list)
  STRIPE_SECRET_KEY (optional)
  COINBASE_COMMERCE_API_KEY (optional)

"""

import os
import sqlite3
import json
import time
import random
import logging
from datetime import datetime
from functools import wraps

import requests
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Updater, CommandHandler, CallbackContext, MessageHandler, Filters

# ----------------- CONFIG -----------------
TELEGRAM_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN', 'REPLACE_WITH_YOUR_TOKEN')
ADMIN_TELEGRAM_IDS = [int(x) for x in os.environ.get('ADMIN_TELEGRAM_IDS', '').split(',') if x.strip()] or []
STRIPE_SECRET_KEY = os.environ.get('STRIPE_SECRET_KEY', '')  # Use Stripe Checkout for card payments
COINBASE_COMMERCE_API_KEY = os.environ.get('COINBASE_COMMERCE_API_KEY', '')  # Use Coinbase Commerce for crypto
DATABASE = os.environ.get('LOTTERY_DB', 'lottery.db')
TICKET_COST = 5.00  # cost in platform currency units (e.g. USD)
PRIZE_POOL_PERCENT = 0.8  # 80% of collected ticket sales go to prize
HOUSE_EDGE_PERCENT = 1 - PRIZE_POOL_PERCENT
CURRENCY = 'USD'
# ------------------------------------------

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ----------------- DB HELPERS -----------------
def init_db():
    conn = sqlite3.connect(DATABASE)
    c = conn.cursor()
    # users: id, telegram_id, username, balance (float), created_at
    c.execute('''
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id INTEGER UNIQUE,
            username TEXT,
            balance REAL DEFAULT 0,
            created_at TEXT
        )
    ''')
    # transactions: id, user_id, type (deposit, ticket_purchase, payout, prize), amount, meta(json), created_at
    c.execute('''
        CREATE TABLE IF NOT EXISTS transactions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            ttype TEXT,
            amount REAL,
            meta TEXT,
            created_at TEXT
        )
    ''')
    # tickets: id, user_id, ticket_number, draw_id (nullable), created_at
    c.execute('''
        CREATE TABLE IF NOT EXISTS tickets(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            ticket_number TEXT,
            draw_id INTEGER,
            created_at TEXT
        )
    ''')
    # draws: id, name, status (open/closed/drawn), created_at, drawn_at, winner_ticket_id
    c.execute('''
        CREATE TABLE IF NOT EXISTS draws(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            status TEXT,
            created_at TEXT,
            drawn_at TEXT,
            winner_ticket_id INTEGER
        )
    ''')
    # withdrawals: id, user_id, method (crypto/card), amount, destination(json), status(requested/processed/failed), created_at
    c.execute('''
        CREATE TABLE IF NOT EXISTS withdrawals(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            method TEXT,
            amount REAL,
            destination TEXT,
            status TEXT,
            created_at TEXT
        )
    ''')
    conn.commit()
    conn.close()


def db_connect():
    return sqlite3.connect(DATABASE)

# ----------------- UTILS -----------------
def admin_only(func):
    @wraps(func)
    def wrapper(update: Update, context: CallbackContext, *args, **kwargs):
        user_id = update.effective_user.id
        if user_id in ADMIN_TELEGRAM_IDS:
            return func(update, context, *args, **kwargs)
        else:
            update.message.reply_text('Unauthorized: admin-only command.')
    return wrapper


def get_user_by_tg(telegram_id):
    conn = db_connect()
    c = conn.cursor()
    c.execute('SELECT id, telegram_id, username, balance, created_at FROM users WHERE telegram_id=?', (telegram_id,))
    row = c.fetchone()
    conn.close()
    if row:
        return {'id': row[0], 'telegram_id': row[1], 'username': row[2], 'balance': row[3], 'created_at': row[4]}
    return None


def create_user(telegram_id, username):
    conn = db_connect()
    c = conn.cursor()
    now = datetime.utcnow().isoformat()
    c.execute('INSERT OR IGNORE INTO users(telegram_id, username, created_at) VALUES(?,?,?)', (telegram_id, username, now))
    conn.commit()
    conn.close()


def adjust_balance(user_id, delta, ttype='adjust', meta=None):
    conn = db_connect()
    c = conn.cursor()
    c.execute('SELECT balance FROM users WHERE id=?', (user_id,))
    r = c.fetchone()
    if not r:
        conn.close()
        raise Exception('User not found')
    new_balance = r[0] + delta
    c.execute('UPDATE users SET balance=? WHERE id=?', (new_balance, user_id))
    c.execute('INSERT INTO transactions(user_id, ttype, amount, meta, created_at) VALUES(?,?,?,?,?)',
              (user_id, ttype, delta, json.dumps(meta or {}), datetime.utcnow().isoformat()))
    conn.commit()
    conn.close()
    return new_balance

# ----------------- BOT COMMANDS -----------------

def start(update: Update, context: CallbackContext):
    user = update.effective_user
    create_user(user.id, user.username or user.full_name)
    update.message.reply_text(
        f"Welcome {user.first_name}! You are registered for the Telegram Lottery Bot.\n\n" 
        "Commands:\n/register - (re)register\n/balance - see your balance\n/deposit - deposit funds (card/crypto)\n/buy_ticket - buy a lottery ticket\n/withdraw - request a withdrawal\n/help - more info\n")


def register_cmd(update: Update, context: CallbackContext):
    user = update.effective_user
    create_user(user.id, user.username or user.full_name)
    update.message.reply_text('You have been registered. Use /balance to view your balance.')


def balance_cmd(update: Update, context: CallbackContext):
    user = get_user_by_tg(update.effective_user.id)
    if not user:
        update.message.reply_text('No account found. Use /register to create one.')
        return
    update.message.reply_text(f"Balance: {user['balance']:.2f} {CURRENCY}")


def deposit_cmd(update: Update, context: CallbackContext):
    # Provide user with options; in production you'd create a payment session and a callback webhook
    keyboard = [[InlineKeyboardButton('Deposit by Card (Stripe)', callback_data='deposit_card')],
                [InlineKeyboardButton('Deposit by Crypto (Coinbase)', callback_data='deposit_crypto')]]
    update.message.reply_text('Choose deposit method:', reply_markup=InlineKeyboardMarkup(keyboard))


def buy_ticket_cmd(update: Update, context: CallbackContext):
    user = get_user_by_tg(update.effective_user.id)
    if not user:
        update.message.reply_text('Please /register first.')
        return
    if user['balance'] < TICKET_COST:
        update.message.reply_text(f'Insufficient funds. Ticket costs {TICKET_COST:.2f} {CURRENCY}. Use /deposit to add funds.')
        return
    # deduct cost
    new_balance = adjust_balance(user['id'], -TICKET_COST, ttype='ticket_purchase', meta={'ticket_cost': TICKET_COST})
    ticket_number = f"T{int(time.time())}{random.randint(1000,9999)}"
    conn = db_connect()
    c = conn.cursor()
    c.execute('INSERT INTO tickets(user_id, ticket_number, draw_id, created_at) VALUES(?,?,NULL,?)',
              (user['id'], ticket_number, datetime.utcnow().isoformat()))
    conn.commit()
    conn.close()
    update.message.reply_text(f'Ticket purchased! Your ticket number: {ticket_number}\nNew balance: {new_balance:.2f} {CURRENCY}')


def withdraw_cmd(update: Update, context: CallbackContext):
    # Simple text flow: /withdraw <crypto/card> <amount> <destination>
    # Example: /withdraw crypto 10 abc123btcaddress
    args = context.args
    if len(args) < 3:
        update.message.reply_text('Usage: /withdraw <crypto|card> <amount> <destination_address_or_card_id>')
        return
    method = args[0].lower()
    try:
        amount = float(args[1])
    except ValueError:
        update.message.reply_text('Invalid amount')
        return
    destination = ' '.join(args[2:])
    user = get_user_by_tg(update.effective_user.id)
    if not user:
        update.message.reply_text('Please /register first.')
        return
    if amount <= 0 or amount > user['balance']:
        update.message.reply_text('Invalid amount or insufficient funds.')
        return
    # create withdrawal request (admin to process)
    conn = db_connect()
    c = conn.cursor()
    c.execute('INSERT INTO withdrawals(user_id, method, amount, destination, status, created_at) VALUES(?,?,?,?,?,?)',
              (user['id'], method, amount, json.dumps({'destination': destination}), 'requested', datetime.utcnow().isoformat()))
    # deduct balance immediately (hold)
    adjust_balance(user['id'], -amount, ttype='withdraw_request', meta={'method': method, 'destination': destination})
    conn.commit()
    conn.close()
    update.message.reply_text(f'Withdrawal requested: {amount:.2f} {CURRENCY} via {method}. Admin will process it shortly.')


def help_cmd(update: Update, context: CallbackContext):
    update.message.reply_text('This is a prototype lottery bot. Use /deposit to fund your account and /buy_ticket to enter. Admins can run /draw to pick winners.')

# ----------------- CALLBACK HANDLERS (for deposit buttons) -----------------
from telegram.ext import CallbackQueryHandler

def callback_query_handler(update: Update, context: CallbackContext):
    query = update.callback_query
    query.answer()
    data = query.data
    if data == 'deposit_card':
        # In production, create a Stripe Checkout session server-side and send the session URL to the user.
        # Example (pseudocode):
        # import stripe
        # stripe.api_key = STRIPE_SECRET_KEY
        # session = stripe.checkout.Session.create(...)
        # query.message.reply_text('Open this link to pay: ' + session.url)
        query.message.reply_text('To deposit by card: (prototype) send a payment via your preferred card provider.\n\n' 
                                 'IMPLEMENTATION NOTE: create a Stripe Checkout session here and return the URL to the user.\n' 
                                 'See Stripe docs: https://stripe.com/docs/payments/checkout')
    elif data == 'deposit_crypto':
        # Create a coinbase commerce charge (or other provider) server-side and return hosted_url
        # Pseudocode:
        # headers = {'X-CC-Api-Key': COINBASE_COMMERCE_API_KEY, 'X-CC-Version':'2018-03-22'}
        # data = {'name':'Lottery deposit', 'description':'Deposit to lottery wallet', 'local_price':{'amount':'10','currency':'USD'}, 'pricing_type':'fixed_price'}
        # resp = requests.post('https://api.commerce.coinbase.com/charges', headers=headers, json=data)
        # hosted_url = resp.json()['data']['hosted_url']
        query.message.reply_text('To deposit by crypto: (prototype) create a Coinbase Commerce charge and send the hosted payment URL to the user.\n\n' 
                                 'IMPLEMENTATION NOTE: create a charge via Coinbase Commerce API and track charge webhook callbacks to credit user balances.')
    else:
        query.message.reply_text('Unknown action')

# ----------------- DRAW LOGIC -----------------
@admin_only
def draw_cmd(update: Update, context: CallbackContext):
    # Create a draw record for open tickets since last draw
    conn = db_connect()
    c = conn.cursor()
    c.execute('INSERT INTO draws(name, status, created_at) VALUES(?,?,?)', ('Manual draw', 'open', datetime.utcnow().isoformat()))
    draw_id = c.lastrowid
    # select tickets with draw_id NULL
    c.execute('SELECT id, user_id, ticket_number FROM tickets WHERE draw_id IS NULL')
    rows = c.fetchall()
    if not rows:
        update.message.reply_text('No tickets to draw.')
        conn.close()
        return
    # assign draw id to those tickets
    c.execute('UPDATE tickets SET draw_id=? WHERE draw_id IS NULL', (draw_id,))
    conn.commit()
    # randomly pick a winner among these tickets
    winner = random.choice(rows)
    winner_ticket_id = winner[0]
    winner_user_id = winner[1]
    # mark draw
    c.execute('UPDATE draws SET status=?, drawn_at=?, winner_ticket_id=? WHERE id=?', ('drawn', datetime.utcnow().isoformat(), winner_ticket_id, draw_id))
    # compute prize pool for this draw: sum of ticket purchases since last draw
    # For simplicity: compute sum of ticket purchases transactions since previous draw or forever
    # NOTE: in production you should robustly track per-draw contributions
    c.execute("SELECT SUM(amount) FROM transactions WHERE ttype='ticket_purchase'")
    total_ticket_sales = c.fetchone()[0] or 0.0
    prize_pool = total_ticket_sales * PRIZE_POOL_PERCENT
    # award prize to winner user
    # For prototype: give entire prize pool to winner
    c.execute('SELECT telegram_id FROM users WHERE id=?', (winner_user_id,))
    winner_telegram = c.fetchone()[0]
    adjust_balance(winner_user_id, prize_pool, ttype='prize', meta={'draw_id': draw_id, 'ticket_id': winner_ticket_id})
    conn.commit()
    conn.close()
    update.message.reply_text(f'Draw completed! Winner ticket: {winner[2]} (tg: {winner_telegram}), prize: {prize_pool:.2f} {CURRENCY}')

@admin_only
def list_pots_cmd(update: Update, context: CallbackContext):
    conn = db_connect()
    c = conn.cursor()
    c.execute("SELECT SUM(amount) FROM transactions WHERE ttype='ticket_purchase'")
    total = c.fetchone()[0] or 0.0
    conn.close()
    update.message.reply_text(f'Total ticket sales (all-time): {total:.2f} {CURRENCY}\nPrize pool approx: {total*PRIZE_POOL_PERCENT:.2f} {CURRENCY}')

@admin_only
def list_withdrawals_cmd(update: Update, context: CallbackContext):
    conn = db_connect()
    c = conn.cursor()
    c.execute('SELECT id, user_id, method, amount, destination, status, created_at FROM withdrawals WHERE status="requested"')
    rows = c.fetchall()
    if not rows:
        update.message.reply_text('No pending withdrawals')
        conn.close()
        return
    msg = 'Pending withdrawals:\n'
    for r in rows:
        msg += f'ID:{r[0]} user:{r[1]} method:{r[2]} amount:{r[3]} dest:{r[4]} created:{r[6]}\n'
    conn.close()
    update.message.reply_text(msg)

@admin_only
def process_withdrawal_cmd(update: Update, context: CallbackContext):
    # Usage: /payout <withdrawal_id> <approve|reject>
    args = context.args
    if len(args) < 2:
        update.message.reply_text('Usage: /payout <withdrawal_id> <approve|reject>')
        return
    wid = int(args[0])
    action = args[1].lower()
    conn = db_connect()
    c = conn.cursor()
    c.execute('SELECT id, user_id, method, amount, destination, status FROM withdrawals WHERE id=?', (wid,))
    r = c.fetchone()
    if not r:
        update.message.reply_text('Withdrawal not found')
        conn.close()
        return
    if action == 'approve':
        # In production: call crypto provider to send coin -> update status accordingly
        c.execute('UPDATE withdrawals SET status=? WHERE id=?', ('processed', wid))
        conn.commit()
        update.message.reply_text(f'Withdrawal {wid} marked processed. (You should have performed an external payout)')
    else:
        # refund user
        c.execute('UPDATE withdrawals SET status=? WHERE id=?', ('rejected', wid))
        c.execute('SELECT user_id, amount FROM withdrawals WHERE id=?', (wid,))
        row = c.fetchone()
        if row:
            uid, amount = row[0], row[1]
            adjust_balance(uid, amount, ttype='withdraw_refund', meta={'withdrawal_id': wid})
        conn.commit()
        update.message.reply_text(f'Withdrawal {wid} rejected and refunded')
    conn.close()

# ----------------- WEBHOOKS / PAYMENT CALLBACKS (SKELETON) -----------------
# NOTE: For production, you'll need a web server (Flask/FastAPI) to accept provider webhooks.
# Below are pseudocode examples to show where you'd credit the user's account when a payment completes.

# Example: handle_stripe_webhook(payload)
#   parse event, if event['type']=='checkout.session.completed': get metadata['telegram_id'] and amount -> credit user

# Example: handle_coinbase_webhook(payload)
#   if charge: confirmed -> credit user (metadata must map to telegram_id or user_id)

# ----------------- STARTUP -----------------

def main():
    init_db()
    updater = Updater(TELEGRAM_BOT_TOKEN, use_context=True)
    dp = updater.dispatcher

    dp.add_handler(CommandHandler('start', start))
    dp.add_handler(CommandHandler('register', register_cmd))
    dp.add_handler(CommandHandler('balance', balance_cmd))
    dp.add_handler(CommandHandler('deposit', deposit_cmd))
    dp.add_handler(CommandHandler('buy_ticket', buy_ticket_cmd))
    dp.add_handler(CommandHandler('withdraw', withdraw_cmd, pass_args=True))
    dp.add_handler(CommandHandler('help', help_cmd))
    dp.add_handler(CommandHandler('draw', draw_cmd))
    dp.add_handler(CommandHandler('pots', list_pots_cmd))
    dp.add_handler(CommandHandler('pending_withdrawals', list_withdrawals_cmd))
    dp.add_handler(CommandHandler('payout', process_withdrawal_cmd, pass_args=True))

    dp.add_handler(CallbackQueryHandler(callback_query_handler))

    updater.start_polling()
    logger.info('Bot started (polling).')
    updater.idle()

if __name__ == '__main__':
    main()
