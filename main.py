
"""
ALEPH BET AI 5.0 PREMIUM — FOOTBALL ONLY
DataSportsAPI v2 | Telegram | PostgreSQL / JSON

- Football seniors uniquement
- Jeunes et réserves exclus
- 3 rencontres maximum par analyse
- 1 seul marché par rencontre
- Analyse stricte sans pronostic forcé
- Règlement manuel des résultats
"""

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import httpx
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    TypeHandler,
)

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:
    psycopg = None
    dict_row = None


# ==================================================
# CONFIGURATION
# ==================================================

APP_NAME = "ALEPH BET AI 5.0 PREMIUM FOOTBALL"

API_BASE = os.getenv(
    "DATASPORT_API_BASE",
    "https://api.datasportsapi.com"
).rstrip("/")

API_KEY = os.getenv("DATASPORTS_API_KEY", "").strip()
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip().rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "").strip().strip("/")

PORT = int(os.getenv("PORT", "10000"))

DATA_FILE = Path(
    os.getenv("ALEPH_DATA_FILE", "aleph_football_5_0.json")
)

DB_TABLE = "aleph_football_picks"

REQUEST_GAP = max(
    0,
    float(os.getenv("API_REQUEST_GAP", "6.3"))
)

MAX_PAGES = 3
MAX_FIXTURES = 20
MAX_DAILY_REPORTS = 3

MIN_FORM_MATCHES = 7
MIN_VALID_SCORES = 7
MIN_SELECTION_STRENGTH = 70

CACHE_SECONDS = 600
MIN_KICKOFF_MINUTES = 30

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)

log = logging.getLogger("aleph-bet-ai-5.0")



# ==================================================
# FILTRE SENIORS
# ==================================================

YOUTH_PATTERN = re.compile(
    r"\bU[\s-]?\d{1,2}\b"
    r"|\bUNDER\s*\d{1,2}\b"
    r"|\bYOUTH\b"
    r"|\bJUNIORS?\b"
    r"|\bACADEMY\b"
    r"|\bRESERVES?\b"
    r"|\bB[\s-]?TEAM\b",
    re.IGNORECASE
)

RESERVE_PATTERN = re.compile(
    r"(?:\s+(?:B|II|RESERVE|RESERVES|JUNIOR|JUNIORS))$",
    re.IGNORECASE
)


class APIError(Exception):
    pass


def parse_dt(value):

    if not isinstance(value, str) or not value:
        return None

    try:
        result = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )

        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)

        return result.astimezone(timezone.utc)

    except ValueError:
        return None


def team_name(fixture, side):

    team = fixture.get(side) or {}

    if isinstance(team, dict):
        return str(team.get("name") or "Inconnue")

    return str(team)


def number(value):

    if isinstance(value, bool):
        return None

    if isinstance(value, (int, float)):
        return float(value)

    return None


def is_senior_fixture(fixture):

    metadata = []

    for obj in (
        fixture.get("league"),
        fixture.get("competition"),
        fixture.get("category")
    ):

        if isinstance(obj, dict):

            for key in (
                "name",
                "shortName",
                "type",
                "category",
                "ageGroup",
                "displayName"
            ):

                if obj.get(key) is not None:
                    metadata.append(str(obj[key]))

        elif obj:
            metadata.append(str(obj))

    for key in (
        "ageGroup",
        "competitionName",
        "tournamentName"
    ):

        if fixture.get(key):
            metadata.append(str(fixture[key]))

    if YOUTH_PATTERN.search(" ".join(metadata)):
        return False

    for side in ("home", "away"):

        name = team_name(fixture, side).strip()

        if YOUTH_PATTERN.search(name):
            return False

        if RESERVE_PATTERN.search(name):
            return False

    return True



# ==================================================
# DATASPORTS API
# ==================================================

class DataSportsClient:

    def __init__(self):

        self.client = httpx.AsyncClient(
            base_url=API_BASE,
            timeout=httpx.Timeout(
                25,
                connect=10
            ),
            headers={
                "Authorization": f"Bearer {API_KEY}",
                "Accept": "application/json",
                "User-Agent": "ALEPH-BET-AI/5.0"
            }
        )

        self.lock = asyncio.Lock()
        self.last_call = 0
        self.cache = {}

    async def close(self):
        await self.client.aclose()

    async def get(
        self,
        path,
        params=None,
        cache=True
    ):

        key = path + "?" + urlencode(
            sorted((params or {}).items())
        )

        cached = self.cache.get(key)

        if (
            cache
            and cached
            and time.monotonic() - cached[0] < CACHE_SECONDS
        ):
            return cached[1]

        async with self.lock:

            wait = REQUEST_GAP - (
                time.monotonic() - self.last_call
            )

            if wait > 0:
                await asyncio.sleep(wait)

            try:

                response = await self.client.get(
                    path,
                    params=params
                )

            except httpx.HTTPError as exc:

                raise APIError(
                    f"Erreur réseau : {exc}"
                ) from exc

            finally:
                self.last_call = time.monotonic()

        if response.status_code >= 400:

            try:
                detail = str(response.json())[:300]
            except Exception:
                detail = response.text[:200]

            raise APIError(
                f"DataSportsAPI HTTP {response.status_code}: {detail}"
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise APIError("Réponse JSON invalide.") from exc

        if not isinstance(payload, dict):
            raise APIError("Format API inattendu.")

        if cache:
            self.cache[key] = (
                time.monotonic(),
                payload
            )

        return payload

    async def fixtures_for_date(self, date):

        fixtures = []
        complete = True

        for page in range(MAX_PAGES):

            payload = await self.get(
                "/v2/fixtures",
                {
                    "date": date,
                    "sport": "football",
                    "page": page
                }
            )

            rows = payload.get("data") or []

            if isinstance(rows, list):

                fixtures.extend(
                    row for row in rows
                    if isinstance(row, dict)
                )

            meta = payload.get("meta") or {}

            if meta.get("complete") is False:
                complete = False

            if not meta.get("hasNextPage", False):
                break

        else:
            complete = False

        return fixtures, complete

    async def upcoming(self):

        now = datetime.now(timezone.utc)

        all_rows = []
        complete = True

        for offset in (0, 1):

            date = (
                now + timedelta(days=offset)
            ).date().isoformat()

            rows, coverage = await self.fixtures_for_date(date)

            all_rows.extend(rows)
            complete = complete and coverage

        unique = {}

        for fixture in all_rows:

            fixture_id = fixture.get("id")
            start = parse_dt(fixture.get("startTime"))

            status_obj = fixture.get("status") or {}

            status = (
                status_obj.get("type", "")
                if isinstance(status_obj, dict)
                else str(status_obj)
            )

            if fixture_id is None or start is None:
                continue

            if start <= now + timedelta(
                minutes=MIN_KICKOFF_MINUTES
            ):
                continue

            if status not in (
                "notstarted",
                "scheduled",
                ""
            ):
                continue

            unique[str(fixture_id)] = fixture

        fixtures = sorted(
            unique.values(),
            key=lambda f: parse_dt(f["startTime"])
        )

        return fixtures, complete

    async def team_form(self, fixture_id):

        return await self.get(
            f"/v2/fixtures/{fixture_id}/team-form"
        )



# ==================================================
# ANALYSE STATISTIQUE
# ==================================================

def summarize_form(matches):

    rows = matches[-10:]

    valid = []

    counts = {
        "win": 0,
        "draw": 0,
        "loss": 0
    }

    marks = []

    for match in rows:

        result = str(
            match.get("result") or ""
        ).lower()

        if result in counts:
            counts[result] += 1

        marks.append({
            "win": "V",
            "draw": "N",
            "loss": "D"
        }.get(result, "?"))

        gf = number(match.get("scoreFor"))
        ga = number(match.get("scoreAgainst"))

        if (
            gf is not None
            and ga is not None
            and gf >= 0
            and ga >= 0
        ):
            valid.append((gf, ga))

    recognized = sum(counts.values())

    if (
        len(rows) < MIN_FORM_MATCHES
        or len(valid) < MIN_VALID_SCORES
        or recognized < MIN_FORM_MATCHES
    ):
        return None

    gf = sum(x[0] for x in valid) / len(valid)
    ga = sum(x[1] for x in valid) / len(valid)

    ppg = (
        counts["win"] * 3 + counts["draw"]
    ) / recognized

    scored = sum(
        1 for a, b in valid if a > 0
    ) / len(valid)

    conceded = sum(
        1 for a, b in valid if b > 0
    ) / len(valid)

    return {
        "form": "-".join(marks[-5:]),
        "wins": counts["win"],
        "draws": counts["draw"],
        "losses": counts["loss"],
        "ppg": ppg,
        "gf": gf,
        "ga": ga,
        "total": gf + ga,
        "scored_rate": scored,
        "conceded_rate": conceded,
        "valid": len(valid)
    }



# ==================================================
# COMPARAISON DES MARCHÉS
# ==================================================

def build_candidates(home, away):

    candidates = []

    total = (
        home["total"] + away["total"]
    ) / 2

    both_score = (
        home["scored_rate"] + away["scored_rate"]
    ) / 2

    both_concede = (
        home["conceded_rate"] + away["conceded_rate"]
    ) / 2

    ppg_gap = home["ppg"] - away["ppg"]

    # PLUS DE 1,5 BUT

    if (
        total >= 2.75
        and home["gf"] >= 0.95
        and away["gf"] >= 0.95
    ):

        strength = min(
            88,
            55
            + (total - 2.75) * 12
            + (both_score - 0.65) * 25
        )

        candidates.append({
            "market": "Total de buts",
            "selection": "Plus de 1,5 but",
            "strength": round(strength),
            "reason": f"Moyenne observée : {total:.2f}"
        })

    # MOINS DE 3,5 BUTS

    if (
        total <= 2.25
        and home["ga"] <= 1.25
        and away["ga"] <= 1.25
    ):

        strength = min(
            86,
            54
            + (2.25 - total) * 14
            + (1.0 - both_concede) * 12
        )

        candidates.append({
            "market": "Total de buts",
            "selection": "Moins de 3,5 buts",
            "strength": round(strength),
            "reason": f"Moyenne observée : {total:.2f}"
        })

    # BTTS

    if (
        home["scored_rate"] >= 0.70
        and away["scored_rate"] >= 0.70
        and home["conceded_rate"] >= 0.60
        and away["conceded_rate"] >= 0.60
    ):

        strength = min(
            84,
            53
            + (both_score - 0.70) * 25
            + (both_concede - 0.60) * 15
        )

        candidates.append({
            "market": "Les deux équipes marquent",
            "selection": "Oui",
            "strength": round(strength),
            "reason": "Fréquences de buts favorables aux deux équipes."
        })

    # DOUBLE CHANCE

    if abs(ppg_gap) >= 0.85:

        selection = (
            "1X (domicile ou nul)"
            if ppg_gap > 0
            else "X2 (extérieur ou nul)"
        )

        strength = min(
            82,
            54 + (abs(ppg_gap) - 0.85) * 12
        )

        candidates.append({
            "market": "Double chance",
            "selection": selection,
            "strength": round(strength),
            "reason": f"Écart de points par match : {abs(ppg_gap):.2f}"
        })

    return sorted(
        [
            c for c in candidates
            if c["strength"] >= MIN_SELECTION_STRENGTH
        ],
        key=lambda c: c["strength"],
        reverse=True
    )


def make_analysis(fixture, payload):

    if not is_senior_fixture(fixture):
        return None

    data = payload.get("data") or {}

    if not isinstance(data, dict):
        return None

    home_rows = data.get("home") or []
    away_rows = data.get("away") or []

    if not isinstance(home_rows, list):
        return None

    if not isinstance(away_rows, list):
        return None

    home = summarize_form(home_rows)
    away = summarize_form(away_rows)

    if not home or not away:
        return None

    candidates = build_candidates(home, away)

    if not candidates:
        return None

    start = parse_dt(fixture.get("startTime"))

    if not start:
        return None

    league_obj = fixture.get("league") or {}

    league = (
        league_obj.get("name", "Inconnue")
        if isinstance(league_obj, dict)
        else str(league_obj)
    )

    # UN SEUL MARCHÉ PAR RENCONTRE

    return {
        "fixture_id": str(fixture["id"]),
        "home": team_name(fixture, "home"),
        "away": team_name(fixture, "away"),
        "league": league,
        "kickoff": start.strftime("%d/%m/%Y %H:%M UTC"),
        "home_form": home,
        "away_form": away,
        "selection": candidates[0],
    }



# ==================================================
# STOCKAGE JSON / POSTGRESQL
# ==================================================

class PickStore:

    def __init__(self):

        self.database_url = os.getenv(
            "DATABASE_URL", ""
        ).strip()

        if self.database_url.startswith("postgres://"):
            self.database_url = self.database_url.replace(
                "postgres://",
                "postgresql://",
                1
            )

        if self.database_url and psycopg is None:
            raise RuntimeError(
                "Dépendance psycopg manquante."
            )

        self.lock = asyncio.Lock()

    def connect(self):

        return psycopg.connect(
            self.database_url,
            row_factory=dict_row
        )

    async def init(self):

        if self.database_url:
            await asyncio.to_thread(self.init_pg)

        else:

            DATA_FILE.parent.mkdir(
                parents=True,
                exist_ok=True
            )

            if not DATA_FILE.exists():
                self.write_json({"picks": []})

    def init_pg(self):

        with self.connect() as conn:

            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS {DB_TABLE} (
                    id BIGSERIAL PRIMARY KEY,
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    chat_id BIGINT NOT NULL,
                    fixture_id TEXT NOT NULL,
                    home TEXT NOT NULL,
                    away TEXT NOT NULL,
                    league TEXT,
                    kickoff TEXT,
                    market TEXT NOT NULL,
                    selection TEXT NOT NULL,
                    strength INTEGER NOT NULL,
                    reason TEXT,
                    status TEXT DEFAULT 'pending',
                    UNIQUE(chat_id, fixture_id, market, selection)
                )
            """)

    def read_json(self):

        try:
            data = json.loads(
                DATA_FILE.read_text(encoding="utf-8")
            )

            if isinstance(data.get("picks"), list):
                return data

        except Exception:
            pass

        return {"picks": []}

    def write_json(self, data):

        temp = DATA_FILE.with_suffix(".tmp")

        temp.write_text(
            json.dumps(
                data,
                ensure_ascii=False,
                indent=2
            ),
            encoding="utf-8"
        )

        temp.replace(DATA_FILE)

    async def add(self, chat_id, report):

        c = report["selection"]

        item = (
            int(chat_id),
            report["fixture_id"],
            report["home"],
            report["away"],
            report["league"],
            report["kickoff"],
            c["market"],
            c["selection"],
            c["strength"],
            c["reason"]
        )

        if self.database_url:

            await asyncio.to_thread(
                self.add_pg,
                item
            )

            return

        async with self.lock:

            data = self.read_json()

            identity = (
                item[0], item[1], item[6], item[7]
            )

            for row in data["picks"]:

                if (
                    row.get("chat_id"),
                    str(row.get("fixture_id")),
                    row.get("market"),
                    row.get("selection")
                ) == identity:
                    return

            data["picks"].append({
                "id": max(
                    [r.get("id", 0) for r in data["picks"]] + [0]
                ) + 1,
                "chat_id": item[0],
                "fixture_id": item[1],
                "home": item[2],
                "away": item[3],
                "league": item[4],
                "kickoff": item[5],
                "market": item[6],
                "selection": item[7],
                "strength": item[8],
                "reason": item[9],
                "status": "pending",
                "created_at": datetime.now(timezone.utc).isoformat()
            })

            self.write_json(data)

    def add_pg(self, item):

        with self.connect() as conn:

            conn.execute(f"""
                INSERT INTO {DB_TABLE}
                (chat_id, fixture_id, home, away, league, kickoff,
                 market, selection, strength, reason)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (chat_id, fixture_id, market, selection)
                DO NOTHING
            """, item)

    async def list(self, chat_id):

        if self.database_url:
            return await asyncio.to_thread(
                self.list_pg, chat_id
            )

        async with self.lock:

            return [
                r for r in self.read_json()["picks"]
                if int(r.get("chat_id", 0)) == int(chat_id)
            ]

    def list_pg(self, chat_id):

        with self.connect() as conn:

            rows = conn.execute(
                f"SELECT * FROM {DB_TABLE} WHERE chat_id=%s ORDER BY id DESC",
                (chat_id,)
            ).fetchall()

            return [dict(r) for r in rows]

    async def settle(self, chat_id, pick_id, status):

        if self.database_url:
            return await asyncio.to_thread(
                self.settle_pg, chat_id, pick_id, status
            )

        async with self.lock:

            data = self.read_json()

            for row in data["picks"]:

                if (
                    int(row.get("chat_id", 0)) == int(chat_id)
                    and int(row.get("id", 0)) == pick_id
                ):

                    row["status"] = status
                    self.write_json(data)
                    return True

        return False

    def settle_pg(self, chat_id, pick_id, status):

        with self.connect() as conn:

            result = conn.execute(
                f"UPDATE {DB_TABLE} SET status=%s WHERE chat_id=%s AND id=%s",
                (status, chat_id, pick_id)
            )

            return result.rowcount > 0



# ==================================================
# SERVICES TELEGRAM
# ==================================================

def services(context):
    return context.application.bot_data["services"]


async def send_long(update, message):

    while len(message) > 3900:

        cut = message.rfind("\n\n", 0, 3900)

        if cut < 1000:
            cut = 3900

        await update.effective_message.reply_text(
            message[:cut]
        )

        message = message[cut:].lstrip()

    if message:
        await update.effective_message.reply_text(message)


async def log_update(update, context):

    message = update.effective_message

    if message:

        text = message.text or ""

        command = (
            text.split()[0]
            if text.startswith("/")
            else "message"
        )

        log.info(
            "UPDATE reçu : id=%s chat=%s commande=%s",
            update.update_id,
            update.effective_chat.id if update.effective_chat else None,
            command
        )


async def error_handler(update, context):

    log.error(
        "Erreur Telegram",
        exc_info=context.error
    )



# ==================================================
# COMMANDES
# ==================================================

async def start(update, context):

    await update.effective_message.reply_text(
        f"👑 {APP_NAME}\n\n"
        "⚽ Football seniors uniquement.\n"
        "🚫 Jeunes et réserves exclus.\n"
        "🎯 Maximum 3 rencontres par analyse.\n"
        "🎯 Un seul marché par rencontre.\n"
        "🛑 Aucun pronostic forcé.\n\n"
        "/foot — analyser les matchs\n"
        "/pronostics — alias de /foot\n"
        "/matchs — calendrier\n"
        "/bilan — résultats\n"
        "/regler ID gagne|perdu|annule\n"
        "/statut — état du système\n"
        "/aide — guide\n\n"
        "L'indice de solidité est heuristique, pas une probabilité."
    )


async def aide(update, context):

    await update.effective_message.reply_text(
        f"👑 {APP_NAME}\n\n"
        "/foot : analyse football\n"
        "/matchs : matchs seniors\n"
        "/bilan : résultats enregistrés\n"
        "/regler ID gagne|perdu|annule\n"
        "/statut : état API et stockage\n\n"
        "Maximum 3 rencontres et un seul marché par rencontre."
    )


async def statut(update, context):

    svc = services(context)

    try:

        payload = await svc["api"].get(
            "/v2/sports",
            cache=False
        )

        rows = payload.get("data") or []

        count = len(rows) if isinstance(rows, list) else 0

        storage = (
            "PostgreSQL"
            if svc["store"].database_url
            else "JSON local non durable sur Render"
        )

        await update.effective_message.reply_text(
            f"👑 {APP_NAME}\n"
            "🟢 DataSportsAPI accessible\n"
            f"📚 Sports API : {count}\n"
            f"🗄️ Stockage : {storage}\n"
            "⚽ Football uniquement\n"
            "🔐 Clés conservées côté serveur."
        )

    except APIError as exc:

        await update.effective_message.reply_text(
            f"🔴 API inaccessible : {exc}"
        )


async def matchs(update, context):

    api = services(context)["api"]

    await update.effective_message.reply_text(
        "🔎 Recherche des matchs seniors…"
    )

    try:
        fixtures, complete = await api.upcoming()

    except APIError as exc:

        await update.effective_message.reply_text(
            f"⚠️ {exc}"
        )

        return

    senior = [
        f for f in fixtures
        if is_senior_fixture(f)
    ]

    if not senior:

        await update.effective_message.reply_text(
            "📭 Aucun match senior trouvé."
        )

        return

    lines = [
        f"⚽ MATCHS SENIORS — {APP_NAME}",
        ""
    ]

    for i, f in enumerate(senior[:20], 1):

        start_time = parse_dt(f.get("startTime"))

        when = (
            start_time.strftime("%d/%m %H:%M UTC")
            if start_time else "Horaire inconnu"
        )

        league_obj = f.get("league") or {}

        league = (
            league_obj.get("name", "Inconnue")
            if isinstance(league_obj, dict)
            else str(league_obj)
        )

        lines.append(
            f"{i}. {team_name(f, 'home')} — {team_name(f, 'away')}\n"
            f"🏆 {league}\n"
            f"🗓 {when}"
        )

    if not complete:
        lines.append("\n⚠️ Couverture API partielle.")

    await send_long(update, "\n\n".join(lines))


async def foot(update, context):

    svc = services(context)

    await update.effective_message.reply_text(
        "🔎 Analyse football seniors en cours…"
    )

    try:
        fixtures, complete = await svc["api"].upcoming()

    except APIError as exc:

        await update.effective_message.reply_text(
            f"⚠️ Récupération impossible : {exc}"
        )

        return

    senior = [
        f for f in fixtures
        if is_senior_fixture(f)
    ]

    excluded = len(fixtures) - len(senior)

    reports = []
    errors = 0

    for fixture in senior[:MAX_FIXTURES]:

        try:

            payload = await svc["api"].team_form(
                int(fixture["id"])
            )

            report = make_analysis(
                fixture,
                payload
            )

            if report:
                reports.append(report)

        except (
            APIError,
            ValueError,
            TypeError,
            KeyError
        ) as exc:

            errors += 1

            log.warning(
                "Match %s ignoré : %s",
                fixture.get("id"),
                exc
            )

    reports.sort(
        key=lambda r: r["selection"]["strength"],
        reverse=True
    )

    visible = reports[:MAX_DAILY_REPORTS]

    for report in visible:

        await svc["store"].add(
            update.effective_chat.id,
            report
        )

    lines = [
        f"👑 {APP_NAME}",
        f"🔎 Matchs seniors examinés : {min(len(senior), MAX_FIXTURES)}",
        f"🚫 Jeunes/réserves exclus : {excluded}",
        f"🎯 Rencontres retenues : {len(visible)}/3",
        ""
    ]

    if not visible:

        lines.extend([
            "📭 Aucune sélection suffisamment solide.",
            "Le moteur préfère s'abstenir."
        ])

    for i, report in enumerate(visible, 1):

        h = report["home_form"]
        a = report["away_form"]
        c = report["selection"]

        lines.extend([
            f"{i}. {report['home']} — {report['away']}",
            f"🏆 {report['league']}",
            f"🗓 {report['kickoff']}",
            f"📊 Domicile : {h['form']} | buts marqués {h['gf']:.2f} | encaissés {h['ga']:.2f}",
            f"📊 Extérieur : {a['form']} | buts marqués {a['gf']:.2f} | encaissés {a['ga']:.2f}",
            f"🎯 {c['market']} : {c['selection']}",
            f"🧭 Indice interne : {c['strength']}/100",
            f"📝 {c['reason']}",
            ""
        ])

    if not complete:
        lines.append("⚠️ Couverture des matchs partielle.")

    if errors:
        lines.append(f"⚠️ {errors} analyse(s) ignorée(s) pour données indisponibles.")

    lines.extend([
        "⚠️ Indice heuristique, pas une probabilité.",
        "Aucun pari n'est garanti."
    ])

    await send_long(update, "\n".join(lines))


async def bilan(update, context):

    rows = await services(
        context
    )["store"].list(
        update.effective_chat.id
    )

    if not rows:

        await update.effective_message.reply_text(
            "📊 Aucun pronostic enregistré."
        )

        return

    wins = sum(r.get("status") == "won" for r in rows)
    losses = sum(r.get("status") == "lost" for r in rows)
    pending = sum(r.get("status", "pending") == "pending" for r in rows)
    void = sum(r.get("status") == "void" for r in rows)

    settled = wins + losses

    rate = (
        f"{wins / settled * 100:.1f}%"
        if settled else "non calculable"
    )

    lines = [
        f"📊 BILAN {APP_NAME}",
        f"✅ Gagnés : {wins}",
        f"❌ Perdus : {losses}",
        f"📈 Réussite observée : {rate}",
        f"⏳ En attente : {pending}",
        f"➖ Annulés : {void}",
        "",
        "Dernières sélections :"
    ]

    for row in rows[:15]:

        label = {
            "pending": "EN ATTENTE",
            "won": "GAGNÉ",
            "lost": "PERDU",
            "void": "ANNULÉ"
        }.get(row.get("status"), "?")

        lines.append(
            f"ID {row.get('id')} — {row.get('home')} / {row.get('away')}\n"
            f"{row.get('selection')} — {label}"
        )

    await send_long(update, "\n\n".join(lines))


async def regler(update, context):

    if len(context.args) != 2:

        await update.effective_message.reply_text(
            "Utilisation : /regler ID gagne|perdu|annule"
        )

        return

    try:
        pick_id = int(context.args[0])
    except ValueError:
        await update.effective_message.reply_text("ID invalide.")
        return

    mapping = {
        "gagne": "won",
        "perdu": "lost",
        "annule": "void"
    }

    value = mapping.get(context.args[1].lower())

    if not value:

        await update.effective_message.reply_text(
            "Utilise gagne, perdu ou annule."
        )

        return

    ok = await services(
        context
    )["store"].settle(
        update.effective_chat.id,
        pick_id,
        value
    )

    await update.effective_message.reply_text(
        "✅ Résultat enregistré."
        if ok else "⚠️ Sélection introuvable."
    )



# ==================================================
# INITIALISATION
# ==================================================

async def post_init(application):

    api = DataSportsClient()
    store = PickStore()

    await store.init()

    application.bot_data["services"] = {
        "api": api,
        "store": store
    }

    log.info("%s initialisé.", APP_NAME)


async def post_shutdown(application):

    svc = application.bot_data.get("services")

    if svc:
        await svc["api"].close()



# ==================================================
# DÉMARRAGE
# ==================================================

def main():

    if not BOT_TOKEN:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN manquant."
        )

    if not API_KEY:
        raise RuntimeError(
            "DATASPORTS_API_KEY manquante."
        )

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    application.add_handler(
        TypeHandler(Update, log_update),
        group=-1
    )

    application.add_error_handler(error_handler)

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("aide", aide))
    application.add_handler(CommandHandler("statut", statut))
    application.add_handler(CommandHandler("matchs", matchs))

    application.add_handler(
        CommandHandler(
            ["foot", "pronostics"],
            foot
        )
    )

    application.add_handler(CommandHandler("bilan", bilan))
    application.add_handler(CommandHandler("regler", regler))

    if WEBHOOK_URL:

        if not WEBHOOK_PATH:
            raise RuntimeError(
                "WEBHOOK_PATH manquant dans Render."
            )

        if not WEBHOOK_SECRET:
            raise RuntimeError(
                "WEBHOOK_SECRET manquant dans Render."
            )

        application.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            url_path=WEBHOOK_PATH,
            webhook_url=f"{WEBHOOK_URL}/{WEBHOOK_PATH}",
            secret_token=WEBHOOK_SECRET,
            drop_pending_updates=True
        )

    else:

        application.run_polling(
            drop_pending_updates=True
        )


if __name__ == "__main__":
    main()
