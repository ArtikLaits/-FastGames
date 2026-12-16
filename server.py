import hashlib, hmac, json, math, os, random, re, time, threading, tempfile, base64
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl
import httpx
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BOT_TOKEN = os.getenv("BOT_TOKEN", "")  # пусто = режим разработки без проверки Telegram
APP_LINK = os.getenv("APP_LINK", "")    # например https://t.me/my_bot/volna
SB_URL = os.getenv("SUPABASE_URL", "").rstrip("/") + "/rest/v1/rooms"
SB_KEY = os.getenv("SUPABASE_SERVICE_KEY", "")
http = httpx.Client(timeout=10, headers={"apikey": SB_KEY, "Content-Type": "application/json"})  # ключ sb_secret_... только в apikey
app = FastAPI()

QUOTA, ROUNDS = 1000, 5  # очки для победы и число раундов в обычном режиме
GREEN, ORANGE = 0.36, 0.54  # значения по умолчанию (старые комнаты)
SCALES = ("classic", "mood", "energy", "time", "fame", "old")  # id шкал, подписи в index.html
GRACE = 2  # запас на задержку сети при проверке таймера (сек)


DIFFS = ("easy", "normal", "hard")
# Ширина зон считается в делениях шкалы 1–10 (длина шкалы SPAN = 9).
# G_PCT — ширина зелёной зоны (250 очков) в % шкалы. Оранжевая (175) — две полосы по краям зелёной,
# каждая шириной в четверть зелёной (12% -> по 3% с каждой стороны).
SPAN = 9
G_PCT = {"easy": 16, "normal": 12, "hard": 8}
G0 = {d: p / 100 * SPAN / 2 for d, p in G_PCT.items()}  # полуширина зелёной в делениях
# Бесконечный режим: общая ширина зелёной уменьшается на STEP делений каждый раунд, но не ниже MIN_W.
STEP = {"easy": 0.03, "normal": 0.02, "hard": 0.01}  # на сложной шаг меньше: зона и так узкая
MIN_W = 0.24  # не уже этого (чуть шире зоны «идеала», которая 2 * PERFECT = 0.2)
PERFECT, PERFECT_BONUS = 0.1, 200  # попадание ближе чем на 0.1 деления: +200 к очкам


def zones(r):
    """Полуширина зелёной и оранжевой зон для текущего раунда."""
    d = r.get("diff") if r.get("diff") in G0 else "normal"
    g = G0[d]
    if r["mode"] == "endless":
        g = max(MIN_W / 2, g - STEP[d] / 2 * (r["round"] - 1))
    return round(g, 3), round(1.5 * g, 3)


def points(d: float, green: float = GREEN, orange: float = ORANGE) -> int:
    """Зелёная зона 250, оранжевая 175, дальше 0 (бонус за идеал добавляется в finish)."""
    return 250 if d <= green else 175 if d <= orange else 0


def load(code):
    try:
        resp = http.get(SB_URL, params={"code": "eq." + code, "select": "data"})
    except httpx.HTTPError:
        raise HTTPException(502, "База недоступна")
    if resp.is_error:
        raise HTTPException(502, "База недоступна")
    rows = resp.json()
    if not rows:
        return None
    d = rows[0]["data"]
    return {**{"match": mblank, "album": ablank, "read": rblank}.get(d.get("game"), blank)(code), **d}


_clean = 0


def cleanup():
    """Раз в час удаляет комнаты старше двух дней, чтобы не копились в бесплатной базе."""
    global _clean
    if time.time() - _clean < 3600:
        return
    _clean = time.time()
    try:
        cut = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        http.delete(SB_URL, params={"created_at": "lt." + cut})
    except httpx.HTTPError:
        pass


def save(r):
    try:
        resp = http.post(SB_URL, headers={"Prefer": "resolution=merge-duplicates"}, json={"code": r["code"], "data": r})
    except httpx.HTTPError:
        raise HTTPException(502, "База недоступна")
    if resp.is_error:
        raise HTTPException(502, "База недоступна")


def auth(init: str) -> dict:
    if not BOT_TOKEN:  # X-Init = "debug:имя"
        n = init.split(":", 1)[-1] or "player"
        return {"id": n, "name": n}
    d = dict(parse_qsl(init))
    h = d.pop("hash", "")
    chk = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(key, chk.encode(), hashlib.sha256).hexdigest(), h):
        raise HTTPException(401, "Неверная подпись Telegram")
    u = json.loads(d["user"])
    return {"id": str(u["id"]), "name": u.get("first_name", "Игрок")}


def blank(code):
    return dict(code=code, game="wave", players=[], mode="rounds", roles="swap", kind="songs", diff="normal", green=GREEN, orange=ORANGE, scales=["classic"], scale="", bag=[], perfect=False, phase="lobby", round=0, giver=None,
                target=0, clue=None, guess=None, gained=0, total=0, streak=0, best=0, over=False, history=[],
                first=0, timer=0, deadline=None, lives=0, lives_max=0)


def arm(r):
    r["deadline"] = time.time() + r["timer"] if r["timer"] else None


def new_round(r):
    r["round"] += 1
    ids = [p["id"] for p in r["players"]]
    if r["roles"] in ("swap", "random"):  # random: первый ведущий выбран при старте, дальше чередуемся
        r["giver"] = ids[(r["first"] + r["round"] - 1) % 2]
    else:
        r["giver"] = ids[0 if r["roles"] == "host" else 1]
    # «мешок»: пока не выпали все выбранные шкалы, ни одна не повторяется; новый мешок не начинается с прошлой шкалы
    bag = [x for x in r.get("bag") or [] if x in r["scales"]]
    if not bag:
        bag = list(r["scales"])
        random.shuffle(bag)
        if len(bag) > 1 and bag[0] == r.get("scale"):
            bag.append(bag.pop(0))
    r["scale"], r["bag"] = bag[0], bag[1:]
    r["green"], r["orange"] = zones(r)
    # цель по всей шкале 1–10, включая крайности (зона у края просто обрезается краем шкалы)
    r.update(target=round(random.uniform(1, 10), 2), clue=None, guess=None, gained=0, over=False, phase="clue", deadline=None)


def room_for(code, uid):
    r = load(code.upper())
    if not r or uid not in [p["id"] for p in r["players"]]:
        raise HTTPException(404, "Комната не найдена")
    return r


def view(r, uid):
    return {"match": mview, "album": aview, "read": rview}.get(r.get("game"), wview)(r, uid)


def wview(r, uid):
    keys = ("code", "players", "mode", "roles", "kind", "diff", "scale", "scales", "perfect", "phase", "round", "giver", "clue", "guess",
            "gained", "total", "streak", "best", "over", "history", "lives", "lives_max")
    v = {k: r[k] for k in keys}
    v.update(me=uid, link=APP_LINK, cfg=dict(gpct=G_PCT, step=STEP, minw=MIN_W, span=SPAN, perfect=PERFECT, bonus=PERFECT_BONUS), green=r["green"], orange=r["orange"], zpct=round(100 * r["green"] / G0.get(r.get("diff"), G0["normal"])), gpct=round(100 * 2 * r["green"] / SPAN, 1), quota=QUOTA, rounds=ROUNDS, timer=r["timer"],
             left=max(0, round(r["deadline"] - time.time())) if r["deadline"] else None)
    if uid == r["giver"] or r["phase"] in ("reveal", "finished"):
        v["target"] = r["target"]  # оценка скрыта от угадывающего до раскрытия
    return v


def finish(r, g):
    """Завершает раунд. g=None — время вышло."""
    d = None if g is None else abs(g - r["target"])
    perfect = d is not None and d <= PERFECT
    gained = 0 if d is None else points(d, r["green"], r["orange"]) + (PERFECT_BONUS if perfect else 0)
    c = r["clue"] or {"title": "Время вышло", "artist": ""}
    r.update(guess=g, gained=gained, perfect=perfect, total=r["total"] + gained, phase="reveal", deadline=None)
    r["streak"] = r["streak"] + 1 if gained > 0 else 0  # «победа» = положительные очки
    r["best"] = max(r["best"], r["streak"])
    r["history"].append(dict(title=c["title"], artist=c["artist"], target=r["target"], guess=g, gained=gained, scale=r["scale"], perfect=perfect))
    if gained <= 0 and r["mode"] == "endless":  # промах (или просроченный ход) стоит жизни
        r["lives"] -= 1
    r["over"] = (r["mode"] == "rounds" and r["round"] >= ROUNDS) or (r["mode"] == "endless" and r["lives"] <= 0)


def expire(r) -> bool:
    """Проверка таймера: вызывается при каждом опросе состояния и при ходах."""
    if r.get("game") == "album":
        return False
    if r.get("game") == "read":
        return r_expire(r)
    if r.get("game") == "match":
        return m_expire(r)
    if r["deadline"] and r["phase"] == "guess" and time.time() > r["deadline"] + GRACE:
        finish(r, None)
        save(r)
        return True
    return False


class Code(BaseModel):
    code: str

class StartIn(Code):
    mode: str
    kind: str = "songs"
    diff: str = "normal"
    scales: list[str] = ["classic"]
    roles: str = "swap"
    groups: list[str] = []  # «Совпадение»: выбранные группы тем
    album: dict = {}  # «Топ альбома»: выбранный альбом
    timer: int = 0
    lives: int = 3

class JoinIn(Code):
    create: bool = False
    game: str = "wave"  # какую игру создаём, если комнаты ещё нет

class ClueIn(Code):
    clue: dict

class GuessIn(Code):
    value: float


@app.post("/api/join")
def join(b: JoinIn, x_init: str = Header("")):
    u, code = auth(x_init), b.code.upper()
    r = load(code)
    if not r:
        if not b.create:
            raise HTTPException(404, "Комната с таким кодом не найдена")
        r = {"match": mblank, "album": ablank, "read": rblank}.get(b.game, blank)(code)
        cleanup()
    if u["id"] not in [p["id"] for p in r["players"]]:
        if len(r["players"]) >= 2:
            raise HTTPException(409, "В комнате уже двое")
        if r.get("game") == "read" and r.get("solo"):  # друг пришёл в соло-комнату: до записи переходим на игру вдвоём
            if r["phase"] in ("record", "review"):
                raise HTTPException(409, "Хозяин комнаты сейчас играет соло")
            r.update(solo=False, ready={})
        r["players"].append(u)
        save(r)
    return view(r, u["id"])


@app.get("/api/health")
def health():
    """Для пинга по расписанию: не даёт Render заснуть, а Supabase уйти на паузу."""
    try:
        db = not http.get(SB_URL, params={"select": "code", "limit": 1}).is_error
    except httpx.HTTPError:
        db = False
    return {"ok": True, "db": db}


@app.get("/api/state")
def state(code: str, x_init: str = Header("")):
    u = auth(x_init)
    r = room_for(code, u["id"])
    expire(r)
    return view(r, u["id"])


@app.post("/api/start")
def start(b: StartIn, x_init: str = Header("")):
    u = auth(x_init)
    r = room_for(b.code, u["id"])
    if r["players"][0]["id"] != u["id"] or len(r["players"]) < 2 or r["phase"] != "lobby":
        raise HTTPException(400, "Начать может создатель комнаты, когда зашёл друг")
    if r.get("game") == "match":
        m_start(b, r)
        save(r)
        return view(r, u["id"])
    if r.get("game") == "album":
        a_start(b, r)
        save(r)
        return view(r, u["id"])
    r["mode"] = "endless" if b.mode == "endless" else "rounds"
    r["roles"] = b.roles if b.roles in ("swap", "host", "guest", "random") else "swap"
    r["kind"] = "albums" if b.kind == "albums" else "songs"
    r["diff"] = b.diff if b.diff in DIFFS else "normal"
    r["first"] = random.randint(0, 1) if r["roles"] in ("swap", "random") else 0  # в режиме «меняемся» первый ведущий случайный
    r["scales"] = [x for x in dict.fromkeys(b.scales) if x in SCALES] or ["classic"]
    r["timer"] = 0 if b.timer <= 0 else max(5, min(600, b.timer))
    r["lives_max"] = r["lives"] = max(1, min(20, b.lives))
    new_round(r)
    save(r)
    return view(r, u["id"])


@app.post("/api/clue")
def clue(b: ClueIn, x_init: str = Header("")):
    u = auth(x_init)
    r = room_for(b.code, u["id"])
    if r["phase"] != "clue" or r["giver"] != u["id"]:
        raise HTTPException(400, "Сейчас не ваш ход")
    r["clue"] = {k: str(b.clue.get(k, ""))[:200] for k in ("id", "title", "artist", "thumb", "kind", "url")}
    r["clue"]["kind"] = r["kind"]  # тип выбранного определяет режим комнаты
    r["phase"] = "guess"
    arm(r)
    save(r)
    return view(r, u["id"])


@app.post("/api/guess")
def guess(b: GuessIn, x_init: str = Header("")):
    u = auth(x_init)
    r = room_for(b.code, u["id"])
    if expire(r):
        raise HTTPException(400, "Время вышло")
    if r["phase"] != "guess" or r["giver"] == u["id"]:
        raise HTTPException(400, "Сейчас не ваш ход")
    finish(r, round(max(1.0, min(10.0, b.value)), 2))
    save(r)
    return view(r, u["id"])


@app.post("/api/next")
def nxt(b: Code, x_init: str = Header("")):
    u = auth(x_init)
    r = room_for(b.code, u["id"])
    if r.get("game") == "album":
        return view(r, u["id"])
    if r.get("game") == "match":
        if r["phase"] == "summary":
            if r["over"]:
                r["phase"] = "finished"
            else:
                m_new_round(r)
            save(r)
        return view(r, u["id"])
    if r["phase"] == "reveal":
        if r["over"]:
            r["phase"] = "finished"
        else:
            new_round(r)
        save(r)
    return view(r, u["id"])


@app.post("/api/restart")
def restart(b: Code, x_init: str = Header("")):
    u = auth(x_init)
    r = room_for(b.code, u["id"])
    if r.get("game") == "read":
        return view(r, u["id"])
    if r["phase"] == "finished" and r.get("game") == "album":  # тот же альбом и режим, новая партия
        a_begin(r)
        save(r)
    elif r["phase"] == "finished" and r.get("game") == "match":
        keep = {k: r[k] for k in ("players", "mode", "timer", "groups", "lives_max")}
        r.update(mblank(r["code"]), **keep)
        r["lives"] = r["lives_max"]
        m_new_round(r)
        save(r)
    elif r["phase"] == "finished":  # реванш: те же игроки и настройки, новая партия сразу
        keep = {k: r[k] for k in ("players", "mode", "roles", "kind", "diff", "timer", "scales", "lives_max")}
        r.update(blank(r["code"]), **keep)
        r["lives"] = r["lives_max"]
        r["first"] = random.randint(0, 1) if r["roles"] in ("swap", "random") else 0
        new_round(r)
        save(r)
    return view(r, u["id"])


def itunes_one(q, kind, country):
    r = httpx.get("https://itunes.apple.com/search", timeout=8,
                  params=dict(term=q, media="music", entity="song" if kind == "songs" else "album", limit=50, country=country))
    return [dict(id=str(x.get("trackId") or x.get("collectionId") or ""),
                 title=x.get("trackName") or x.get("collectionName") or "", artist=x.get("artistName", ""),
                 thumb=(x.get("artworkUrl100") or "").replace("100x100", "200x200"), kind=kind,
                 url=x.get("trackViewUrl") or x.get("collectionViewUrl") or "") for x in r.json().get("results", [])]


def deezer_one(q, kind):
    r = httpx.get("https://api.deezer.com/search" + ("" if kind == "songs" else "/album"), timeout=8, params=dict(q=q, limit=40))
    return [dict(id="dz" + str(x.get("id")), title=x.get("title", ""), artist=(x.get("artist") or {}).get("name", ""),
                 thumb=(x.get("album") or x).get("cover_medium", ""), kind=kind, url=x.get("link", ""))
            for x in r.json().get("data", [])]


def score(x, toks):
    hay = re.sub(r"[^\w]+", " ", (x["title"] + " " + x["artist"]).lower())
    words = hay.split()
    hits = sum(t in words for t in toks) * 2 + sum(t in hay for t in toks)  # целое слово весит больше подстроки
    return hits / (3 * len(toks)) if toks else 0


@app.get("/api/search")
def search(q: str, kind: str = "songs", x_init: str = Header("")):
    auth(x_init)
    if len(q.strip()) < 2:
        return []
    kind = "albums" if kind == "albums" else "songs"
    from concurrent.futures import ThreadPoolExecutor
    sources = [("DZ", lambda: deezer_one(q, kind))] + [(c, (lambda c=c: itunes_one(q, kind, c))) for c in ("US", "RU", "DE", "GB")]
    ex = ThreadPoolExecutor(len(sources))
    futs = [(n, ex.submit(f)) for n, f in sources]
    lists = []
    for n, f in futs:
        try:
            lists.append(f.result(timeout=9))
        except Exception as e:
            print(f"SEARCH {n} FAIL {type(e).__name__}: {str(e)[:150]}", flush=True)
            lists.append([])
    ex.shutdown(wait=False)
    toks = [t for t in re.sub(r"[^\w]+", " ", q.lower()).split() if t]
    out, seen = [], set()
    for lst in lists:
        for x in lst:
            k = (re.sub(r"\W+", "", x["title"].lower()), re.sub(r"\W+", "", x["artist"].lower()))
            if x["id"] and k not in seen:
                seen.add(k)
                out.append(x)
    if not out:
        raise HTTPException(502, "Поиск музыки недоступен")
    out.sort(key=lambda x: -score(x, toks))  # устойчивая сортировка: при равенстве Deezer выше, затем iTunes по порядку
    return out[:12]


PV = {}  # кеш превью: (kind, id) -> (время, список); ссылки Deezer живут недолго, поэтому кеш короткий


def _get(url, **params):
    return httpx.get(url, timeout=8, params=params).json()


def dz_tracks(album_id, n=100):
    d = _get(f"https://api.deezer.com/album/{album_id}/tracks", limit=n).get("data", [])
    return [dict(title=x.get("title", ""), url=x["preview"]) for x in d if x.get("preview")]


def dz_preview(c):
    kind, cid = c.get("kind"), c.get("id", "")
    art, title = c.get("artist", ""), c.get("title", "")
    if kind == "albums":
        if cid.startswith("dz"):
            return dz_tracks(cid[2:])
        for q in (f'artist:"{art}" album:"{title}"', f"{art} {title}"):
            res = _get("https://api.deezer.com/search/album", q=q, limit=1).get("data", [])
            if res:
                return dz_tracks(res[0]["id"])
        return []
    if cid.startswith("dz"):
        x = _get(f"https://api.deezer.com/track/{cid[2:]}")
        if x.get("preview"):
            return [dict(title=x.get("title", ""), url=x["preview"])]
    for q in (f'artist:"{art}" track:"{title}"', f"{art} {title}"):
        res = _get("https://api.deezer.com/search", q=q, limit=1).get("data", [])
        if res and res[0].get("preview"):
            return [dict(title=res[0].get("title", ""), url=res[0]["preview"])]
    return []


def it_preview(c):
    m = re.search(r"apple\.com/([a-z]{2})/", c.get("url", ""))
    country = m.group(1).upper() if m else "US"
    q = f'{c.get("artist", "")} {c.get("title", "")}'.strip()
    if c.get("kind") == "albums":
        res = _get("https://itunes.apple.com/search", term=q, media="music", entity="album", limit=1, country=country).get("results", [])
        if not res:
            return []
        tr = _get("https://itunes.apple.com/lookup", id=res[0]["collectionId"], entity="song", country=country).get("results", [])[1:]
        return [dict(title=x.get("trackName", ""), url=x["previewUrl"]) for x in tr if x.get("previewUrl")]
    res = _get("https://itunes.apple.com/search", term=q, media="music", entity="song", limit=1, country=country).get("results", [])
    return [dict(title=x.get("trackName", ""), url=x["previewUrl"]) for x in res if x.get("previewUrl")]


def find_previews(c):
    for f in (dz_preview, it_preview):  # сначала Deezer, если не нашлось — iTunes
        try:
            out = f(c)
            if out:
                return out
        except Exception as e:
            print(f"PREVIEW {f.__name__} FAIL {type(e).__name__}: {str(e)[:150]}", flush=True)
    return []


@app.get("/api/preview")
def preview(code: str, x_init: str = Header("")):
    u = auth(x_init)
    r = room_for(code, u["id"])
    c = r.get("clue")
    if not c or r["phase"] not in ("guess", "reveal"):
        raise HTTPException(400, "Трек ещё не выбран")
    key = (c.get("kind"), c.get("id"))
    hit = PV.get(key)
    if not hit or time.time() - hit[0] > 600:
        if len(PV) > 200:
            PV.clear()
        hit = PV[key] = (time.time(), find_previews(c))
    return hit[1]


# ---------- «Совпадение» ----------
M_QUOTA, M_ATT, M_RISK = 500, 3, 0.9  # квота очков, попыток в раунде, штраф за продолжение (доля очков раунда)
M_GENRE, M_ARTIST, M_DECADE, M_TRACK = (70, 50, 30), 30, 30, 150  # жанр зависит от номера попытки, остальное фиксировано
THEMES = json.load(open(os.path.join(os.path.dirname(__file__), "themes.json"), encoding="utf-8"))  # [{id, name, themes}]
ALL_THEMES = [(g["id"], t) for g in THEMES for t in g["themes"]]
GENRES = (  # (id, подпись, ключевые слова); порядок важен: побеждает первое совпадение
    ("rap", "Рэп / хип-хоп", ("rap", "hip hop", "hip-hop", "hiphop", "trap", "drill", "рэп", "хип")),
    ("rnb", "R&B / соул", ("r&b", "rnb", "soul", "funk", "соул", "фанк", "ритм")),
    ("electro", "Электроника", ("electro", "dance", "house", "techno", "trance", "edm", "dubstep", "drum", "ambient", "synth", "club", "электрон", "танц", "хаус", "техно")),
    ("rock", "Рок / альтернатива", ("rock", "metal", "punk", "grunge", "alternative", "indie", "emo", "hardcore", "рок", "метал", "панк", "альтернат", "инди")),
    ("jazz", "Джаз / блюз", ("jazz", "blues", "swing", "bossa", "джаз", "блюз")),
    ("classic", "Классика / саундтреки", ("classic", "opera", "orchestra", "soundtrack", "score", "film", "games", "musical", "саундтрек", "классик", "опер", "кино")),
    ("folk", "Фолк / кантри", ("country", "folk", "bluegrass", "singer", "кантри", "фолк", "шансон")),
    ("world", "Латино / мировая / регги", ("latin", "reggae", "reggaeton", "salsa", "bachata", "african", "asian", "indian", "brazil", "arab", "jewish", "world", "ska", "dancehall", "латин", "регги", "мирова")),
    ("pop", "Поп", ("pop", "поп")),
)
META = {}  # кеш (id трека) -> жанр и десятилетие


def mblank(code):
    return dict(code=code, game="match", players=[], mode="rounds", groups=[], timer=0, deadline=None, lives=0, lives_max=0, phase="lobby",
                round=0, attempt=1, theme="", used=[], picks={}, attempts=[], got={}, rpts=0, votes={}, pen_now=0, total=0, history=[], over=False)


def genre_group(raw):
    low = (raw or "").lower()
    for gid, label, words in GENRES:
        if any(w in low for w in words):
            return gid, label
    return None, ""


def _year(x):
    m = re.match(r"(\d{4})", x or "")
    return int(m.group(1)) if m else None


def dz_meta(tid):
    t = _get(f"https://api.deezer.com/track/{tid}")
    year, genre, alb = _year(t.get("release_date")), "", (t.get("album") or {}).get("id")
    if alb:
        a = _get(f"https://api.deezer.com/album/{alb}")
        gs = (a.get("genres") or {}).get("data") or []
        genre = gs[0].get("name", "") if gs else ""
        year = year or _year(a.get("release_date"))
    return genre, year


def dz_search_meta(c):
    art, title = c.get("artist", ""), c.get("title", "")
    for q in (f'artist:"{art}" track:"{title}"', f"{art} {title}"):
        res = _get("https://api.deezer.com/search", q=q, limit=1).get("data", [])
        if res:
            return dz_meta(res[0]["id"])
    return "", None


def it_meta(c):
    m = re.search(r"apple\.com/([a-z]{2})/", c.get("url", ""))
    country = m.group(1).upper() if m else "US"
    if c.get("id", "").isdigit():
        res = _get("https://itunes.apple.com/lookup", id=c["id"], country=country).get("results", [])
    else:
        res = _get("https://itunes.apple.com/search", term=f'{c.get("artist", "")} {c.get("title", "")}', media="music", entity="song", limit=1, country=country).get("results", [])
    return (res[0].get("primaryGenreName", ""), _year(res[0].get("releaseDate"))) if res else ("", None)


def track_meta(c):
    """Крупная группа жанра и десятилетие выхода. Источники: Deezer и iTunes."""
    cid = c.get("id", "")
    if cid in META:
        return META[cid]
    if cid.startswith("dz"):
        steps = (lambda: dz_meta(cid[2:]), lambda: it_meta(c))
    else:  # числовой id — это iTunes
        steps = (lambda: it_meta(c), lambda: dz_search_meta(c))
    genre, year = "", None
    for f in steps:
        try:
            g, y = f()
        except Exception as e:
            print(f"META FAIL {type(e).__name__}: {str(e)[:150]}", flush=True)
            continue
        genre, year = genre or g, year or y
        if genre and year:
            break
    gid, label = genre_group(genre)
    out = dict(genre=gid, gl=label, dec=year // 10 * 10 if year else None)
    if gid or year:  # пустой результат не кешируем: возможно, просто моргнула сеть
        if len(META) > 2000:
            META.clear()
        META[cid] = out
    return out


def tkey(c):
    return (re.sub(r"\W+", "", c["title"].lower()), re.sub(r"\W+", "", c["artist"].lower()))


def artists(c):
    """Множество исполнителей трека: «A, B», «A & B», «A feat. B» считаем несколькими."""
    parts = re.split(r",|&|/|;|\bfeat\.?|\bft\.?|\bwith\b|\band\b|\bx\b|\bи\b", c["artist"].lower())
    return {n for n in (re.sub(r"\W+", "", x) for x in parts) if n}


def same_track(a, b):
    return bool(a["id"] and a["id"] == b["id"]) or tkey(a) == tkey(b)


def m_theme(r):
    fresh = [i for i, (g, _) in enumerate(ALL_THEMES) if g in r["groups"] and i not in r["used"]]
    if not fresh:  # темы выбранных групп закончились, начинаем заново
        r["used"] = []
        fresh = [i for i, (g, _) in enumerate(ALL_THEMES) if g in r["groups"]]
    i = random.choice(fresh)
    r["used"].append(i)
    return ALL_THEMES[i][1]


def m_new_round(r):
    r["round"] += 1
    r.update(theme=m_theme(r), attempt=1, picks={}, attempts=[], got={}, rpts=0, votes={}, pen_now=0, over=False, phase="pick")
    arm(r)


def m_start(b, r):
    ids = [g["id"] for g in THEMES]
    r["mode"] = "endless" if b.mode == "endless" else "rounds"
    r["groups"] = [x for x in dict.fromkeys(b.groups) if x in ids] or ids
    r["timer"] = 0 if b.timer <= 0 else max(5, min(600, b.timer))
    r["lives_max"] = r["lives"] = max(1, min(20, b.lives))
    m_new_round(r)


def m_resolve(r):
    """Сравнивает выборы текущей попытки и начисляет очки. Каждый критерий засчитывается один раз за раунд."""
    a, b = [r["picks"].get(p["id"]) for p in r["players"]]
    n = r["attempt"]
    hit = dict(genre=False, artist=False, decade=False, track=False)
    if a and b:
        hit["track"] = same_track(a, b)
        hit["genre"] = hit["track"] or bool(a["genre"] and a["genre"] == b["genre"])
        hit["artist"] = hit["track"] or bool(artists(a) & artists(b))
        hit["decade"] = hit["track"] or bool(a["dec"] and a["dec"] == b["dec"])
    gains = {}
    for k, pts in (("genre", M_GENRE[n - 1]), ("artist", M_ARTIST), ("decade", M_DECADE), ("track", M_TRACK)):
        if hit[k] and k not in r["got"]:
            r["got"][k] = n
            gains[k] = pts
    gained = sum(gains.values())
    r["rpts"] += gained
    r["attempts"].append(dict(n=n, picks=[a, b], hit=hit, gains=gains, gained=gained, pen=r["pen_now"]))
    r["pen_now"] = 0
    r["picks"] = {}
    if len(r["got"]) == 4 or n >= M_ATT:
        m_end_round(r)
    else:
        r.update(phase="reveal", votes={}, deadline=None)


def m_end_round(r):
    r["total"] += r["rpts"]
    r["history"].append(dict(theme=r["theme"], rpts=r["rpts"], got=r["got"]))
    if r["rpts"] <= 0 and r["mode"] == "endless":  # раунд без единого очка стоит жизни
        r["lives"] -= 1
    r["over"] = (r["mode"] == "rounds" and r["round"] >= ROUNDS) or (r["mode"] == "endless" and r["lives"] <= 0)
    r.update(phase="summary", votes={}, deadline=None)


def m_advance(r):
    """Следующая попытка. Если уже есть очки, продолжение стоит M_RISK от очков раунда."""
    pen = int(r["rpts"] * M_RISK + 0.5) if r["rpts"] > 0 else 0
    r["rpts"] -= pen
    r.update(pen_now=pen, attempt=r["attempt"] + 1, picks={}, votes={}, phase="pick")
    arm(r)


def m_expire(r) -> bool:
    if r["phase"] == "pick" and r["deadline"] and time.time() > r["deadline"] + GRACE:
        for p in r["players"]:
            r["picks"].setdefault(p["id"], None)  # не успел выбрать: попытка без трека
        m_resolve(r)
        save(r)
        return True
    return False


def mview(r, uid):
    keys = ("code", "game", "players", "mode", "phase", "round", "attempt", "theme", "total", "lives", "lives_max",
            "attempts", "history", "over", "rpts", "got", "votes", "pen_now")
    v = {k: r[k] for k in keys}
    v.update(me=uid, link=APP_LINK, quota=M_QUOTA, rounds=ROUNDS, timer=r["timer"], att=M_ATT, cost=int(r["rpts"] * M_RISK + 0.5),
             left=max(0, round(r["deadline"] - time.time())) if r["deadline"] else None,
             picked=[k for k, x in r["picks"].items() if x], my_pick=r["picks"].get(uid),  # выбор друга скрыт до раскрытия
             groups=[dict(id=g["id"], name=g["name"]) for g in THEMES] if r["phase"] == "lobby" else [])
    return v


def m_room(code, uid):
    r = room_for(code, uid)
    if r.get("game") != "match":
        raise HTTPException(400, "Эта комната для другой игры")
    return r


class PickIn(Code):
    clue: dict


class VoteIn(Code):
    choice: str


@app.post("/api/m/pick")
def m_pick(b: PickIn, x_init: str = Header("")):
    u = auth(x_init)
    c = {k: str(b.clue.get(k, ""))[:200] for k in ("id", "title", "artist", "thumb", "url")}
    if not c["title"]:
        raise HTTPException(400, "Выберите трек из результатов поиска")
    c.update(track_meta(c))  # сетевые запросы делаем до чтения комнаты, чтобы не держать устаревшее состояние
    r = m_room(b.code, u["id"])
    if m_expire(r):
        raise HTTPException(400, "Время вышло")
    if r["phase"] != "pick":
        raise HTTPException(400, "Сейчас нельзя выбирать")
    mi = [p["id"] for p in r["players"]].index(u["id"])
    if any(a["picks"][mi] and tkey(a["picks"][mi]) == tkey(c) for a in r["attempts"]):
        raise HTTPException(400, "Этот трек вы уже выбирали в этом раунде")
    r["picks"][u["id"]] = c
    if all(r["picks"].get(p["id"]) for p in r["players"]):
        m_resolve(r)
    save(r)
    return view(r, u["id"])


@app.post("/api/m/vote")
def m_vote(b: VoteIn, x_init: str = Header("")):
    u = auth(x_init)
    r = m_room(b.code, u["id"])
    if r["phase"] != "reveal":
        raise HTTPException(400, "Сейчас нечего решать")
    r["votes"][u["id"]] = b.choice if b.choice in ("go", "end") and r["rpts"] > 0 else "go"
    if "end" in r["votes"].values():  # завершить раунд может любой
        m_end_round(r)
    elif r["rpts"] <= 0 or len(r["votes"]) == 2:  # без очков идём дальше без риска, иначе нужно согласие обоих
        m_advance(r)
    save(r)
    return view(r, u["id"])


# ---------- «Топ альбома»: турнир треков и личные топы ----------
A_MAX = 64  # предохранитель: в турнир идут все треки альбома, но не больше 64 (сетка 6 кругов)
A_STALE = 900  # ссылки на превью Deezer живут недолго: старше 15 минут обновляем перед выдачей


def ablank(code):
    return dict(code=code, game="album", players=[], mode="bracket", phase="lobby", gid=0, album=None, tracks=[], ts=0, total_n=0,
                bracket=[], cur=None, votes={}, locks={}, clash=None, clashes=0, last=None, champ=None,
                tops={}, done={}, over=False, round=0)


def make_bracket(n):
    """Сетка на выбывание. Если треков не степень двойки, лишние места «бесплатные»: трек проходит дальше без пары."""
    size = 2
    while size < n:
        size *= 2
    order = list(range(n))
    random.shuffle(order)
    pairs = size // 2
    byes = set(random.sample(range(pairs), size - n))  # не больше одного «бая» на пару, поэтому byes < pairs
    it = iter(order)
    first = []
    for j in range(pairs):
        a = next(it)
        if j in byes:
            first.append([a, None, a])
        else:
            first.append([a, next(it), None])
    br = [first]
    while len(br[-1]) > 1:
        br.append([[None, None, None] for _ in range(len(br[-1]) // 2)])
    a_propagate(br)
    return br


def a_propagate(br):
    for ri in range(1, len(br)):
        for j, m in enumerate(br[ri]):
            m[0], m[1] = br[ri - 1][2 * j][2], br[ri - 1][2 * j + 1][2]


def a_begin(r):
    """Новая партия на уже выбранном альбоме."""
    n = len(r["tracks"])
    r.update(gid=r["gid"] + 1, bracket=[], cur=None, votes={}, locks={}, clash=None, clashes=0, last=None, champ=None, tops={}, done={}, over=False, round=0)
    if r["mode"] == "bracket":
        r["bracket"] = make_bracket(n)
        r["phase"] = "bracket"
    else:
        r["phase"] = "rank"


def a_start(b, r):
    r["mode"] = "top" if b.mode == "top" else "bracket"
    al = {k: str(b.album.get(k, ""))[:200] for k in ("id", "title", "artist", "thumb", "url")}
    if not al["title"]:
        raise HTTPException(400, "Выберите альбом из результатов поиска")
    al["kind"] = "albums"
    found = find_previews(al)
    if len(found) < 2:
        raise HTTPException(400, "Для этого альбома не нашлось превью треков, выберите другой")
    keep = sorted(random.sample(range(len(found)), A_MAX)) if len(found) > A_MAX else list(range(len(found)))
    r.update(album=al, total_n=len(found), ts=time.time(),
             tracks=[dict(i=k, title=found[x]["title"][:120], url=found[x]["url"]) for k, x in enumerate(keep)])
    a_begin(r)


def a_urls(r):
    """Треки с актуальными ссылками на превью."""
    if time.time() - r["ts"] > A_STALE:
        try:
            fresh = find_previews(r["album"])
        except Exception:
            fresh = []
        byt = {re.sub(r"\W+", "", f["title"].lower()): f["url"] for f in fresh}
        for k, t in enumerate(r["tracks"]):
            u = byt.get(re.sub(r"\W+", "", t["title"].lower())) or (fresh[k]["url"] if len(fresh) > k and fresh[k]["title"] == t["title"] else None)
            if u:
                t["url"] = u
        r["ts"] = time.time()
        save(r)
    return r["tracks"]


def a_room(code, uid):
    r = room_for(code, uid)
    if r.get("game") != "album":
        raise HTTPException(400, "Эта комната для другой игры")
    return r


def a_open_matches(r):
    return [[ri, j] for ri, rd in enumerate(r["bracket"]) for j, m in enumerate(rd) if m[0] is not None and m[1] is not None and m[2] is None]


def a_compare(r):
    """Сравнение двух топов: схожесть по сумме смещений мест (чем меньше смещение, тем больше схожесть)."""
    ids = [p["id"] for p in r["players"]]
    ta, tb = r["tops"][ids[0]], r["tops"][ids[1]]
    n = len(ta)
    pa, pb = {t: k for k, t in enumerate(ta)}, {t: k for k, t in enumerate(tb)}
    diff = sum(abs(pa[t] - pb[t]) for t in range(n))
    worst = max(1, n * n // 2)  # наибольшая возможная сумма смещений (полностью обратные топы)
    gaps = sorted(range(n), key=lambda t: (-abs(pa[t] - pb[t]), pa[t] + pb[t]))
    both = sorted(range(n), key=lambda t: (pa[t] + pb[t], min(pa[t], pb[t])))
    return dict(sim=round(100 * (1 - diff / worst)), same=sum(pa[t] == pb[t] for t in range(n)),
                top3=len(set(ta[:3]) & set(tb[:3])), gaps=[dict(i=t, a=pa[t] + 1, b=pb[t] + 1) for t in gaps[:3] if pa[t] != pb[t]],
                best=both[0])


def aview(r, uid):
    keys = ("code", "game", "players", "mode", "phase", "gid", "album", "bracket", "cur", "clashes", "clash", "last", "champ", "over", "total_n")
    v = {k: r[k] for k in keys}
    decided = sum(m[2] is not None and m[1] is not None for rd in r["bracket"] for m in rd)
    fr = [p["id"] for p in r["players"] if p["id"] != uid]
    v.update(me=uid, link=APP_LINK, kind="albums", round=r["gid"] * 1000 + decided + (1 if r["cur"] else 0),
             tracks=[dict(i=t["i"], title=t["title"]) for t in r["tracks"]],
             my_pick=r["votes"].get(uid), my_lock=bool(r["locks"].get(uid)), fr_lock=any(r["locks"].get(x) for x in fr),
             my_top=r["tops"].get(uid), my_done=bool(r["done"].get(uid)), fr_done=any(r["done"].get(x) for x in fr),
             open=a_open_matches(r) if r["phase"] == "bracket" else [])
    if r["phase"] == "finished" and r["mode"] == "top":
        v["tops"] = r["tops"]
        v["cmp"] = a_compare(r)
    return v


class OpenIn(Code):
    r: int
    j: int


class APickIn(Code):
    pick: int


class TopIn(Code):
    order: list[int]


@app.get("/api/a/tracks")
def a_tracks(code: str, x_init: str = Header("")):
    u = auth(x_init)
    r = a_room(code, u["id"])
    if not r["tracks"]:
        raise HTTPException(400, "Альбом ещё не выбран")
    return [dict(i=t["i"], title=t["title"], url=t["url"]) for t in a_urls(r)]


@app.post("/api/a/open")
def a_open(b: OpenIn, x_init: str = Header("")):
    u = auth(x_init)
    r = a_room(b.code, u["id"])
    if r["phase"] != "bracket" or r["players"][0]["id"] != u["id"]:
        raise HTTPException(400, "Батл открывает ведущий комнаты")
    if [b.r, b.j] not in a_open_matches(r):
        raise HTTPException(400, "Этот батл сейчас недоступен")
    r.update(phase="vote", cur=[b.r, b.j], votes={}, locks={}, clash=None, clashes=0, last=None)
    save(r)
    return view(r, u["id"])


@app.post("/api/a/back")
def a_back(b: Code, x_init: str = Header("")):
    u = auth(x_init)
    r = a_room(b.code, u["id"])
    if r["phase"] == "vote":
        r.update(phase="bracket", cur=None, votes={}, locks={}, clash=None, clashes=0)
        save(r)
    return view(r, u["id"])


@app.post("/api/a/vote")
def a_vote(b: APickIn, x_init: str = Header("")):
    u = auth(x_init)
    r = a_room(b.code, u["id"])
    if r["phase"] != "vote":
        raise HTTPException(400, "Сейчас не голосуем")
    m = r["bracket"][r["cur"][0]][r["cur"][1]]
    if b.pick not in (m[0], m[1]):
        raise HTTPException(400, "Выберите один из двух треков")
    r["votes"][u["id"]] = b.pick
    r["locks"][u["id"]] = False  # смена выбора снимает подтверждение
    save(r)
    return view(r, u["id"])


@app.post("/api/a/lock")
def a_lock(b: Code, x_init: str = Header("")):
    u = auth(x_init)
    r = a_room(b.code, u["id"])
    if r["phase"] != "vote" or r["votes"].get(u["id"]) is None:
        raise HTTPException(400, "Сначала выберите трек")
    r["locks"][u["id"]] = True
    ids = [p["id"] for p in r["players"]]
    if all(r["locks"].get(i) for i in ids):
        va, vb = [r["votes"][i] for i in ids]
        ri, j = r["cur"]
        if va == vb:  # выбрали одно и то же: трек проходит дальше
            m = r["bracket"][ri][j]
            m[2] = va
            a_propagate(r["bracket"])
            r.update(last=dict(r=ri, j=j, w=va, l=m[1] if m[0] == va else m[0]), cur=None, votes={}, locks={}, clash=None, clashes=0)
            if ri == len(r["bracket"]) - 1:
                r.update(champ=va, phase="finished", over=True)
            else:
                r["phase"] = "bracket"
        else:  # разошлись: показываем оба выбора и голосуем заново, попыток без ограничения
            r.update(clash={i: p for i, p in zip(ids, (va, vb))}, clashes=r["clashes"] + 1, votes={}, locks={})
    save(r)
    return view(r, u["id"])


@app.post("/api/a/top")
def a_top(b: TopIn, x_init: str = Header("")):
    u = auth(x_init)
    r = a_room(b.code, u["id"])
    if r["phase"] != "rank":
        raise HTTPException(400, "Сейчас не расставляем топ")
    if sorted(b.order) != list(range(len(r["tracks"]))):
        raise HTTPException(400, "Нужно расставить все треки")
    r["tops"][u["id"]] = b.order
    r["done"][u["id"]] = True
    if all(r["done"].get(p["id"]) for p in r["players"]):
        r.update(phase="finished", over=True)
    save(r)
    return view(r, u["id"])


@app.post("/api/a/untop")
def a_untop(b: Code, x_init: str = Header("")):
    """Передумал: вернуть свой топ на редактирование, пока друг не закончил."""
    u = auth(x_init)
    r = a_room(b.code, u["id"])
    if r["phase"] == "rank":
        r["done"][u["id"]] = False
        save(r)
    return view(r, u["id"])


@app.post("/api/a/new")
def a_new(b: Code, x_init: str = Header("")):
    """Другой альбом: возвращаемся в лобби."""
    u = auth(x_init)
    r = a_room(b.code, u["id"])
    if r["phase"] == "finished" and r["players"][0]["id"] == u["id"]:
        r.update(ablank(r["code"]), players=r["players"], gid=r["gid"])
        save(r)
    return view(r, u["id"])


# ---------- «Караоке»: поём/читаем текст под трек, записываем голоса, слушаем итог ----------
R_COUNT = 6  # секунд от нажатия «Готов» у обоих до старта (на экране идёт обратный отсчёт)
R_MAXLEN = 300  # запись идёт до конца трека, но не дольше 5 минут
R_MAX_BYTES = 5_000_000  # запись (~96 кбит/с) за 300 с весит около 3,6 МБ
INST_W = ("instrumental", "инструментал", "karaoke", "караоке", "минус", "backing track", "без вокала", "no vocal", "playback", "minus")
BAD_W = ("cover", "кавер", "remix", "ремикс", "reaction", "реакци", "tutorial", "lesson", "урок", "live", "концерт", "nightcore", "slowed", "sped up", "speed up", "8d", "mashup", "piano", "guitar", "gitar")
_YTM = None


def rblank(code):
    return dict(code=code, game="read", players=[], phase="lobby", gid=0, track=None, cands=None, orig=None, inst=None, len=R_MAXLEN, mode="orig", lyrics=None, solo=False,
                ready={}, t0=0, recs={}, done={}, over=False, round=0, inst_dl=None, inst_err=None)


# Минусы храним на диске (не в Supabase — base64 в JSON отваливается по размеру/таймауту).
_INST_DIR = os.path.join(tempfile.gettempdir(), "volna_inst")
os.makedirs(_INST_DIR, exist_ok=True)
_INST_MIME = {"m4a": "audio/mp4", "mp4": "audio/mp4", "webm": "audio/webm", "opus": "audio/webm",
              "mp3": "audio/mpeg", "ogg": "audio/ogg", "wav": "audio/wav"}


def _inst_paths(code: str, vid: str):
    """Префикс файлов для комнаты+vid. Ищем любой существующий audio.* """
    base = os.path.join(_INST_DIR, f"{code}_{vid}")
    for ext in ("m4a", "webm", "mp3", "opus", "mp4", "ogg", "wav"):
        pth = f"{base}.{ext}"
        if os.path.isfile(pth) and os.path.getsize(pth) > 1000:
            return pth, _INST_MIME.get(ext, "audio/mp4")
    return f"{base}.m4a", "audio/mp4"


def _set_inst_dl(code: str, vid: str, status: str, err: str = ""):
    try:
        r = load(code)
        if r and r.get("game") == "read" and (r.get("inst") or {}).get("vid") == vid:
            r["inst_dl"] = status
            r["inst_err"] = (err or "")[:300] if status == "err" else None
            save(r)
    except Exception as e:
        print(f"INST status save FAIL {code}: {e}", flush=True)



def _write_cookies_file():
    """Cookies для yt-dlp.
    1) YTDLP_COOKIES_FILE / /etc/secrets/*.txt
    2) YTDLP_COOKIES_B64
    3) YTDLP_COOKIES
    """
    candidates = []
    env_path = (os.getenv("YTDLP_COOKIES_FILE") or "").strip()
    if env_path:
        candidates.append(env_path)
    candidates += [
        "/etc/secrets/cookies.txt",
        "/etc/secrets/youtube_cookies.txt",
        "/etc/secrets/ytdlp_cookies.txt",
    ]
    for cpath in candidates:
        if cpath and os.path.isfile(cpath) and os.path.getsize(cpath) > 50:
            # /etc/secrets на Render read-only, yt-dlp может пытаться обновить cookiefile → копируем
            dest = os.path.join(_INST_DIR, "_cookies.txt")
            try:
                with open(cpath, "rb") as src, open(dest, "wb") as dst:
                    dst.write(src.read())
                print(f"INST cookies: файл {cpath} → {dest} ({os.path.getsize(dest)}b)", flush=True)
                return dest
            except Exception as e:
                print(f"INST cookies copy FAIL {cpath}: {e}", flush=True)
                return cpath  # на крайний случай

    raw_b64 = (os.getenv("YTDLP_COOKIES_B64") or "").strip()
    # убрать случайные пробелы/переносы из env
    if raw_b64:
        raw_b64 = "".join(raw_b64.split())
    raw = (os.getenv("YTDLP_COOKIES") or "").strip()
    body = ""
    if raw_b64:
        try:
            body = base64.b64decode(raw_b64).decode("utf-8", errors="replace")
        except Exception as e:
            print(f"INST cookies B64 decode FAIL: {e}", flush=True)
            body = ""
    elif raw:
        body = raw
    if not body or len(body) < 50:
        print("INST cookies: нет Secret File / YTDLP_COOKIES_B64 / YTDLP_COOKIES", flush=True)
        return None

    # пишем как есть (только нормализуем переносы), без переразбора полей — иначе ломается LOGIN_INFO
    body = body.replace("\r\n", "\n").replace("\r", "\n")
    if "\t" not in body and ".youtube.com" in body:
        # Render схлопнул табы в пробелы — грубо восстановим 7 полей
        fixed = []
        for line in body.split("\n"):
            if not line.strip() or line.startswith("#"):
                fixed.append(line)
                continue
            parts = line.split()
            if len(parts) >= 7:
                fixed.append("\t".join(parts[:6] + [" ".join(parts[6:])]))
            else:
                fixed.append(line)
        body = "\n".join(fixed)

    path = os.path.join(_INST_DIR, "_cookies.txt")
    with open(path, "w", encoding="utf-8") as cf:
        if not body.lstrip().startswith("#"):
            cf.write("# Netscape HTTP Cookie File\n")
        cf.write(body if body.endswith("\n") else body + "\n")
    n = sum(1 for line in body.split("\n") if line.strip() and not line.strip().startswith("#"))
    has_tab = "\t" in body
    print(f"INST cookies: записано ~{n} строк, tabs={has_tab} → {path}", flush=True)
    return path


def _dl_inst_worker(code: str, vid: str, gid: int):
    """Фоновая загрузка минуса через yt-dlp → файл на диске."""
    try:
        from yt_dlp import YoutubeDL
        path, _ = _inst_paths(code, vid)
        if os.path.isfile(path) and os.path.getsize(path) > 1000:
            _set_inst_dl(code, vid, "ok")
            print(f"INST DL cache hit {code} {vid}", flush=True)
            return

        cookiefile = _write_cookies_file()
        print(f"INST cookies path={cookiefile!r} exists={bool(cookiefile and os.path.isfile(cookiefile))}", flush=True)

        outtmpl = os.path.join(_INST_DIR, f"{code}_{vid}.%(ext)s")
        url = f"https://www.youtube.com/watch?v={vid}"
        # несколько стратегий: cookies + разные player_client
        attempts = [
            ["android", "ios", "web"],
            ["web", "mweb"],
            ["tv", "android"],
            ["ios"],
        ]
        last_err = None
        for clients in attempts:
            opts = {
                "format": "bestaudio/best",
                "outtmpl": outtmpl,
                "quiet": True,
                "no_warnings": True,
                "noprogress": True,
                "socket_timeout": 60,
                "retries": 3,
                "fragment_retries": 3,
                "extractor_args": {"youtube": {"player_client": clients}},
            }
            if cookiefile:
                opts["cookiefile"] = cookiefile
            print(f"INST try clients={clients} cookie={bool(cookiefile)}", flush=True)
            try:
                with YoutubeDL(opts) as ydl:
                    ydl.download([url])
                path, mime = _inst_paths(code, vid)
                if os.path.isfile(path) and os.path.getsize(path) > 1000:
                    size = os.path.getsize(path)
                    _set_inst_dl(code, vid, "ok")
                    print(f"INST DL ok {code} {vid} {size}b {mime} clients={clients}", flush=True)
                    return
            except Exception as e:
                last_err = e
                print(f"INST try FAIL clients={clients}: {type(e).__name__}: {str(e)[:180]}", flush=True)
                # подчистить частичный файл
                for ext in ("m4a", "webm", "mp3", "opus", "mp4", "ogg", "part", "ytdl"):
                    pth = f"{os.path.join(_INST_DIR, f'{code}_{vid}')}.{ext}"
                    if os.path.isfile(pth):
                        try:
                            os.remove(pth)
                        except OSError:
                            pass

        raise last_err or RuntimeError("yt-dlp не создал файл")
    except Exception as e:
        msg = f"{type(e).__name__}: {str(e)[:400]}"
        print(f"INST DL FAIL {code} {vid}: {msg}", flush=True)
        low = str(e).lower()
        if "sign in" in low or "not a bot" in low or "confirm you" in low:
            human = "YouTube: Sign in to confirm you're not a bot. Cookies не приняты с IP Render или протухли. " + msg
        elif "cookie" in low or "read-only" in low:
            human = "Ошибка cookies: " + msg
        elif "format is not available" in low or "requested format" in low:
            human = "Нет аудиоформата у этого видео. Выбери другую версию минуса. " + msg
        elif "403" in low or "forbidden" in low:
            human = "YouTube 403 Forbidden. Нужны свежие cookies. " + msg
        else:
            human = msg
        _set_inst_dl(code, vid, "err", human)


def start_inst_dl(r):
    """Запускает фоновую загрузку минуса, если ещё не запущена для этого vid."""
    inst = r.get("inst") or {}
    vid = inst.get("vid") or ""
    if not vid:
        return
    # уже есть файл — сразу ok
    path, _ = _inst_paths(r["code"], vid)
    if os.path.isfile(path) and os.path.getsize(path) > 1000:
        if r.get("inst_dl") != "ok":
            r["inst_dl"] = "ok"
            save(r)
        return
    if r.get("inst_dl") == "pending":
        return
    r["inst_dl"] = "pending"
    save(r)
    t = threading.Thread(target=_dl_inst_worker, args=(r["code"], vid, r.get("gid", 0)), daemon=True)
    t.start()


def yt_id(s):
    """Достаёт id видео из ссылки YouTube или из голого id."""
    s = (s or "").strip()
    m = re.search(r"(?:v=|youtu\.be/|embed/|shorts/|/v/)([\w-]{11})", s) or re.fullmatch(r"([\w-]{11})", s)
    return m.group(1) if m else ""


def r_words(s):
    return [w for w in re.sub(r"[^\w]+", " ", (s or "").lower()).split() if len(w) >= 2]


def r_clean_title(t):
    """«Song (feat. X) - Remastered 2011» -> «Song»: скобки и хвосты после дефиса мешают сравнению названий."""
    t = re.sub(r"[\(\[].*?[\)\]]", " ", t or "")
    return re.sub(r"\s+[-–—]\s+.*$", "", t).strip()


def r_cand(x):
    d = x.get("duration_seconds")
    if not d and x.get("duration"):
        try:
            d = 0
            for p in str(x["duration"]).split(":"):
                d = d * 60 + int(p)
        except ValueError:
            d = 0
    th = x.get("thumbnails") or []
    return dict(vid=x.get("videoId") or "", title=(x.get("title") or "")[:120], dur=int(d or 0),
                artist=", ".join(a.get("name", "") for a in (x.get("artists") or []) if a.get("name"))[:100],
                thumb=th[-1].get("url", "") if th else "", ty=x.get("resultType") or "")


def r_score(c, tr, dur, inst):
    t = c["title"].lower()
    tt = r_words(r_clean_title(tr["title"]))
    ar = r_words(tr["artist"])
    s = 0.0
    hit = sum(w in t for w in tt) / len(tt) if tt else 0
    s += 3 * hit - (3 if hit < .5 else 0)
    if ar:
        s += 1 * (sum(w in (t + " " + c["artist"].lower()) for w in ar) / len(ar))
    if any(w in t for w in BAD_W):
        s -= 4  # ремиксы, каверы, лайвы и «уроки» — другая аранжировка или темп
    isinst = any(w in t for w in INST_W)
    if inst:
        s += 3 if isinst else -3
    else:
        s += -20 if isinst else 0.5  # в списке оригиналов инструменталов быть не должно
        if c["ty"] == "song":
            s += 1  # «Art Track» от лейбла: чистая студийная версия
    if dur and c["dur"]:
        s += 2 - min(5, abs(c["dur"] - dur) / dur * 12)  # совпадение по длительности важнее всего: другая версия = другой темп
    return s


def track_dur(tr):
    try:
        if str(tr["id"]).startswith("dz"):
            return int(_get(f"https://api.deezer.com/track/{tr['id'][2:]}").get("duration") or 0)
        x = _get("https://itunes.apple.com/lookup", id=tr["id"]).get("results") or []
        return int((x[0].get("trackTimeMillis") or 0) / 1000) if x else 0
    except Exception:
        return 0


def r_lyrics_find(tr, dur, orig_vid=""):
    """Текст песни. Сначала LRCLIB (часто с таймкодами, тогда строки подсвечиваются в такт), потом YouTube Music (просто текст)."""
    title = r_clean_title(tr.get("title"))
    artist = (tr.get("artist") or "").split(",")[0].strip()
    tw = r_words(title)
    try:
        resp = httpx.get("https://lrclib.net/api/search", timeout=6, params=dict(track_name=title, artist_name=artist),
                         headers={"User-Agent": "FastGames/1.0"})
        arr = resp.json() if resp.is_success else []
        best, bs = None, 0.0
        for x in arr if isinstance(arr, list) else []:
            if x.get("instrumental") or not (x.get("syncedLyrics") or x.get("plainLyrics")):
                continue
            xt = r_words(r_clean_title(x.get("trackName")))
            hit = sum(w in xt for w in tw) / len(tw) if tw else 0
            if hit < .6:
                continue
            sc = hit + (2 if x.get("syncedLyrics") else 0)
            if dur and x.get("duration"):
                sc += 2 - min(4, abs(x["duration"] - dur) / 3)  # другая длительность = другая версия, тайминги разъедутся
            if sc > bs:
                best, bs = x, sc
        if best:
            return dict(text=(best.get("syncedLyrics") or best.get("plainLyrics"))[:20000], src="lrclib")
    except Exception as e:
        print(f"LRCLIB FAIL {type(e).__name__}: {str(e)[:120]}", flush=True)
    try:
        if _YTM and orig_vid:
            wp = _YTM.get_watch_playlist(videoId=orig_vid)
            bid = wp.get("lyrics")
            if bid:
                t = (_YTM.get_lyrics(bid) or {}).get("lyrics")
                if t and not isinstance(t, list):
                    return dict(text=str(t)[:20000], src="ytm")
    except Exception as e:
        print(f"YTM lyrics FAIL {type(e).__name__}: {str(e)[:120]}", flush=True)
    return None


def yt_find(tr):
    """Ищем и оригинал, и инструментал под выбранный трек. Каждый список: до 6 кандидатов по оценке."""
    global _YTM
    out = dict(orig=[], inst=[], err="", dur=0)
    try:
        from ytmusicapi import YTMusic
        _YTM = _YTM or YTMusic()
    except Exception as e:
        print(f"YT import FAIL {type(e).__name__}: {str(e)[:120]}", flush=True)
        out["err"] = "Поиск по YouTube недоступен: вставьте ссылки вручную"
        return out
    from concurrent.futures import ThreadPoolExecutor
    q = f"{tr['artist']} {r_clean_title(tr['title'])}".strip()
    jobs = [("o", q, "songs"), ("o", q + " official video", "videos"), ("i", q + " instrumental", "videos"),
            ("i", q + " karaoke", "videos"), ("i", q + " минус", "videos")]

    def run(j):
        try:
            return j[0], _YTM.search(j[1], filter=j[2], limit=10)
        except Exception as e:
            print(f"YT search FAIL {type(e).__name__}: {str(e)[:120]}", flush=True)
            return j[0], None

    with ThreadPoolExecutor(5) as ex:
        res = list(ex.map(run, jobs))
        dur = ex.submit(track_dur, tr).result()
    out["dur"] = dur
    if all(r is None for _, r in res):
        out["err"] = "YouTube не ответил: вставьте ссылки вручную"
        return out
    pools = {"o": {}, "i": {}}
    for k, r in res:
        for x in r or []:
            c = r_cand(x)
            if c["vid"] and c["vid"] not in pools[k]:
                pools[k][c["vid"]] = c
    for k, name, inst in (("o", "orig", False), ("i", "inst", True)):
        ranked = sorted(pools[k].values(), key=lambda c: -r_score(c, tr, dur, inst))
        out[name] = [c for c in ranked if r_score(c, tr, dur, inst) > (-2 if inst else 0)][:6]
    return out


def r_room(code, uid):
    r = room_for(code, uid)
    if r.get("game") != "read":
        raise HTTPException(400, "Эта комната для другой игры")
    return r


def r_expire(r) -> bool:
    if r["phase"] == "record" and time.time() > r["t0"] + r["len"] + 60:  # кто-то пропал: показываем то, что есть
        r.update(phase="review", over=True)
        save(r)
        return True
    return False


def rview(r, uid):
    keys = ("code", "game", "players", "phase", "gid", "track", "cands", "orig", "inst", "len", "mode", "lyrics", "solo", "t0", "over", "recs", "done", "inst_dl", "inst_err")
    v = {k: r.get(k) for k in keys}  # get: в старых комнатах новых полей (mode, lyrics) ещё нет
    v.update(me=uid, link=APP_LINK, round=r["gid"], now=time.time(), kind="songs", count=R_COUNT,
             my_ready=bool(r["ready"].get(uid)), fr_ready=any(v for k, v in r["ready"].items() if k != uid),
             mi=[p["id"] for p in r["players"]].index(uid) if uid in [p["id"] for p in r["players"]] else 0)
    return v


class RTrackIn(Code):
    track: dict


class RPickIn(Code):
    orig: str = ""
    inst: str = ""
    mode: str = "orig"  # под что читаем: "orig" (оригинал со словами) или "inst" (минус); в итоге всегда играет минус
    lyrics: str | None = None


class RSoloIn(Code):
    on: bool = True


class RReadyIn(Code):
    ready: bool = True


def r_pick_obj(r, s, name):
    vid = yt_id(s)
    if not vid:
        return None
    for c in ((r.get("cands") or {}).get(name) or []):
        if c["vid"] == vid:
            return dict(vid=vid, title=c["title"], dur=c["dur"])
    return dict(vid=vid, title="Видео по ссылке", dur=0)


@app.get("/api/time")
def r_time():
    """Время сервера: клиент по нескольким запросам вычисляет расхождение своих часов и стартует запись синхронно с другим игроком."""
    return {"t": time.time()}


@app.post("/api/r/track")
def r_track(b: RTrackIn, x_init: str = Header("")):
    u = auth(x_init)
    r = r_room(b.code, u["id"])
    if r["players"][0]["id"] != u["id"] or r["phase"] not in ("lobby", "pick", "ready"):
        raise HTTPException(400, "Трек выбирает создатель комнаты")
    t = {k: str(b.track.get(k, ""))[:200] for k in ("id", "title", "artist", "thumb", "url")}
    if not t["title"]:
        raise HTTPException(400, "Выберите трек из результатов поиска")
    c = yt_find(t)
    ly = r_lyrics_find(t, c.get("dur") or 0, (c["orig"][0]["vid"] if c.get("orig") else ""))
    r.update(track=t, cands=c, orig=None, inst=None, lyrics=ly, ready={}, phase="pick")
    save(r)
    return view(r, u["id"])


@app.post("/api/r/pick")
def r_pick(b: RPickIn, x_init: str = Header("")):
    u = auth(x_init)
    r = r_room(b.code, u["id"])
    if r["players"][0]["id"] != u["id"] or r["phase"] not in ("pick", "ready"):
        raise HTTPException(400, "Версии выбирает создатель комнаты")
    inst = r_pick_obj(r, b.inst, "inst")
    if not inst:
        raise HTTPException(400, "Выберите инструментал или вставьте ссылку на него")
    mode = "inst" if b.mode == "inst" else "orig"
    orig = r_pick_obj(r, b.orig, "orig")
    if mode == "orig" and not orig:
        raise HTTPException(400, "Выберите оригинал или вставьте ссылку на него (или переключитесь на «Минус»)")
    ly = r.get("lyrics")
    if b.lyrics is not None:
        txt = b.lyrics.strip()[:20000]
        ly = None if not txt else (ly if ly and ly.get("text", "").strip() == txt else dict(text=txt, src="manual"))
    r.update(inst=inst, orig=orig, mode=mode, lyrics=ly, len=R_MAXLEN, ready={}, phase="ready", inst_dl=None, inst_err=None)
    save(r)
    start_inst_dl(r)  # начинаем качать минус сразу после выбора — к концу записи обычно уже готов
    return view(r, u["id"])


@app.post("/api/r/repick")
def r_repick(b: Code, x_init: str = Header("")):
    u = auth(x_init)
    r = r_room(b.code, u["id"])
    if r["players"][0]["id"] == u["id"] and r["phase"] in ("ready", "pick"):
        r.update(phase="pick", ready={}, inst_dl=None, inst_err=None)
        save(r)
    return view(r, u["id"])


@app.post("/api/r/solo")
def r_solo(b: RSoloIn, x_init: str = Header("")):
    """Соло: хозяин комнаты играет один, без друга. Включить можно, пока в комнате один человек и запись не идёт."""
    u = auth(x_init)
    r = r_room(b.code, u["id"])
    if r["players"][0]["id"] != u["id"] or r["phase"] not in ("lobby", "pick", "ready"):
        raise HTTPException(400, "Режим соло включается в начале игры")
    if b.on and len(r["players"]) != 1:
        raise HTTPException(400, "В комнате уже двое")
    r.update(solo=bool(b.on), ready={})
    save(r)
    return view(r, u["id"])


@app.post("/api/r/ready")
def r_ready(b: RReadyIn, x_init: str = Header("")):
    u = auth(x_init)
    r = r_room(b.code, u["id"])
    if r["phase"] != "ready":
        return view(r, u["id"])
    r["ready"][u["id"]] = bool(b.ready)
    if (len(r["players"]) == 2 or (r.get("solo") and len(r["players"]) == 1)) and all(r["ready"].get(p["id"]) for p in r["players"]):
        r.update(phase="record", t0=time.time() + R_COUNT, recs={}, done={})
        start_inst_dl(r)  # параллельно качаем минус файлом, пока поём
    save(r)
    return view(r, u["id"])


@app.post("/api/r/rec")
async def r_rec(request: Request, code: str, lag: float = 0, mime: str = "audio/webm", dur: float = 0, x_init: str = Header("")):
    """Загрузка записи голоса: тело запроса = аудио. Хранится отдельной строкой «КОД~номер игрока»."""
    import base64
    u = auth(x_init)
    r = r_room(code, u["id"])
    body = await request.body()
    if r["phase"] != "record":
        raise HTTPException(400, "Запись сейчас не идёт")
    if not body or len(body) > R_MAX_BYTES:
        raise HTTPException(413, "Запись слишком большая или пустая")
    i = [p["id"] for p in r["players"]].index(u["id"])
    save({"code": f"{r['code']}~{i}", "b": base64.b64encode(body).decode(), "mime": mime[:60]})
    r = r_room(code, u["id"])  # перечитываем: друг мог загрузить запись, пока мы сохраняли свою
    r["recs"][u["id"]] = dict(lag=round(max(-5, min(30, lag)), 3), mime=mime[:60], size=len(body), dur=round(max(0, min(r["len"] + 30, dur)), 2))
    r["done"][u["id"]] = True
    if all(r["done"].get(p["id"]) for p in r["players"]):
        r.update(phase="review", over=True)
    save(r)
    return view(r, u["id"])


@app.get("/api/r/rec")
def r_rec_get(code: str, i: int = 0, x_init: str = Header("")):
    u = auth(x_init)
    r = r_room(code, u["id"])
    if r["phase"] not in ("review", "record") or i not in (0, 1) or i >= len(r["players"]):
        raise HTTPException(404, "Записи нет")
    try:
        resp = http.get(SB_URL, params={"code": "eq." + f"{r['code']}~{i}", "select": "data"})
    except httpx.HTTPError:
        raise HTTPException(502, "База недоступна")
    rows = [] if resp.is_error else resp.json()
    if not rows:
        raise HTTPException(404, "Записи нет")
    d = rows[0]["data"]
    return Response(content=base64.b64decode(d["b"]), media_type=d.get("mime") or "audio/webm", headers={"Cache-Control": "no-store"})


@app.post("/api/r/inst/fetch")
def r_inst_fetch(b: Code, x_init: str = Header("")):
    """Ручной запуск скачивания минуса. Всегда отвечает JSON: {ok, err, size, inst_dl}."""
    u = auth(x_init)
    r = r_room(b.code, u["id"])
    if r["phase"] not in ("review", "record", "ready"):
        return {"ok": False, "err": "Сейчас минус качать нельзя", "size": 0, "inst_dl": r.get("inst_dl")}
    inst = r.get("inst") or {}
    vid = inst.get("vid") or ""
    if not vid:
        return {"ok": False, "err": "Минус не выбран", "size": 0, "inst_dl": None}
    path, mime = _inst_paths(b.code, vid)
    if os.path.isfile(path) and os.path.getsize(path) > 1000:
        _set_inst_dl(b.code, vid, "ok")
        return {"ok": True, "err": "", "size": os.path.getsize(path), "inst_dl": "ok", "mime": mime}
    # сброс прошлого err и качаем синхронно
    try:
        r["inst_dl"] = "pending"
        r["inst_err"] = None
        save(r)
    except Exception:
        pass
    print(f"INST manual fetch {b.code} {vid}", flush=True)
    _dl_inst_worker(b.code, vid, r.get("gid", 0))
    path, mime = _inst_paths(b.code, vid)
    try:
        r2 = load(b.code) or r
    except Exception:
        r2 = r
    if os.path.isfile(path) and os.path.getsize(path) > 1000:
        return {"ok": True, "err": "", "size": os.path.getsize(path), "inst_dl": "ok", "mime": mime}
    return {"ok": False, "err": (r2.get("inst_err") or "yt-dlp не смог скачать").strip(),
            "size": 0, "inst_dl": r2.get("inst_dl") or "err"}


@app.get("/api/r/inst")
def r_inst_get(code: str, x_init: str = Header("")):
    """Скачанный минус (аудиофайл с диска). Если фон ещё не успел — качаем синхронно один раз."""
    u = auth(x_init)
    r = r_room(code, u["id"])
    if r["phase"] not in ("review", "record", "ready"):
        raise HTTPException(404, "Минуса нет")
    inst = r.get("inst") or {}
    vid = inst.get("vid") or ""
    if not vid:
        raise HTTPException(404, "Минус не выбран")
    path, mime = _inst_paths(code, vid)
    if not (os.path.isfile(path) and os.path.getsize(path) > 1000):
        # фоновая загрузка не успела / упала — пробуем скачать сейчас (в review это ок)
        print(f"INST on-demand start {code} {vid}", flush=True)
        try:
            _dl_inst_worker(code, vid, r.get("gid", 0))
        except Exception as e:
            print(f"INST on-demand FAIL: {e}", flush=True)
        path, mime = _inst_paths(code, vid)
    if not (os.path.isfile(path) and os.path.getsize(path) > 1000):
        # перечитаем комнату — воркер мог записать inst_err
        try:
            r2 = load(code) or r
        except Exception:
            r2 = r
        err = (r2.get("inst_err") or "").strip()
        if r2.get("inst_dl") == "pending":
            raise HTTPException(404, "Минус ещё качается, подождите")
        raise HTTPException(404, err or "yt-dlp не смог скачать минус (часто нужны YTDLP_COOKIES)")
    with open(path, "rb") as fh:
        body = fh.read()
    return Response(content=body, media_type=mime,
                    headers={"Cache-Control": "no-store", "Content-Disposition": "inline",
                             "Content-Length": str(len(body))})


@app.post("/api/r/skip")
def r_skip(b: Code, x_init: str = Header("")):
    """Друг пропал, а своя запись уже загружена: переходим к прослушиванию без него."""
    u = auth(x_init)
    r = r_room(b.code, u["id"])
    if r["phase"] == "record" and r["done"].get(u["id"]):
        r.update(phase="review", over=True)
        save(r)
    return view(r, u["id"])


@app.post("/api/r/back")
def r_back(b: Code, x_init: str = Header("")):
    """Отмена записи или «ещё раз» тот же трек: возвращаемся к выбору готовности."""
    u = auth(x_init)
    r = r_room(b.code, u["id"])
    if r["phase"] in ("record", "review"):
        r.update(phase="ready", ready={}, recs={}, done={}, t0=0, over=False, gid=r["gid"] + 1)
        # inst_dl оставляем: минус уже скачан, можно переиспользовать
        save(r)
    return view(r, u["id"])


@app.post("/api/r/new")
def r_new(b: Code, x_init: str = Header("")):
    u = auth(x_init)
    r = r_room(b.code, u["id"])
    if r["players"][0]["id"] == u["id"] and r["phase"] != "lobby":
        r.update(phase="lobby", track=None, cands=None, orig=None, inst=None, lyrics=None, ready={}, recs={}, done={}, t0=0, over=False, gid=r["gid"] + 1, inst_dl=None, inst_err=None)
        save(r)
    return view(r, u["id"])


app.mount("/", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static"), html=True))
