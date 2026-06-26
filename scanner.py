import sqlite3
import time
import re
import os
import requests
import anthropic
from datetime import datetime
from playwright.sync_api import sync_playwright
from dotenv import load_dotenv

load_dotenv()

# ============================================================
# KONFIGURASJON — settes i .env filen
# ============================================================

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID   = int(os.getenv("TELEGRAM_CHAT_ID"))
CLAUDE_API_KEY     = os.getenv("CLAUDE_API_KEY")

# Geografisk filter — legg til i URL-søk
OMRÅDE = "Rogaland"  # Sett til None for hele Norge

# Prisfilter per kategori
PRIS_FILTER = {
    "Bil":              {"min": 10000,  "max": 500000},
    "Varebil":          {"min": 10000,  "max": 400000},
    "MC":               {"min": 3000,   "max": 150000},
    "Scooter":          {"min": 1000,   "max": 40000},
    "ATV":              {"min": 5000,   "max": 150000},
    "Båt":              {"min": 5000,   "max": 500000},
    "Landbruksverktøy": {"min": 5000,   "max": 500000},
    "Anleggsmaskiner":  {"min": 10000,  "max": 1000000},
    "El-verktøy":       {"min": 200,    "max": 30000},
    "Verktøy":          {"min": 200,    "max": 50000},
    "El-håndverktøy":   {"min": 200,    "max": 30000},
    "Måleutstyr":       {"min": 200,    "max": 20000},
    "Elektronikk":      {"min": 500,    "max": 50000},
}

KATEGORIER = [
    {"navn": "Bil",              "url": "https://www.finn.no/car/used/search.html?sales_form=1&sort=PUBLISHED_DESC&location=20061"},
    {"navn": "Varebil",          "url": "https://www.finn.no/mobility/search/car?registration_class=2&location=20061"},
    {"navn": "MC",               "url": "https://www.finn.no/mobility/search/mc?location=20061"},
    {"navn": "Scooter",          "url": "https://www.finn.no/mobility/search/mc/scooter?location=20061"},
    {"navn": "ATV",              "url": "https://www.finn.no/mobility/search/mc/atv?location=20061"},
    {"navn": "Båt",              "url": "https://www.finn.no/mobility/search/boat?sales_form=120&sales_form=121&location=20061"},
    {"navn": "Landbruksverktøy", "url": "https://www.finn.no/mobility/search/b2b/agriculturetools?location=20061"},
    {"navn": "Anleggsmaskiner",  "url": "https://www.finn.no/mobility/search/b2b/construction?location=20061"},
    {"navn": "El-verktøy",       "url": "https://www.finn.no/recommerce/forsale/search?sub_category=1.90.80&location=20061"},
    {"navn": "Verktøy",          "url": "https://www.finn.no/recommerce/forsale/search?category=0.91&location=20061"},
    {"navn": "El-håndverktøy",   "url": "https://www.finn.no/recommerce/forsale/search?product_category=2.91.3102.369&product_category=2.91.3102.370&location=20061"},
    {"navn": "Måleutstyr",       "url": "https://www.finn.no/recommerce/forsale/search?product_category=2.91.3111.366&product_category=2.91.3111.365&location=20061"},
    {"navn": "Elektronikk",      "url": "https://www.finn.no/recommerce/forsale/search?category=0.93&location=20061"},
]

# location=20061 = Rogaland. Bytt til location=20006 for Oslo, location=20046 for Hordaland/Bergen

SNIPE_MODUS = False
INTERVALL_SEKUNDER = 600

# ============================================================
# DATABASE
# ============================================================

def init_db():
    conn = sqlite3.connect("finn_scanner.db")
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS annonser (
            finn_kode    TEXT PRIMARY KEY,
            tittel       TEXT,
            pris         INTEGER,
            kategori     TEXT,
            url          TEXT,
            funnet       TEXT,
            varslet      INTEGER DEFAULT 0,
            ai_vurdering TEXT
        )
    """)
    try:
        c.execute("ALTER TABLE annonser ADD COLUMN ai_vurdering TEXT")
    except:
        pass
    conn.commit()
    return conn

def lagre_annonse(conn, finn_kode, tittel, pris, kategori, url):
    c = conn.cursor()
    c.execute("""
        INSERT OR IGNORE INTO annonser (finn_kode, tittel, pris, kategori, url, funnet)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (finn_kode, tittel, pris, kategori, url, datetime.now().isoformat()))
    conn.commit()
    return c.rowcount > 0

def er_allerede_behandlet(conn, finn_kode):
    c = conn.cursor()
    c.execute("SELECT varslet FROM annonser WHERE finn_kode = ?", (finn_kode,))
    rad = c.fetchone()
    return rad and rad[0] == 1

def merk_behandlet(conn, finn_kode, ai_vurdering=None):
    c = conn.cursor()
    c.execute("UPDATE annonser SET varslet = 1, ai_vurdering = ? WHERE finn_kode = ?", (ai_vurdering, finn_kode))
    conn.commit()

def pris_ok(pris, kategori):
    f = PRIS_FILTER.get(kategori, {"min": 0, "max": 99999999})
    return f["min"] <= pris <= f["max"]

# ============================================================
# HENT FULL ANNONSE
# ============================================================

def hent_annonse_detaljer(page, url):
    try:
        page.goto(url, wait_until="networkidle", timeout=20000)
        page.wait_for_timeout(1500)
        tekst = ""
        for selector in ["main", "article", "body"]:
            try:
                tekst = page.inner_text(selector)
                if len(tekst) > 200:
                    break
            except:
                continue
        linjer = [l.strip() for l in tekst.split("\n") if l.strip()]
        filtrert = [l for l in linjer if not any(x in l.lower() for x in [
            "logg inn", "cookie", "personvern", "annonsering",
            "favoritt", "del annonse", "rapporter"
        ])]
        return "\n".join(filtrert[:80])
    except:
        return None

# ============================================================
# CLAUDE AI — vurderer markedsverdi direkte
# ============================================================

def analyser_med_claude(annonse, annonse_tekst):
    try:
        client = anthropic.Anthropic(api_key=CLAUDE_API_KEY)

        prompt = f"""Du er en erfaren ekspert på det norske bruktmarkedet og hjelper med å finne objekter som kan kjøpes billig og selges med fortjeneste (flipping).

ANNONSE:
{annonse_tekst if annonse_tekst else f"Tittel: {annonse['tittel']}"}

ANNONSEPRIS: {annonse['pris']:,} kr
KATEGORI: {annonse['kategori']}
OMRÅDE: {OMRÅDE or 'Norge'}

Din oppgave:
1. Estimer hva dette er verdt PÅ MARKEDET I FERDIG STAND basert på type, årsmodell og km
2. Estimer realistisk reparasjonskostnad basert på feil/mangler nevnt i annonsen
3. Regn ut potensiell fortjeneste: markedsverdi - annonsepris - reparasjonskostnad
4. Objekter som trenger reparasjon er ofte de BESTE dealene — ikke et rødt flagg

GRØNNE FLAGG (prioriter disse):
- "Selges som den er", "trenger litt arbeid", "noe rust", "bulk/riper"
- Arveoppgjør, skilsmisse, flytting — selger vil ha det unna fort
- Mekanisk ok men trenger service, dekk, bremser
- Kjent feil med kjent reparasjonskostnad

RØDE FLAGG (ignorer disse):
- Totalvrak, rammesskade, vannskade
- Mangler EU-godkjenning uten kjent årsak
- Km-teller mistenkelig lav uten dokumentasjon
- Selger virker useriøs eller skjuler info

VIKTIG: Skriv alltid fulle kronebeløp — "250 000 kr" ikke "250tk" eller "250k".

Svar med NØYAKTIG ett av disse:
✅ REELL DEAL: Markedsverdi ~[X] kr, rep.kost ~[Y] kr = ~[Z] kr fortjeneste. [1 setning hvorfor]
⚠️ SJEKK NÆRMERE: Mulig ~[X] kr fortjeneste men [1 setning usikkerhet]
❌ IGNORER: [1 setning konkret rødt flagg]"""

        svar = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=200,
            messages=[{"role": "user", "content": prompt}]
        )
        return svar.content[0].text.strip()
    except Exception as e:
        print(f"  [CLAUDE FEIL] {e}")
        return None

# ============================================================
# TELEGRAM
# ============================================================

def send_telegram(melding):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        r = requests.post(url, json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": melding,
            "parse_mode": "HTML",
        }, timeout=10)
        return r.status_code == 200
    except Exception as e:
        print(f"  [TELEGRAM FEIL] {e}")
        return False

def lag_varsel_melding(annonse, ai_vurdering):
    snipe = "⚡ NY — " if SNIPE_MODUS else ""
    return (
        f"🔥 {snipe}<b>{annonse['kategori']} — {OMRÅDE or 'Norge'}</b>\n\n"
        f"📌 {annonse['tittel']}\n"
        f"💰 Pris: <b>{annonse['pris']:,} kr</b>\n\n"
        f"🤖 {ai_vurdering}\n\n"
        f"🔗 {annonse['url']}"
    )

# ============================================================
# SCRAPER
# ============================================================

def trekk_ut_pris(tekst):
    match = re.search(r'(\d[\d\s\xa0]{1,9})\s*kr', tekst)
    if match:
        siffer = re.sub(r'[^\d]', '', match.group(1))
        if siffer and 3 <= len(siffer) <= 8:
            pris = int(siffer)
            if 500 <= pris <= 10000000:
                return pris
    return 0

def scrape_og_analyser(kategorier, conn):
    totalt_nye = 0
    totalt_deals = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
        page = context.new_page()

        for kat in kategorier:
            try:
                print(f"  Henter {kat['navn']}...")
                page.goto(kat["url"], wait_until="networkidle", timeout=30000)
                page.wait_for_timeout(2000)

                artikler = page.query_selector_all("article")
                annonser = []

                for art in artikler:
                    try:
                        html = art.inner_html()
                        tekst = art.inner_text()

                        kode_match = re.search(r'/item/(\d+)', html)
                        if not kode_match:
                            continue
                        finn_kode = kode_match.group(1)

                        if er_allerede_behandlet(conn, finn_kode):
                            continue

                        url_match = re.search(r'href="(https://www\.finn\.no/[^"]+/item/\d+)"', html)
                        item_url = url_match.group(1) if url_match else f"https://www.finn.no/item/{finn_kode}"

                        tittel_el = art.query_selector("h2")
                        tittel = tittel_el.inner_text().strip() if tittel_el else "Ukjent"
                        pris = trekk_ut_pris(tekst)

                        er_auksjon = any(x in item_url.lower() for x in ["auksjon", "auction"]) or any(x in tekst.lower() for x in ["auksjon", "budgivning", "bud avsluttes", "høyeste bud"])
                        if finn_kode and pris > 0 and pris_ok(pris, kat["navn"]) and not er_auksjon:
                            annonser.append({
                                "finn_kode": finn_kode,
                                "tittel": tittel,
                                "pris": pris,
                                "kategori": kat["navn"],
                                "url": item_url,
                            })
                    except Exception:
                        continue

                print(f"  {kat['navn']}: {len(annonser)} nye innenfor prisfilter")

                # Lagre og analyser
                for a in annonser:
                    lagre_annonse(conn, a["finn_kode"], a["tittel"], a["pris"], a["kategori"], a["url"])
                    totalt_nye += 1

                    # Åpne annonsen og analyser
                    print(f"    📖 {a['tittel']} — {a['pris']:,} kr")
                    annonse_tekst = hent_annonse_detaljer(page, a["url"])
                    ai_vurdering = analyser_med_claude(a, annonse_tekst)

                    if not ai_vurdering:
                        merk_behandlet(conn, a["finn_kode"])
                        continue

                    if ai_vurdering.startswith("❌"):
                        print(f"    ❌ Ignorert")
                        merk_behandlet(conn, a["finn_kode"], ai_vurdering)
                        continue

                    melding = lag_varsel_melding(a, ai_vurdering)
                    if send_telegram(melding):
                        merk_behandlet(conn, a["finn_kode"], ai_vurdering)
                        totalt_deals += 1
                        status = "✅" if "REELL" in ai_vurdering else "⚠️"
                        print(f"    {status} VARSLET!")

                    time.sleep(1)

            except Exception as e:
                print(f"  [FEIL] {kat['navn']}: {e}")
            time.sleep(2)

        browser.close()

    return totalt_nye, totalt_deals

# ============================================================
# HOVEDLOOP
# ============================================================

def scan_runde(conn, er_forste=False):
    modus = "⚡ SNIPE" if SNIPE_MODUS else "🔍 SCAN"
    print(f"\n[{datetime.now().strftime('%H:%M:%S')}] {modus} — {OMRÅDE or 'Norge'}")
    totalt_nye, totalt_deals = scrape_og_analyser(KATEGORIER, conn)
    print(f"  Ferdig — {totalt_nye} analysert, {totalt_deals} deals varslet")

    if er_forste:
        send_telegram(
            f"✅ <b>FinnScanner er live!</b>\n\n"
            f"📍 Område: {OMRÅDE or 'Hele Norge'}\n"
            f"📂 Kategorier: {len(KATEGORIER)}\n"
            f"🤖 Claude AI vurderer markedsverdi direkte\n"
            f"⏱ Sjekker hvert {INTERVALL_SEKUNDER // 60} min\n\n"
            f"Kun ✅ og ⚠️ deals sendes hit. 🔥"
        )

def main():
    print(f"=== FINN DEAL SCANNER ===")
    print(f"Område: {OMRÅDE or 'Hele Norge'}")
    print(f"Kategorier: {len(KATEGORIER)}")
    print(f"Modus: {'SNIPE' if SNIPE_MODUS else 'Full scan'}\n")

    conn = init_db()
    forste = True

    while True:
        try:
            scan_runde(conn, er_forste=forste)
            forste = False
        except KeyboardInterrupt:
            print("\nStopper.")
            break
        except Exception as e:
            print(f"[FEIL] {e}")

        print(f"\nVenter {INTERVALL_SEKUNDER // 60} min...")
        time.sleep(INTERVALL_SEKUNDER)

if __name__ == "__main__":
    main()
