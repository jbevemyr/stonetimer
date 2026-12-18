#!/usr/bin/env python3
"""Build the printable quick guide (Swedish + English, one A4 page each).

    pip install segno weasyprint
    python3 docs/manual/build.py

Writes manual.html and manual.pdf next to this file. Edit the constants
below if the unit uses another Wi-Fi name, password or address.
"""
import io
from pathlib import Path

import segno

WIFI_SSID = "stonetimer"
WIFI_PASSWORD = "stonetimer"
WEB_URL = "http://192.168.50.1:8080"
DOCS_URL = "https://github.com/jbevemyr/stonetimer"

OUT = Path(__file__).resolve().parent


def qr(data: str) -> str:
    buf = io.BytesIO()
    segno.make(data, error="m").save(
        buf, kind="svg", xmldecl=False, svgns=True, nl=False, border=2, omitsize=True
    )
    return buf.getvalue().decode()


SPECIAL = set('\\;,:"')


def wifi_payload() -> str:
    esc = lambda s: "".join("\\" + c if c in SPECIAL else c for c in s)
    return f"WIFI:T:WPA;S:{esc(WIFI_SSID)};P:{esc(WIFI_PASSWORD)};;"


SVG_STYLE = {
    "ice": 'fill="#f3f6f8" stroke="#111" stroke-width="1.2"',
    "ring": 'fill="none" stroke="#9aa7b0" stroke-width="1.2"',
    "hack": 'fill="#111"',
    "line": 'stroke="#111" stroke-width="1.4"',
    "beam": 'stroke="#d6281e" stroke-width="1.6" stroke-dasharray="5 3"',
    "main": 'fill="#111"',
    "sensor": 'fill="#fff" stroke="#111" stroke-width="1.6"',
    "laser": 'fill="#d6281e"',
    "lbl": 'font-size="11.5" font-weight="bold" text-anchor="middle"',
    "key": 'font-size="10"',
    "note": 'font-size="10.5" text-anchor="middle" fill="#444"',
    "split": 'font-size="11.5" text-anchor="middle" font-weight="bold" fill="#1c5fa8"',
    "arrow": 'stroke="#444" stroke-width="1.4"',
    "arrowhead": 'fill="#444"',
}


def diagram(t: dict) -> str:
    # WeasyPrint does not apply page CSS inside inline SVG, so style inline.
    svg = _diagram(t)
    for name, attrs in SVG_STYLE.items():
        svg = svg.replace(f'class="{name}"', attrs)
    return svg


def _diagram(t: dict) -> str:
    # Sheet seen from above; stones travel left to right.
    # The first sensor sits on the back line, at the back edge of the house.
    house, back, hog1, hog2 = 150, 100, 300, 760
    def unit(x, label, main=False):
        box = (
            f'<rect x="{x-16}" y="12" width="32" height="20" rx="3" class="main"/>'
            if main else
            f'<rect x="{x-9}" y="16" width="18" height="16" rx="3" class="sensor"/>'
        )
        return f'''
        <line x1="{x}" y1="40" x2="{x}" y2="150" class="line"/>
        <line x1="{x}" y1="32" x2="{x}" y2="158" class="beam"/>
        {box}
        <circle cx="{x}" cy="164" r="6" class="laser"/>
        <text x="{x}" y="186" class="lbl">{label}</text>'''
    return f'''
<svg class="diagram" viewBox="0 0 900 192" font-family="Noto Sans, DejaVu Sans, sans-serif" xmlns="http://www.w3.org/2000/svg">
  <rect x="20" y="40" width="860" height="110" class="ice"/>
  <circle cx="{house}" cy="95" r="50" class="ring"/>
  <circle cx="{house}" cy="95" r="32" class="ring"/>
  <circle cx="{house}" cy="95" r="14" class="ring"/>
  <rect x="40" y="89" width="10" height="12" class="hack"/>
  {unit(back, t["d_tee"])}
  {unit(hog1, t["d_hog1"], main=True)}
  {unit(hog2, t["d_hog2"])}
  <line x1="380" y1="95" x2="680" y2="95" class="arrow"/>
  <path d="M680 95 l-14 -7 v14 z" class="arrowhead"/>
  <text x="530" y="85" class="note">{t["d_dir"]}</text>
  <text x="{(back+hog1)//2 + 30}" y="128" class="split">Back-Hog</text>
  <text x="{(hog1+hog2)//2}" y="128" class="split">Hog-Hog</text>
  <g transform="translate(400 0)">
    <rect x="0" y="1" width="22" height="13" rx="3" class="main"/><text x="29" y="12" class="key">{t["k_main"]}</text>
    <rect x="4" y="19" width="14" height="12" rx="3" class="sensor"/><text x="29" y="29" class="key">{t["k_sensor"]}</text>
    <circle cx="197" cy="8" r="6" class="laser"/><text x="211" y="12" class="key">{t["k_laser"]}</text>
    <line x1="189" y1="25" x2="205" y2="25" class="beam"/><text x="211" y="29" class="key">{t["k_beam"]}</text>
  </g>
</svg>'''


SV = dict(
    lang="sv",
    title="Stone Timer",
    sub="Snabbguide – tidtagning av curlingstenar",
    intro="Mäter tiden från backlinjen till närmaste hoglinje (Back-Hog) och mellan hoglinjerna (Hog-Hog). "
          "Tiderna visas på skärmen, läses upp i högtalaren och kan följas i mobilen.",
    d_tee="Backlinje", d_hog1="Hoglinje (nära)", d_hog2="Hoglinje (bortre)", d_dir="Stenens riktning",
    k_main="Huvudenhet med skärm", k_sensor="Sensorenhet", k_laser="Laser", k_beam="Laserstråle",
    h1="1. Ställ upp",
    s1=[
        "Ställ <b>huvudenheten</b> (med skärm) vid närmaste hoglinjen och sensorenheterna vid <b>backlinjen</b> och <b>bortre hoglinjen</b>. Enheterna är märkta.",
        "Ställ en <b>laser</b> mitt emot varje enhet, på andra sidan banan, så att strålen går längs linjen.",
        "Koppla in strömmen. <b>Starta huvudenheten först</b> – den skapar det wifi som sensorerna ansluter till. Vänta ett par minuter.",
        "Rikta lasrarna: tryck på de två prickarna uppe till höger på skärmen (<b>Sensor alignment</b>). Flytta lasern tills alla tre visar <b>Beam OK</b>. Strålen ska gå så lågt att stenen bryter den.",
        "Klart när prickarna är <b>gröna</b>, skärmen visar <b>READY</b> och inga varningar syns.",
    ],
    h2="2. Mobilen (valfritt)",
    s2="Ingen app behövs – tiderna visas på en webbsida. Skanna koderna med mobilens kamera, i tur och ordning.",
    q1="A. Anslut till wifi", q1b=f"Nätverk: <b>{WIFI_SSID}</b><br>Lösenord: <b>{WIFI_PASSWORD}</b>",
    q2="B. Öppna sidan", q2b=f"<b>{WEB_URL.replace('http://','')}</b>",
    s2n="Nätverket har inget internet. Om mobilen frågar: välj att stanna kvar. Laddas inte sidan, stäng av mobildata. "
        "Spara gärna sidan på hemskärmen. Vill du ha tiderna upplästa i hörlurar: ⚙ → <b>Voice on this device</b>.",
    h3="3. Ta tid",
    s3=[
        "Tryck <b>Rearm</b>. När det står <b>READY</b> (grönt) är systemet redo.",
        "Lägg stenen. Mätningen startar när stenen passerar backlinjen (<b>MEASURING</b>).",
        "<b>Back-Hog</b> visas direkt vid hoglinjen, <b>Hog-Hog</b> när stenen passerat bortre hoglinjen. Stannar stenen innan dess avslutas mätningen av sig själv.",
        "Tryck <b>Rearm</b> inför nästa sten, eller slå på <b>Rearm automatically after each stone</b> under ⚙. Skärmen räknar då ner (<b>READY IN</b>).",
    ],
    tips_h="Bra att veta",
    tips=[
        "Allt som bryter en stråle räknas som en sten. Kliv över strålarna och håll borstarna undan när en mätning pågår.",
        "Bara stenar från hacket vid backlinjen mäts. Stenar från andra hållet ger ingen tid.",
        "Tidigare tider finns under <b>History</b>. Ta bort en felaktig tid med ✕, eller alla med <b>Clear</b>.",
        "Röst och volym ställs in under ⚙ (<b>Voice on the timer's speaker</b>, <b>Test voice</b>).",
        "När ni är klara: dra ur strömmen på alla enheter. Tiderna sparas.",
    ],
    h4="Om något krånglar",
    th=("Vad du ser", "Gör så här"),
    tr=[
        ("Röd prick eller <i>”… sensor is offline”</i>", "Sensorenheten har ingen kontakt. Kontrollera strömmen och vänta två minuter. Hjälper det inte: dra ur och sätt i strömmen på den enheten."),
        ("<i>”… beam is blocked”</i>", "Lasern träffar inte sensorn, eller något står i vägen. Tryck på prickarna uppe till höger och rikta om."),
        ("Orange prick eller <i>SYNCING CLOCKS</i>", "Klockorna har inte hunnit synka. Vänta några minuter efter start. Tider med ⚠ är opålitliga."),
        ("Ingen tid, eller bara streck", "Står det READY? Bryter stenen strålen? Kontrollera höjd och riktning på lasern."),
        ("Mätningen startar av sig själv", "Någon gick genom strålen vid backlinjen. Den avbryts efter några sekunder; tryck annars <b>Rearm</b>."),
        ("<i>NO CONNECTION</i> i mobilen", "Kontrollera att mobilen är kvar på wifi <b>" + WIFI_SSID + "</b> och att huvudenheten är igång."),
        ("Ingen röst", "⚙ → kryssa i <b>Voice on the timer's speaker</b>, dra upp volymen och tryck <b>Test voice on speaker</b>."),
        ("Inget hjälper", "Dra ur strömmen på alla tre enheter. Starta huvudenheten, vänta en minut, starta sedan sensorerna."),
    ],
    foot="Fullständig dokumentation, kopplingsscheman och källkod:",
    contact="Kontaktperson i klubben:",
)

EN = dict(
    lang="en",
    title="Stone Timer",
    sub="Quick guide – timing curling stones",
    intro="Measures the time from the back line to the near hog line (Back-Hog) and between the hog lines (Hog-Hog). "
          "Times are shown on the screen, read out on the speaker and can be followed on a phone.",
    d_tee="Back line", d_hog1="Hog line (near)", d_hog2="Hog line (far)", d_dir="Direction of play",
    k_main="Main unit with screen", k_sensor="Sensor unit", k_laser="Laser", k_beam="Laser beam",
    h1="1. Set up",
    s1=[
        "Put the <b>main unit</b> (with the screen) at the near hog line and the sensor units at the <b>back line</b> and the <b>far hog line</b>. The units are labelled.",
        "Put a <b>laser</b> opposite each unit, on the other side of the sheet, so the beam runs along the line.",
        "Connect power. <b>Start the main unit first</b>: it creates the Wi-Fi the sensors connect to. Wait a couple of minutes.",
        "Aim the lasers: tap the two dots at the top right of the screen (<b>Sensor alignment</b>). Move each laser until all three show <b>Beam OK</b>. Keep the beam low enough for a stone to break it.",
        "You are done when the dots are <b>green</b>, the screen says <b>READY</b> and no warnings are shown.",
    ],
    h2="2. Phone (optional)",
    s2="No app is needed: the times are shown on a web page. Scan the codes with the phone camera, in order.",
    q1="A. Join the Wi-Fi", q1b=f"Network: <b>{WIFI_SSID}</b><br>Password: <b>{WIFI_PASSWORD}</b>",
    q2="B. Open the page", q2b=f"<b>{WEB_URL.replace('http://','')}</b>",
    s2n="The network has no internet. If the phone asks, choose to stay connected. If the page does not load, turn off mobile data. "
        "Add the page to the home screen for next time. For times read out in headphones: ⚙ → <b>Voice on this device</b>.",
    h3="3. Time a stone",
    s3=[
        "Tap <b>Rearm</b>. When it says <b>READY</b> (green) the system is waiting for a stone.",
        "Throw. Timing starts when the stone crosses the back line (<b>MEASURING</b>).",
        "<b>Back-Hog</b> appears at the hog line, <b>Hog-Hog</b> when the stone has passed the far hog line. If the stone stops short, the measurement ends by itself.",
        "Tap <b>Rearm</b> before the next stone, or turn on <b>Rearm automatically after each stone</b> under ⚙. The screen then counts down (<b>READY IN</b>).",
    ],
    tips_h="Good to know",
    tips=[
        "Anything that breaks a beam counts as a stone. Step over the beams and keep brooms clear while a measurement is running.",
        "Only stones thrown from the hack by the back line are timed. Stones from the other end give no time.",
        "Earlier times are under <b>History</b>. Remove a bad time with ✕, or all of them with <b>Clear</b>.",
        "Voice and volume are under ⚙ (<b>Voice on the timer's speaker</b>, <b>Test voice</b>).",
        "When you are finished, unplug all the units. The times are saved.",
    ],
    h4="If something is wrong",
    th=("What you see", "What to do"),
    tr=[
        ("Red dot or <i>“… sensor is offline”</i>", "That sensor unit is not connected. Check its power and wait two minutes. If that does not help, unplug it and plug it in again."),
        ("<i>“… beam is blocked”</i>", "The laser is not hitting the sensor, or something is in the way. Tap the dots at the top right and re-aim."),
        ("Orange dot or <i>SYNCING CLOCKS</i>", "The clocks have not synchronised yet. Wait a few minutes after start-up. Times marked ⚠ are unreliable."),
        ("No time, or only dashes", "Does it say READY? Does the stone break the beam? Check the height and aim of the laser."),
        ("Timing starts by itself", "Someone walked through the back line beam. It cancels after a few seconds; otherwise tap <b>Rearm</b>."),
        ("<i>NO CONNECTION</i> on the phone", "Check that the phone is still on the <b>" + WIFI_SSID + "</b> Wi-Fi and that the main unit is running."),
        ("No voice", "⚙ → tick <b>Voice on the timer's speaker</b>, raise the volume and tap <b>Test voice on speaker</b>."),
        ("Nothing helps", "Unplug all three units. Start the main unit, wait a minute, then start the sensors."),
    ],
    foot="Full documentation, wiring diagrams and source code:",
    contact="Club contact:",
)

CSS = """
@page { size: A4; margin: 9mm 12mm 8mm; }
* { box-sizing: border-box; }
body { margin: 0; font-family: "Noto Sans", "DejaVu Sans", "Liberation Sans", sans-serif;
       font-size: 8.4pt; line-height: 1.3; color: #111; }
.page { page-break-after: always; }
.page:last-child { page-break-after: auto; }
header { display: flex; align-items: baseline; gap: 10pt; border-bottom: 2.2pt solid #111; padding-bottom: 3pt; }
h1 { font-size: 21pt; margin: 0; white-space: nowrap; letter-spacing: -0.3pt; }
.sub { font-size: 11pt; color: #444; }
.intro { margin: 5pt 0 2pt; font-size: 9.2pt; }
h2 { font-size: 11.5pt; margin: 0 0 3pt; padding-bottom: 1.5pt; border-bottom: 0.8pt solid #999; }
ol, ul { margin: 0; padding-left: 13pt; }
li { margin-bottom: 2.2pt; }
.cols { display: flex; gap: 14pt; margin-top: 6pt; }
.cols > div { flex: 1 1 0; }
.qrs { display: flex; gap: 8pt; margin: 4pt 0; }
.qr { flex: 1 1 0; border: 0.8pt solid #999; border-radius: 4pt; padding: 4pt; text-align: center; }
.qr svg { width: 24mm; height: 24mm; display: block; margin: 0 auto; }
.qr .cap { font-weight: bold; font-size: 9.2pt; }
.qr .det { font-size: 8pt; }
.small { font-size: 8pt; color: #333; margin: 0; }
.tips { margin-top: 7pt; }
table { width: 100%; border-collapse: collapse; margin-top: 2pt; }
th { text-align: left; font-size: 8pt; color: #555; font-weight: normal; padding: 0 5pt 1pt 0; }
td { vertical-align: top; padding: 1.6pt 5pt 1.6pt 0; border-top: 0.5pt solid #ccc; }
td:first-child { width: 31%; font-weight: bold; }
td:first-child i { font-weight: normal; }
.trouble { margin-top: 7pt; }
.more { display: flex; align-items: center; gap: 8pt; margin-top: 8pt; padding: 4pt 6pt; border: 0.8pt solid #999; border-radius: 4pt; font-size: 8pt; }
.more svg { width: 19mm; height: 19mm; flex: none; }
.more > div { flex: 1; }
.contact { margin-top: 4pt; }
.write { border-bottom: 0.6pt solid #111; height: 13pt; }
.diagram { width: 88%; display: block; margin: 3pt auto 0; }
"""


def page(t: dict) -> str:
    li = lambda items: "".join(f"<li>{i}</li>" for i in items)
    rows = "".join(f"<tr><td>{a}</td><td>{b}</td></tr>" for a, b in t["tr"])
    return f'''
<section class="page" lang="{t["lang"]}">
  <header><h1>{t["title"]}</h1><span class="sub">{t["sub"]}</span></header>
  <p class="intro">{t["intro"]}</p>
  {diagram(t)}
  <div class="cols">
    <div>
      <h2>{t["h1"]}</h2><ol>{li(t["s1"])}</ol>
      <div class="tips"><h2>{t["h3"]}</h2><ol>{li(t["s3"])}</ol></div>
      <div class="more">
        {qr(DOCS_URL)}
        <div>{t["foot"]}<br><b>{DOCS_URL.replace("https://", "")}</b>
          <div class="contact">{t["contact"]}<div class="write"></div></div>
        </div>
      </div>
    </div>
    <div>
      <h2>{t["h2"]}</h2>
      <p class="small">{t["s2"]}</p>
      <div class="qrs">
        <div class="qr"><div class="cap">{t["q1"]}</div>{qr(wifi_payload())}<div class="det">{t["q1b"]}</div></div>
        <div class="qr"><div class="cap">{t["q2"]}</div>{qr(WEB_URL)}<div class="det">{t["q2b"]}</div></div>
      </div>
      <p class="small">{t["s2n"]}</p>
      <div class="tips"><h2>{t["tips_h"]}</h2><ul>{li(t["tips"])}</ul></div>
    </div>
  </div>
  <div class="trouble">
    <h2>{t["h4"]}</h2>
    <table><tr><th>{t["th"][0]}</th><th>{t["th"][1]}</th></tr>{rows}</table>
  </div>
</section>'''


def main() -> None:
    html = (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        f"<title>Stone Timer – quick guide</title><style>{CSS}</style></head><body>"
        + page(SV) + page(EN) + "</body></html>"
    )
    (OUT / "manual.html").write_text(html, encoding="utf-8")
    from weasyprint import HTML
    HTML(string=html).write_pdf(OUT / "manual.pdf")
    print("wrote", OUT / "manual.html", "and", OUT / "manual.pdf")


if __name__ == "__main__":
    main()
