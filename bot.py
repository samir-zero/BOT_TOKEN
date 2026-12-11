#!/usr/bin/env python3
"""Telegram pass-seller bot. Runs inside GitHub Actions (long polling).

State is kept in state.enc (encrypted with STATE_KEY) and committed back to
the repo, so balances/passes survive restarts. Secrets come from env vars.
"""
import os
import sys
import json
import time
import signal
import subprocess
import traceback
import urllib.request
import urllib.parse

from cryptography.fernet import Fernet

TOKEN = os.environ.get("BOT_TOKEN", "")
KEY = os.environ.get("STATE_KEY", "")
OWNER = int(os.environ.get("OWNER_ID", "8608283720"))
PAY = os.environ.get("PAY_NUMBER", "01613942402")
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", str(5 * 3600 + 50 * 60)))
PUSH_EVERY = 30
STATE_FILE = "state.enc"

PLANS = {
    "1d": ("1 Din", 200),
    "7d": ("7 Din", 1000),
    "30d": ("30 Din", 1500),
    "1200d": ("1200 Din", 2000),
    "life": ("Lifetime", 2500),
}

S = {}
dirty = False
stop = False
fernet = None


# ---------- storage ----------
def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "rb") as f:
            return json.loads(fernet.decrypt(f.read()))
    return {"offset": 0, "seq": 0, "users": {}, "deposits": [], "orders": [], "passes": []}


def git(*a):
    return subprocess.run(["git", *a], capture_output=True, text=True)


def push():
    """Write encrypted state and commit it (only inside GitHub Actions)."""
    global dirty
    with open(STATE_FILE, "wb") as f:
        f.write(fernet.encrypt(json.dumps(S).encode()))
    if not os.environ.get("GITHUB_ACTIONS"):
        dirty = False
        return
    git("config", "user.name", "bot")
    git("config", "user.email", "bot@users.noreply.github.com")
    git("add", STATE_FILE)
    if git("diff", "--cached", "--quiet").returncode == 0:
        dirty = False
        return
    git("commit", "-m", "state")
    for _ in range(3):
        if git("push").returncode == 0:
            dirty = False
            return
        git("pull", "--rebase")
    print("WARNING: could not push state", flush=True)


def nid():
    S["seq"] += 1
    return S["seq"]


def get_user(uid, name=""):
    return S["users"].setdefault(str(uid), {"name": name, "balance": 0, "state": "", "tmp": ""})


# ---------- telegram ----------
def api(method, **p):
    data = urllib.parse.urlencode(
        {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in p.items()}
    ).encode()
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, data), timeout=int(p.get("timeout", 0)) + 30)
        return json.loads(r.read())
    except Exception as e:  # network / telegram error
        print("api error", method, type(e).__name__, flush=True)
        return {"ok": False, "result": []}


def send(cid, text, kb=None):
    p = {"chat_id": cid, "text": text}
    if kb:
        p["reply_markup"] = {"inline_keyboard": kb}
    return api("sendMessage", **p)


def btn(t, d):
    return {"text": t, "callback_data": d}


def balance_text(uid):
    return "∞ (Infinite)" if uid == OWNER else f"{get_user(uid)['balance']} taka"


def menu(uid, text="Menu:"):
    rows = [[btn("💰 Balance", "bal"), btn("➕ Balance Add", "add")], [btn("🛒 Plan Kharido", "buy")]]
    if uid == OWNER:
        rows.append([btn("🛠 Admin Panel", "adm")])
    send(uid, text, rows)


def admin_menu():
    send(OWNER, "🛠 Admin Panel", [
        [btn("➕ Pass Add", "padd"), btn("📥 Deposits", "deps")],
        [btn("🛒 Orders", "ords"), btn("🔑 Passes", "plist")],
    ])


def give(uid, p):
    send(uid, f"✅ Aapka Pass\nName: {p['name']}\nPass: {p['pass']}")


def show_deposit(d):
    api("sendPhoto", chat_id=OWNER, photo=d["file_id"],
        caption=f"💵 Deposit #{d['id']}\nUser: {d['tg_id']}\nAmount: {d['amount']} taka\nTrxID: {d['trx']}",
        reply_markup={"inline_keyboard": [[btn("✅ Approve", f"da:{d['id']}"), btn("❌ Reject", f"dr:{d['id']}")]]})


def show_order(o):
    send(OWNER, f"🛒 Order #{o['id']}\nUser: {o['tg_id']}\nPlan: {PLANS[o['plan']][0]} ({o['price']} taka)",
         [[btn("✅ Approve (pass chunein)", f"oa:{o['id']}"), btn("❌ Reject + refund", f"or:{o['id']}")]])


def find(lst, i):
    return next((x for x in lst if x["id"] == int(i)), None)


# ---------- handlers ----------
def on_callback(cb):
    uid = cb["from"]["id"]
    d = cb["data"]
    api("answerCallbackQuery", callback_query_id=cb["id"])
    u = get_user(uid, cb["from"].get("first_name", ""))

    if d == "bal":
        return menu(uid, "Aapka balance: " + balance_text(uid))
    if d == "add":
        u["state"] = "amount"
        return send(uid, f"bKash / Nagad par paise bhejein: {PAY}\n\nPhir yahan amount (taka) likh kar bhejein.")
    if d == "buy":
        return send(uid, "Plan chunein:", [[btn(f"{v[0]} - {v[1]} taka", f"plan:{k}")] for k, v in PLANS.items()])
    if d.startswith("plan:"):
        k = d[5:]
        if k not in PLANS:
            return
        price = PLANS[k][1]
        if uid == OWNER:  # owner: infinite balance, no payment
            p = next((x for x in S["passes"] if x["plan"] == k and x["status"] == "inactive"), None)
            if not p:
                return send(uid, "Is plan ka koi ready pass nahi. Admin Panel se Pass Add karein.")
            p["status"] = "sent"
            return give(uid, p)
        if u["balance"] < price:
            return menu(uid, f"Balance kam hai ({u['balance']} taka). Pehle Balance Add karein.")
        u["balance"] -= price
        o = {"id": nid(), "tg_id": uid, "plan": k, "price": price, "status": "pending"}
        S["orders"].append(o)
        send(uid, "Order mil gaya. Admin approve karte hi pass bhej diya jayega ⏳")
        return show_order(o)

    # ---- admin only ----
    if uid != OWNER:
        return
    if d == "adm":
        return admin_menu()
    if d == "padd":
        return send(OWNER, "Kis plan ka pass?", [[btn(v[0], f"pp:{k}")] for k, v in PLANS.items()])
    if d.startswith("pp:"):
        u["state"], u["tmp"] = "p_name", d[3:]
        return send(OWNER, "Pass ka NAME likhein:")
    if d == "deps":
        pend = [x for x in S["deposits"] if x["status"] == "pending"]
        if not pend:
            return send(OWNER, "Koi pending deposit nahi.")
        for x in pend:
            show_deposit(x)
        return
    if d == "ords":
        pend = [x for x in S["orders"] if x["status"] == "pending"]
        if not pend:
            return send(OWNER, "Koi pending order nahi.")
        for x in pend:
            show_order(x)
        return
    if d == "plist":
        if not S["passes"]:
            return send(OWNER, "Koi pass save nahi hai.")
        lines = [f"#{p['id']} {p['name']} | {PLANS[p['plan']][0]} | {p['status']}" for p in S["passes"][-50:]]
        return send(OWNER, "\n".join(lines))
    if d.startswith("da:") or d.startswith("dr:"):
        x = find(S["deposits"], d[3:])
        if not x or x["status"] != "pending":
            return send(OWNER, "Ye deposit pehle hi handle ho chuka.")
        if d[1] == "a":
            get_user(x["tg_id"])["balance"] += x["amount"]
            x["status"] = "ok"
            send(x["tg_id"], f"✅ {x['amount']} taka balance add ho gaya.")
            return send(OWNER, f"Deposit #{x['id']} approve ✅")
        x["status"] = "no"
        send(x["tg_id"], "❌ Aapka payment reject hua.")
        return send(OWNER, f"Deposit #{x['id']} reject ❌")
    if d.startswith("oa:"):
        o = find(S["orders"], d[3:])
        if not o or o["status"] != "pending":
            return send(OWNER, "Ye order pehle hi handle ho chuka.")
        ps = [p for p in S["passes"] if p["plan"] == o["plan"] and p["status"] == "inactive"]
        if not ps:
            return send(OWNER, f"{PLANS[o['plan']][0]} ka koi inactive pass nahi. Pehle Pass Add karein.")
        return send(OWNER, "Kaunsa pass activate karke bhejna hai?",
                    [[btn(f"{p['name']}", f"oc:{o['id']}:{p['id']}")] for p in ps[:20]])
    if d.startswith("oc:"):
        _, oid, pid = d.split(":")
        o, p = find(S["orders"], oid), find(S["passes"], pid)
        if not o or o["status"] != "pending" or not p or p["status"] != "inactive":
            return send(OWNER, "Ye order/pass ab available nahi.")
        p["status"], p["order_id"], o["status"] = "sent", o["id"], "done"
        give(o["tg_id"], p)
        return send(OWNER, f"Order #{o['id']} done ✅ pass user ko bhej diya.")
    if d.startswith("or:"):
        o = find(S["orders"], d[3:])
        if not o or o["status"] != "pending":
            return send(OWNER, "Ye order pehle hi handle ho chuka.")
        o["status"] = "no"
        get_user(o["tg_id"])["balance"] += o["price"]
        send(o["tg_id"], "❌ Order reject hua, balance wapas kar diya.")
        return send(OWNER, f"Order #{o['id']} reject, refund ho gaya.")


def on_message(m):
    uid = m["from"]["id"]
    u = get_user(uid, m["from"].get("first_name", ""))
    t = (m.get("text") or "").strip()

    if t == "/start":
        u["state"] = ""
        return menu(uid, "Welcome! Balance: " + balance_text(uid))
    if t == "/admin" and uid == OWNER:
        return admin_menu()

    st = u["state"]
    if st == "amount" and t.isdigit() and int(t) > 0:
        u["state"], u["tmp"] = "trx", t
        return send(uid, "Ab Transaction ID (TrxID) bhejein.")
    if st == "trx" and t:
        u["state"], u["tmp"] = "shot", u["tmp"] + "|" + t
        return send(uid, "Ab payment ka screenshot bhejein.")
    if st == "shot" and m.get("photo"):
        amt, trx = u["tmp"].split("|", 1)
        d = {"id": nid(), "tg_id": uid, "amount": int(amt), "trx": trx,
             "file_id": m["photo"][-1]["file_id"], "status": "pending"}
        S["deposits"].append(d)
        u["state"], u["tmp"] = "", ""
        send(uid, "✅ Payment proof mil gaya. Admin approve karega to balance add ho jayega.")
        return show_deposit(d)
    if uid == OWNER and st == "p_name" and t:
        u["state"], u["tmp"] = "p_pass", u["tmp"] + "|" + t
        return send(OWNER, "Ab PASS (password) likhein:")
    if uid == OWNER and st == "p_pass" and t:
        plan, name = u["tmp"].split("|", 1)
        S["passes"].append({"id": nid(), "name": name, "pass": t, "plan": plan, "status": "inactive"})
        u["state"], u["tmp"] = "", ""
        return send(OWNER, f"✅ Pass save hua (inactive): {name} | {PLANS[plan][0]}")
    menu(uid)


def handle(upd):
    if "callback_query" in upd:
        on_callback(upd["callback_query"])
    elif "message" in upd:
        on_message(upd["message"])


# ---------- main loop ----------
def on_term(*_):
    global stop
    stop = True


def main():
    global S, fernet, dirty
    if not TOKEN or not KEY:
        sys.exit("BOT_TOKEN / STATE_KEY missing")
    fernet = Fernet(KEY.encode())
    S = load_state()
    signal.signal(signal.SIGTERM, on_term)
    api("deleteWebhook")
    end = time.time() + RUN_SECONDS
    last = time.time()
    print("bot started", flush=True)
    while time.time() < end and not stop:
        r = api("getUpdates", offset=S["offset"], timeout=30, allowed_updates=["message", "callback_query"])
        for upd in r.get("result", []):
            S["offset"] = upd["update_id"] + 1
            dirty = True
            try:
                handle(upd)
            except Exception:
                traceback.print_exc()
        if dirty and time.time() - last >= PUSH_EVERY:
            push()
            last = time.time()
        if not r.get("ok"):
            time.sleep(3)
    push()
    print("bot finished", flush=True)


if __name__ == "__main__":
    main()
