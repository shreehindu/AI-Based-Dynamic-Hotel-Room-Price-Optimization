"""REZORA price-prediction engine (the main module).

Trains a Random Forest on the StayRate dataset and exposes:
  * predict_rent()      - market rate for a hotel profile on a given date
  * multipliers()       - demand factor (weekend / festive / New Year's Eve) learned from the data
  * recommended_base()  - suggested standard-room price for a hotel
The model is trained automatically on first run (a few seconds) and re-trained whenever the saved
file cannot be loaded (for example after a scikit-learn upgrade).
"""
import json, threading
from datetime import date, datetime
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import RandomForestRegressor
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics import mean_absolute_error, r2_score
from sklearn.model_selection import GroupShuffleSplit
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder

BASE = Path(__file__).resolve().parent
CSV = BASE / "data" / "StayRate_AI_Training_Dataset.csv"
MODEL_PATH = BASE / "model" / "rezora_price_model.joblib"
META_PATH = BASE / "model" / "rezora_price_meta.json"

CAT = ["CityName"]
NUM = ["Population", "CityRank", "IsMetroCity", "IsTouristDestination", "StarRating", "Airport",
       "FreeWifi", "FreeBreakfast", "HotelCapacity", "HasSwimmingPool"]
TEXT = "HotelText"  
FEATURES = CAT + [TEXT] + NUM
MULT_MIN, MULT_MAX = 1.00, 1.50  # demand only ever adds a surcharge; the base price already reflects the hotel
REF_DAY = date(2017, 1, 4)  # a plain Wednesday = the "normal day" reference

_lock = threading.Lock()
_state = {"model": None, "meta": None, "cities": None}


def _festive(d): return int((d.month, d.day) in {(12, 24), (12, 25)})
def _nye(d): return int((d.month, d.day) == (12, 31))
def _weekend(d): return int(d.weekday() >= 5)


def load_data():
    df = pd.read_csv(CSV)
    df = df.drop(columns=[c for c in df.columns if c.startswith("Unnamed")], errors="ignore")
    df["Date"] = pd.to_datetime(df["Date"])
    df["IsFestive"] = df["Date"].map(_festive)
    df[TEXT] = df["HotelName"].fillna("") + " " + df["HotelDescription"].fillna("").astype(str)
    return df[df["RoomRent"] > 0].copy()


def city_table():
    if _state["cities"] is None:
        df = load_data()
        _state["cities"] = df.groupby("CityName").agg(
            Population=("Population", "first"), CityRank=("CityRank", "first"),
            IsMetroCity=("IsMetroCity", "first"), IsTouristDestination=("IsTouristDestination", "first"),
            Airport=("Airport", "median"))
    return _state["cities"]


def demand_factors(df):
    """Date effects learned from the data, measured within each hotel (so hotel quality cancels out)."""
    d = df.copy()
    d["dev"] = np.log(d["RoomRent"]) - d.groupby("HotelName")["RoomRent"].transform(lambda x: np.log(x).mean())
    normal = d[(d["IsNewYearEve"] == 0) & (d["IsFestive"] == 0)]
    ref = normal[normal["IsWeekend"] == 0]["dev"].mean()
    f = lambda sub: float(np.exp(sub["dev"].mean() - ref)) if len(sub) else 1.0
    return {"new_year_eve": round(f(d[d["IsNewYearEve"] == 1]), 3), "festive": round(f(d[d["IsFestive"] == 1]), 3),
            "weekend": round(f(normal[normal["IsWeekend"] == 1]), 3)}


def train(verbose=False):
    df = load_data()
    X, y = df[FEATURES], np.log1p(df["RoomRent"])

    def make():
        pre = ColumnTransformer([("city", OneHotEncoder(handle_unknown="ignore"), CAT),
                                 ("txt", TfidfVectorizer(max_features=150, min_df=5, stop_words="english"), TEXT)],
                                remainder="passthrough")
        return Pipeline([("pre", pre), ("rf", RandomForestRegressor(
            n_estimators=140, min_samples_leaf=3, max_features=0.6, n_jobs=-1, random_state=42))])

    # honest evaluation: hold out whole hotels the model has never seen
    tr, te = next(GroupShuffleSplit(n_splits=1, test_size=0.2, random_state=7).split(X, y, groups=df["HotelName"]))
    m = make().fit(X.iloc[tr], y.iloc[tr])
    pred = np.expm1(m.predict(X.iloc[te])); true = df["RoomRent"].iloc[te].values
    ape = np.abs(pred - true) / true
    meta = dict(
        trained_at=datetime.now().strftime("%Y-%m-%d %H:%M"), rows=int(len(df)),
        hotels=int(df["HotelName"].nunique()), cities=int(df["CityName"].nunique()),
        algorithm="Random Forest Regressor (140 trees)", target="log(room rent)", demand=demand_factors(df),
        holdout=dict(r2_log=round(float(r2_score(np.log1p(true), np.log1p(pred))), 3),
                     mae_rupees=int(mean_absolute_error(true, pred)),
                     median_error_pct=round(float(np.median(ape) * 100), 1),
                     within_25pct=round(float((ape <= 0.25).mean() * 100), 1)))
    final = make().fit(X, y)
    names = list(final.named_steps["pre"].get_feature_names_out())
    agg = {}
    for n, v in zip(names, final.named_steps["rf"].feature_importances_):
        key = ("CityName" if n.startswith("city__") else "Hotel name & description" if n.startswith("txt__")
               else n.split("__", 1)[-1])
        agg[key] = agg.get(key, 0) + float(v)
    meta["importance"] = sorted(([k, round(v, 4)] for k, v in agg.items()), key=lambda t: -t[1])
    MODEL_PATH.parent.mkdir(exist_ok=True)
    joblib.dump(final, MODEL_PATH, compress=3)
    META_PATH.write_text(json.dumps(meta, indent=2))
    _state.update(model=final, meta=meta)
    if verbose: print(json.dumps(meta, indent=2))
    return meta


def ensure_model(force=False):
    with _lock:
        if force: return train()
        if _state["model"] is None:
            try:
                _state["model"] = joblib.load(MODEL_PATH)
                _state["meta"] = json.loads(META_PATH.read_text())
            except Exception:
                train()
        return _state["meta"]


def meta():
    ensure_model(); return _state["meta"]


def profile_from_hotel(h):
    """Model inputs for a hotel row. Returns (profile, city_is_in_training_data)."""
    am = (h["amenities"] or "").lower()
    cities = city_table()
    known = h["city"] in cities.index
    if known: c = cities.loc[h["city"]]
    else:
        c = cities.median(numeric_only=True).copy(); c["IsTouristDestination"] = 1; c["IsMetroCity"] = 0
    airport = h["airport_km"] if h["airport_km"] else float(c["Airport"])
    return dict(CityName=h["city"] if known else cities.index[0], Population=float(c["Population"]),
                CityRank=float(c["CityRank"]), IsMetroCity=int(c["IsMetroCity"]),
                IsTouristDestination=int(c["IsTouristDestination"]), StarRating=float(h["stars"]),
                Airport=float(airport), FreeWifi=int("wi-fi" in am or "wifi" in am),
                FreeBreakfast=int("breakfast" in am), HasSwimmingPool=int("pool" in am),
                HotelCapacity=float(h["capacity"] or 30),
                HotelText=f'{h["name"]} {h["description"] or ""}'), known


def predict_many(profile, dates=None):
    ensure_model()
    n = len(list(dates)) if dates is not None else 1
    X = pd.DataFrame([dict(profile)] * n)[FEATURES]
    return np.expm1(_state["model"].predict(X))


def predict_profiles(profiles, d=None):
    """Batch prediction for many hotel profiles on one date (fast: a single model call)."""
    ensure_model()
    X = pd.DataFrame([dict(p) for p in profiles])[FEATURES]
    return [float(v) for v in np.expm1(_state["model"].predict(X))]


def predict_rent(profile, d=None):
    return float(predict_many(profile, [d or REF_DAY])[0])


def multipliers(profile, dates):
    """Demand factor for each date (same for every hotel), from the effects learned in the dataset."""
    dm = meta()["demand"]
    out = []
    for d in dates:
        m = 1.0
        if _nye(d): m = dm["new_year_eve"]
        elif _festive(d): m = dm["festive"]
        elif _weekend(d): m = dm["weekend"]
        out.append(float(min(max(m, MULT_MIN), MULT_MAX)))
    return out


def recommended_base(profile):
    return predict_rent(profile, REF_DAY)


def round_price(v, step=50):
    return int(round(v / step) * step)


if __name__ == "__main__":
    train(verbose=True)
