# REZORA - Hotel booking with AI price prediction

## Run
```
python -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
copy .env.example .env
python app.py
```
Open http://127.0.0.1:5000 (or double-click `run_rezora.bat`).

## Logins
- **Customer:** enter a Gmail, get a 6-digit OTP, verify. New emails get an account (name asked once).
- **Admin:** Admin tab, enter an email address and verify the 6-digit OTP. On a fresh install, the first email address successfully verified in the Admin tab becomes the administrator. After that, only that approved admin email can sign in; customers cannot self-promote to admin. No fixed admin username or password is used.
- The OTP is emailed to the customer or administrator (it is never shown on screen). Set `MAIL_USER` and `MAIL_APP_PASSWORD` (a Google App Password) in `.env` first.

## AI price prediction (main module)
- Data: `data/StayRate_AI_Training_Dataset.csv` (12,880 rates, 1,623 hotels, 42 cities).
- Model: Random Forest on city, star rating, amenities, capacity, airport distance and hotel name/description. Saved in `model/`; it re-trains automatically if it cannot be loaded. `python pricing.py` re-trains by hand.
- Accuracy on hotels never seen in training: median error about 29%, 43% of predictions within 25% of the real rate. It is a guide, not a guarantee.
- Admin > AI price prediction: model metrics, what drives price, price simulator, per-hotel recommendations with Apply / Apply all, retrain, dynamic pricing switch.
- Dynamic pricing: nightly prices include demand factors measured in the dataset (New Year's Eve about +10%, Christmas +1%, weekends none). The dataset has only 8 dates, so other seasons are not modelled.
- New hotels added without a price get the AI price automatically.

## Customer features
Search/filter 166 hotels, 14-day price outlook, date-based availability, offer codes, card (demo) / UPI QR / optional Razorpay payment, booking history, cancel.

## Admin features
Overview, add/edit/hide hotels and rooms, offers, bookings (approve UPI payments, mark refunds), UPI ID / QR settings.

## Setup notes
- **Login video:** put your mp4 at `static/video/hotel.mp4`. Otherwise an online clip, then a hotel photo, is used.
- **UPI:** Admin > Payments & UPI. UPI ID alone = auto QR with exact amount; or upload your own QR image.
- **Cards:** demo checkout only (nothing is charged, only last 4 digits stored). Add Razorpay keys for real charges.
- Hotels are seeded from the dataset's hotel profiles and are illustrative, not live inventory. Photos come from picsum.photos (internet needed).

## If the network blocks Gmail (college Wi-Fi etc.)
SMTP ports 587/465 are often blocked. Use the HTTPS relay: follow the 4 steps at the top of `email_relay.gs` (Google Apps Script, free, sends from your Gmail), then set `MAIL_WEBHOOK_URL` and `MAIL_WEBHOOK_SECRET` in `.env` and restart. Run `python check_email.py` to test.
