"""Run:  python check_email.py   - tests your Gmail settings step by step and tells you what is wrong."""
import os, smtplib, socket, ssl
from dotenv import load_dotenv
from pathlib import Path
env = Path(__file__).resolve().parent / ".env"
print(".env file:", env, "(found)" if env.exists() else "(NOT FOUND - copy .env.example to .env here)")
load_dotenv(env, override=True)
host = os.getenv("MAIL_HOST", "smtp.gmail.com"); user = os.getenv("MAIL_USER", "").strip().strip('"\''); pw = os.getenv("MAIL_APP_PASSWORD", "").strip().strip('"\'').replace(" ", "")
url = os.getenv("MAIL_WEBHOOK_URL", "").strip(); secret = os.getenv("MAIL_WEBHOOK_SECRET", "").strip()
if url.startswith("https://") and secret:
    import json, urllib.request
    to = input("Send a test email to which address? ").strip()
    body = json.dumps({"secret": secret, "to": to, "subject": "REZORA relay test", "text": "The relay works.", "html": "<b>The relay works.</b>"}).encode()
    try:
        raw = urllib.request.urlopen(urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}), timeout=30).read().decode()
        print("Relay answered:", raw[:200]); raise SystemExit("Check the inbox of " + to + (" (and Spam)." if '"ok":true' in raw.replace(" ", "") else ". The relay reported a problem above."))
    except SystemExit: raise
    except Exception as e: raise SystemExit(f"X  Could not reach the relay: {type(e).__name__}: {e}")
print(f"MAIL_USER = {user!r}   password length = {len(pw)} (a Google App Password has 16 characters)")
if "yourgmail" in user or not user or not pw or "your-16" in pw:
    raise SystemExit("X  .env still has placeholder values. Put your real Gmail and App Password in .env first.")
try:
    print("1. DNS ->", socket.gethostbyname(host))
except Exception as e:
    raise SystemExit(f"X  Cannot resolve {host}: {e}\n   -> This computer has no internet/DNS.")
ctx = ssl.create_default_context()
for mode, port in (("starttls", 587), ("ssl", 465)):
    try:
        if mode == "ssl":
            srv = smtplib.SMTP_SSL(host, port, timeout=15, context=ctx)
        else:
            srv = smtplib.SMTP(host, port, timeout=15); srv.starttls(context=ctx)
        print(f"2. Connected on port {port} ({mode}) OK")
        srv.login(user, pw); print("3. Login OK")
        srv.sendmail(user, [user], f"Subject: REZORA test\n\nEmail sending works.")
        srv.quit(); print(f"4. Test email sent to {user}. Check your inbox. ALL GOOD.")
        break
    except smtplib.SMTPAuthenticationError:
        raise SystemExit("X  Login rejected. Use a Google App Password (Google Account > Security > 2-Step Verification > App passwords), not your normal password. Make sure MAIL_USER is the same Gmail.")
    except Exception as e:
        print(f"   port {port} failed: {type(e).__name__}: {e}")
else:
    raise SystemExit("X  Both ports failed. Your network (college/office Wi-Fi, VPN or antivirus) is blocking Gmail's mail server.\n   -> Try a mobile hotspot, turn off VPN, or pause the antivirus 'email shield', then run this again.")
