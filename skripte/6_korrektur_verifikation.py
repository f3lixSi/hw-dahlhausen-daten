#!/usr/bin/env python3
# ============================================================================
# Fehlerfortschreibung + Trefferpruefung fuer die Korrelationsvorhersage.
# Laeuft NACH 5_export_web.R (lokal oder im GitHub-Workflow) und ergaenzt live.json.
# Nur Python-Standardbibliothek (keine Zusatzpakete). Faellt dieser Schritt aus,
# bleibt die unkorrigierte live.json aus dem R-Export unveraendert stehen.
#
# Fehlerfortschreibung: zur Zeit t ist der Fehler der +3-h-Vorhersage von t-3h bekannt:
#   e3 = Q_beob(t) - Vorhersage_3h(t-3h)
# Er wird auf die neuen Vorhersagen angerechnet:  Q_korr(L) = Q_roh(L) + beta_L * e3,
# begrenzt auf +-kappung_rel * Q_roh. beta aus korr_fehler.csv (1_kalibrierung.R),
# historisch geprueft 2019-2024 ab MQ: Fehler -28 % (+3 h), -20 % (+6 h), -11 % (+12 h).
#
# SEIT 2027-01-02: Vorhersage mit Modell V1 ("mit Trend", modelle/korr_model_v1.json, erzeugt mit
#   06_Code/1b_kalibrierung_v1.py): zusaetzlich die 3-h-Aenderung von Hattingen, Witten, Wetter, Hohenlimburg.
#   Keine Fehlerfortschreibung mehr noetig (historisch beta ~ 0), Band je Abflussklasse UND Zustand
#   ("steigt" = Hattingen +5 cm in 3 h). Fehlen V1-Datei oder Werte von vor 3 h -> Rueckfall auf V0 + Korrektur.
#   Zeitstempel: Der Ruhrverband liefert seit ~23.11.2026 auch :15/:30 -> alle Rueckgriffe "vor 3 h" und
#   "Ziel in L h" suchen den naechsten Wert innerhalb +-30 min (vorher exakt -> Korrektur lief nur zu 41 %).
# Pfade wie im Export per Umgebungsvariablen (HW_LOG_DIR, HW_MODEL_DIR, HW_RATING, HW_OUT).
# ============================================================================
import csv, json, os, sys
from datetime import datetime, timedelta

LOG = os.path.join(os.environ.get("HW_LOG_DIR", "07_Live"), "live_log.csv")
MODEL_DIR = os.environ.get("HW_MODEL_DIR", "06_Code")
RATING = os.environ.get("HW_RATING", "03_Results/rating_Hattingen_pre_post.csv")
OUT = os.environ.get("HW_OUT", "09_Website/data/live.json")
Q_MIN_WARN = 70.0
LEADS = (3, 6, 12)
VERIF_TAGE = 30
# Tendenz der Oberlaufpegel (seit 2026-10-12): Mittel der letzten FENSTER Stunden gegen dasselbe Mittel 3 h davor;
# "steigt"/"faellt" erst ab max(15 % des Niveaus, 1,5 x pegeltypisches Rauschen). Herdecke: 12-h-Fenster wegen
# 12/24-h-Rhythmus (Pumpspeicher Koepchenwerk); Witten/Froendenberg 6 h. Geprueft am Live-Log 02.-12.10.2026 inkl. Welle 08.10.
OBERLAUF = ["Meschede", "Froendenberg", "Hohenlimburg", "Herdecke", "Wetter", "Witten"]
FENSTER = {"Herdecke": 12, "Witten": 6, "Froendenberg": 6}   # vorlaeufig, an Live-Daten 02.-12.10. abgestimmt
TREND_REL, TREND_RAUSCH, TREND_ABSTAND = 0.15, 1.5, 3


def zahl(x):
    try:
        v = float(x)
        return v if v == v else None          # NaN -> None
    except (TypeError, ValueError):
        return None


def lies_csv(pfad):
    with open(pfad, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


# --- Abflusskurve Q -> W (Post-2021), linear, an den Raendern konstant ---
rk = [(zahl(r["Q_center"]), zahl(r["W_post"])) for r in lies_csv(RATING)]
rk = sorted((q, w) for q, w in rk if q is not None and w is not None)


def q_zu_w(q):
    if q is None:
        return None
    if q <= rk[0][0]:
        return rk[0][1]
    for (q0, w0), (q1, w1) in zip(rk, rk[1:]):
        if q <= q1:
            return w0 + (w1 - w0) * (q - q0) / (q1 - q0)
    return rk[-1][1]


# --- Band (korr_band.csv) und Korrekturfaktoren (korr_fehler.csv) ---
band = lies_csv(os.path.join(MODEL_DIR, "korr_band.csv"))


def band_fak(q, lead):
    if q is None:
        return None, None
    for b in band:
        if int(float(b["lead"])) != lead:
            continue
        von = zahl(b["q_von"]); bis = zahl(b["q_bis"])
        if q >= von and (bis is None or q < bis):
            return zahl(b["f_lo"]), zahl(b["f_hi"])
    return None, None


kf = {int(float(r["lead"])): (zahl(r["beta"]), zahl(r.get("kappung_rel")) or 0.2)
      for r in lies_csv(os.path.join(MODEL_DIR, "korr_fehler.csv"))}


def korrektur(q, lead, e):
    if q is None or e is None or lead not in kf or kf[lead][0] is None:
        return 0.0
    beta, kapp = kf[lead]
    lim = kapp * abs(q)
    return max(-lim, min(lim, beta * e))


# --- Modell V1 (mit Trend) ---
V1 = None
try:
    with open(os.path.join(MODEL_DIR, "korr_model_v1.json"), encoding="utf-8") as f:
        V1 = json.load(f)
except (OSError, ValueError) as e:
    print("Hinweis: V1 nicht geladen (" + str(e) + ") -> V0 + Korrektur")
TREND_PEGEL = ["Hattingen", "Witten", "Wetter", "Hohenlimburg"]
TOL = timedelta(minutes=30)


def band_v1(q, lead, zustand):
    """Band-Faktoren V1 je Klasse und Zustand; fehlt die Klasse im Zustand 'steigt' (zu wenig Faelle),
    gilt die naechstniedrigere 'steigt'-Klasse (breiter), zuletzt 'sonst'."""
    if q is None or V1 is None:
        return None, None
    kand = [b for b in V1["band"] if b["lead"] == lead]
    def klasse_von(z):
        passt = [b for b in kand if b["zustand"] == z and q >= b["q_von"] and (b["q_bis"] is None or q < b["q_bis"])]
        if passt:
            return passt[0]
        tiefer = [b for b in kand if b["zustand"] == z and b["q_von"] <= q]
        return max(tiefer, key=lambda b: b["q_von"]) if tiefer else None
    b = klasse_von(zustand) or klasse_von("sonst")
    return (b["f_lo"], b["f_hi"]) if b else (None, None)


# --- Log einlesen (Zeitstempel MEZ; stuendlich, seit ~23.11.2026 auch :15/:30) ---
zeilen = []
for r in lies_csv(LOG):
    try:
        t = datetime.strptime(r["rv_time"], "%Y-%m-%d %H:%M:%S")
    except (KeyError, ValueError):
        continue
    zeilen.append(dict(t=t, Q=zahl(r.get("Hattingen")), W=zahl(r.get("Hattingen_W")),
                       p={L: zahl(r.get(f"pred_Q_{L}h")) for L in LEADS},
                       ober={g: zahl(r.get(g)) for g in OBERLAUF}))
zeilen.sort(key=lambda z: z["t"])
nach_t = {z["t"]: z for z in zeilen}
zeiten = [z["t"] for z in zeilen]

if not zeilen:
    sys.exit("Log leer - nichts zu tun.")

import bisect
def bei(t):
    """Logzeile am naechsten zu t (innerhalb +-30 min), sonst None."""
    z = nach_t.get(t)
    if z:
        return z
    i = bisect.bisect_left(zeiten, t)
    best = None
    for j in (i - 1, i):
        if 0 <= j < len(zeiten) and abs(zeiten[j] - t) <= TOL:
            if best is None or abs(zeiten[j] - t) < abs(best - t):
                best = zeiten[j]
    return nach_t[best] if best else None


def fehler3(t):
    jetzt, vor = nach_t.get(t), bei(t - timedelta(hours=3))
    if not jetzt or not vor or jetzt["Q"] is None or vor["p"][3] is None:
        return None
    return jetzt["Q"] - vor["p"][3]


def v0_korr(z, L):
    roh = z["p"][L]
    return None if roh is None else roh + korrektur(roh, L, fehler3(z["t"]))


def zustand(z):
    vor = bei(z["t"] - timedelta(hours=3))
    if not vor or z["Q"] is None or vor["Q"] is None:
        return "sonst"
    return "steigt" if q_zu_w(z["Q"]) - q_zu_w(vor["Q"]) >= (V1 or {}).get("steigt_def_cm_3h", 5) else "sonst"


def v1_pred(z, L):
    """Vorhersage V1 fuer Logzeile z; None, wenn Werte fehlen (dann Rueckfall V0)."""
    if V1 is None:
        return None
    vor = bei(z["t"] - timedelta(hours=3))
    if not vor:
        return None
    m = V1["leads"][str(L)]
    x = {}
    for g in ["Hattingen"] + OBERLAUF:
        x[g] = z["Q"] if g == "Hattingen" else z["ober"].get(g)
    for g in TREND_PEGEL:
        a = z["Q"] if g == "Hattingen" else z["ober"].get(g)
        b = vor["Q"] if g == "Hattingen" else vor["ober"].get(g)
        x["d3_" + g] = None if a is None or b is None else a - b
    s = m["intercept"]
    for f, c in m["coef"].items():
        if x.get(f) is None:
            return None
        s += c * x[f]
    return max(0.0, s)


def vorhersage(z, L):
    """(Q, Band-Faktoren, Modellname) der aktuell gueltigen Methode."""
    q1 = v1_pred(z, L)
    if q1 is not None:
        # Band = Huelle aus V1-Band (Klasse + Zustand) und bisherigem Band: live trafen die schmaleren V1-Baender
        # beim Anstieg nur 52-76 % (Dez. 2026), die Huelle 79-87 % bei ~7 cm mehr Breite (Pruefung 2027-01-02).
        a1, b1 = band_v1(q1, L, zustand(z)); a0, b0 = band_fak(q1, L)
        if None in (a1, b1): a1, b1 = a0, b0
        if None in (a0, b0): a0, b0 = a1, b1
        ab = (None, None) if a1 is None else (min(a1, a0), max(b1, b0))
        return q1, ab, "V1"
    q0 = v0_korr(z, L)
    return q0, band_fak(q0, L), "V0"


# --- 1) Aktuelle Vorhersage ---
with open(OUT, encoding="utf-8") as f:
    live = json.load(f)
F = live.get("forecast", {})
letzte = zeilen[-1]
e3 = fehler3(letzte["t"])
q_roh = [letzte["p"][L] for L in LEADS]
erg = [vorhersage(letzte, L) for L in LEADS]
q_k = [q for q, _, _ in erg]
lo, hi = [], []
for (q, (a, b), _) in erg:
    lo.append(None if a is None or q is None else max(0.0, q * a))
    hi.append(None if b is None or q is None else q * b)
modelle = sorted(set(m for _, _, m in erg))
zst = zustand(letzte)
if modelle == ["V1"]:
    methode = "Korrelationsmodell mit Trend (V1), 90-%-Band abflussabhaengig" + (", Pegel steigt: Band nach oben breiter" if zst == "steigt" else "")
else:
    methode = "Korrelationsmodell (V0) + Fehlerfortschreibung, 90-%-Band abflussabhaengig (V1 nicht verfuegbar)"
hinweis = F.get("band_hinweis", "")
if any(q is not None and q >= 562 for q in q_k):
    hinweis = "Band ueber MHQ nachweislich zu schmal (Juli 2021 ausserhalb); Scheitel eher hoeher"
F.update(Q_roh=q_roh, W_roh=[q_zu_w(q) for q in q_roh],
         korrektur=[None if (q is None or r is None) else q - r for q, r in zip(q_k, q_roh)], fehler3=e3,
         Q=q_k, Q_lo=lo, Q_hi=hi, W=[q_zu_w(q) for q in q_k],
         W_lo=[q_zu_w(q) for q in lo], W_hi=[q_zu_w(q) for q in hi],
         modell="+".join(modelle), zustand=zst, band_hinweis=hinweis, methode=methode)
live["forecast"] = F

# --- 2) Trefferpruefung der letzten Tage: alt (V0 + Korrektur) gegen neu (V1) ---
grenze = letzte["t"] - timedelta(days=VERIF_TAGE)
verif = []
for L in LEADS:
    paare = {"alle": [], "ab_MQ": []}
    for z in zeilen:
        if z["t"] < grenze or z["p"][L] is None:
            continue
        ziel = bei(z["t"] + timedelta(hours=L))
        if not ziel or ziel["Q"] is None or ziel["t"] > letzte["t"]:
            continue
        alt = v0_korr(z, L)
        neu, (a, b), _ = vorhersage(z, L)
        if alt is None or neu is None:
            continue
        drin = None if a is None else (neu * a <= ziel["Q"] <= neu * b)
        eintrag = (alt, neu, ziel["Q"], ziel["W"], drin)
        paare["alle"].append(eintrag)
        if z["Q"] is not None and z["Q"] >= Q_MIN_WARN:
            paare["ab_MQ"].append(eintrag)
    for bereich, p in paare.items():
        n = len(p)
        if n == 0:
            verif.append(dict(lead=L, bereich=bereich, n=0)); continue
        def mittel(xs):
            xs = [x for x in xs if x is not None]
            return sum(xs) / len(xs) if xs else None
        cm = lambda q, w: None if w is None else abs(q_zu_w(q) - w)
        treffer = [d for *_, d in p if d is not None]
        verif.append(dict(
            lead=L, bereich=bereich, n=n,
            # Schluessel wie bisher (Website): "roh" = altes Modell V0 + Korrektur, "korr" = neues Modell V1
            mae_roh_q=mittel([abs(r - o) for r, k, o, w, d in p]),
            mae_korr_q=mittel([abs(k - o) for r, k, o, w, d in p]),
            mae_roh_cm=mittel([cm(r, w) for r, k, o, w, d in p]),
            mae_korr_cm=mittel([cm(k, w) for r, k, o, w, d in p]),
            bias_korr_cm=mittel([None if w is None else q_zu_w(k) - w for r, k, o, w, d in p]),
            band_treffer_pct=(100.0 * sum(treffer) / len(treffer)) if treffer else None))
live["verifikation"] = dict(tage=VERIF_TAGE, stand=letzte["t"].strftime("%Y-%m-%dT%H:%M:%S+01:00"),
                            vergleich="alt = V0 + Fehlerfortschreibung, neu = V1 mit Trend", zeilen=verif)

# --- 3) Geglaettete Tendenz der Oberlaufpegel ---
def stundenreihe(g):
    """Stundenwerte (Mittel, falls mehrere Zeilen in derselben Stunde)."""
    acc = {}
    for z in zeilen:
        v = z["ober"].get(g)
        if v is None: continue
        h = z["t"].replace(minute=0, second=0)
        acc.setdefault(h, []).append(v)
    return {h: sum(v) / len(v) for h, v in acc.items()}

def fenstermittel(reihe, t_end, w):
    vals = [reihe[t_end - timedelta(hours=i)] for i in range(w) if (t_end - timedelta(hours=i)) in reihe]
    return sum(vals) / len(vals) if len(vals) >= max(2, w - 1) else None

def median(xs):
    xs = sorted(xs); n = len(xs)
    return None if n == 0 else (xs[n // 2] if n % 2 else 0.5 * (xs[n // 2 - 1] + xs[n // 2]))

t_end = letzte["t"].replace(minute=0, second=0)
tendenzen = {}
for g in OBERLAUF:
    reihe = stundenreihe(g); w = FENSTER.get(g, 3)
    jetzt = fenstermittel(reihe, t_end, w); vor = fenstermittel(reihe, t_end - timedelta(hours=TREND_ABSTAND), w)
    if jetzt is None or vor is None:
        tendenzen[g] = dict(tendenz=None, trend_q=None, fenster_h=w); continue
    # Rauschen: robuste Streuung der stuendlichen Aenderung der Fenstermittel in den letzten 48 h
    ms = [fenstermittel(reihe, t_end - timedelta(hours=i), w) for i in range(0, 49)]
    diffs = [abs(a - b) for a, b in zip(ms, ms[1:]) if a is not None and b is not None]
    rausch = (median(diffs) or 0.0) * 1.4826 if len(diffs) >= 12 else 0.0
    schwelle = max(TREND_REL * abs(jetzt), TREND_RAUSCH * rausch)
    delta = jetzt - vor
    tendenzen[g] = dict(tendenz="steigt" if delta > schwelle else "faellt" if delta < -schwelle else "gleich",
                        trend_q=delta, fenster_h=w, schwelle_q=schwelle)
for u in live.get("upstream", []):
    if u.get("key") in tendenzen:
        u.update(tendenzen[u["key"]])

with open(OUT, "w", encoding="utf-8") as f:
    json.dump(live, f, ensure_ascii=False, separators=(",", ":"))
print("Tendenzen: " + ", ".join(f"{g}={v['tendenz']}" for g, v in tendenzen.items()))
print(f"Vorhersage {'+'.join(modelle)} (Zustand {zst}): {[None if q is None else round(q, 1) for q in q_k]} m3/s | Trefferpruefung: "
      + ", ".join(f"+{v['lead']}h/{v['bereich']} n={v['n']}" for v in verif))
