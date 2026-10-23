import hashlib, hmac, json, math, os, random, re, time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl
import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from ytmusicapi import YTMusic

BOT_TOKEN = os.getenv("BOT_TOKEN", "")  # пусто = режим разработки без проверки Telegram
APP_LINK = os.getenv("APP_LINK", "")    # например https://t.me/my_bot/volna
SB_URL = os.getenv("SUPABASE_URL", "").rstrip("/") + "/rest/v1/rooms"
SB_KEY = os.getenv("SUPABASE_SERVICE_KEY", "")
http = httpx.Client(timeout=10, headers={"apikey": SB_KEY, "Content-Type": "application/json"})  # ключ sb_secret_... только в apikey
yt = YTMusic(language="ru")
app = FastAPI()

QUOTA, ROUNDS = 1000, 5  # очки для победы и число раундов в обычном режиме
GREEN, ORANGE = 0.4, 1.2  # полуширина зелёной (250) и оранжевой (175) зон на шкале 1–10
SCALES = ("classic", "mood", "energy", "time", "hard", "party", "fame", "old", "cringe", "gym")  # id шкал, подписи в index.html
GRACE = 2  # запас на задержку сети при проверке таймера (сек)


DIFFS = ("easy", "normal", "hard")
ZONES = {"easy": (0.55, 1.5), "normal": (0.4, 1.2), "hard": (0.28, 0.9)}  # обычный режим: (зелёная, оранжевая) полуширина
E_START, E_FLOOR = (0.5, 1.5), (0.18, 0.54)  # бесконечный режим: зоны стартуют широкими и сужаются, но не уже этого минимума
TAU = {"easy": 14, "normal": 8, "hard": 4}  # скорость сужения: чем меньше, тем быстрее зона доходит до минимума


def zones(r):
    """Полуширина зелёной и оранжевой зон для текущего раунда.
    Обычный режим: постоянная, зависит от сложности.
    Бесконечный: зона = минимум + (старт - минимум) * exp(-(раунд-1)/TAU), поэтому сужается плавно и никогда не пропадает."""
    if r["mode"] != "endless":
        return ZONES[r["diff"]]
    k = math.exp(-(r["round"] - 1) / TAU[r["diff"]])
    return tuple(round(f + (st - f) * k, 2) for st, f in zip(E_START, E_FLOOR))


def points(d: float, green: float = GREEN, orange: float = ORANGE) -> int:
    """Зелёная зона 250, оранжевая 175, дальше 0."""
    return 250 if d <= green else 175 if d <= orange else 0


def load(code):
    try:
        resp = http.get(SB_URL, params={"code": "eq." + code, "select": "data"})
    except httpx.HTTPError:
        raise HTTPException(502, "База недоступна")
    if resp.is_error:
        raise HTTPException(502, "База недоступна")
    rows = resp.json()
    return {**blank(code), **rows[0]["data"]} if rows else None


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
    return dict(code=code, players=[], mode="rounds", roles="swap", kind="songs", diff="normal", green=GREEN, orange=ORANGE, scales=["classic"], scale="", phase="lobby", round=0, giver=None,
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
    pool = [x for x in r["scales"] if x != r.get("scale")] or r["scales"]  # одну и ту же шкалу подряд не даём
    r["scale"] = random.choice(pool)
    r["green"], r["orange"] = zones(r)
    r.update(target=round(random.uniform(1 + r["orange"], 10 - r["orange"]), 2), clue=None, guess=None, gained=0, over=False, phase="clue", deadline=None)


def room_for(code, uid):
    r = load(code.upper())
    if not r or uid not in [p["id"] for p in r["players"]]:
        raise HTTPException(404, "Комната не найдена")
    return r


def view(r, uid):
    keys = ("code", "players", "mode", "roles", "kind", "scale", "scales", "phase", "round", "giver", "clue", "guess",
            "gained", "total", "streak", "best", "over", "history", "lives", "lives_max")
    v = {k: r[k] for k in keys}
    v.update(me=uid, link=APP_LINK, green=r["green"], orange=r["orange"], quota=QUOTA, rounds=ROUNDS, timer=r["timer"],
             left=max(0, round(r["deadline"] - time.time())) if r["deadline"] else None)
    if uid == r["giver"] or r["phase"] in ("reveal", "finished"):
        v["target"] = r["target"]  # оценка скрыта от угадывающего до раскрытия
    return v


def finish(r, g):
    """Завершает раунд. g=None — время вышло."""
    gained = 0 if g is None else points(abs(g - r["target"]), r["green"], r["orange"])
    c = r["clue"] or {"title": "Время вышло", "artist": ""}
    r.update(guess=g, gained=gained, total=r["total"] + gained, phase="reveal", deadline=None)
    r["streak"] = r["streak"] + 1 if gained > 0 else 0  # «победа» = положительные очки
    r["best"] = max(r["best"], r["streak"])
    r["history"].append(dict(title=c["title"], artist=c["artist"], target=r["target"], guess=g, gained=gained, scale=r["scale"]))
    if gained <= 0 and r["mode"] == "endless":  # промах (или просроченный ход) стоит жизни
        r["lives"] -= 1
    r["over"] = (r["mode"] == "rounds" and r["round"] >= ROUNDS) or (r["mode"] == "endless" and r["lives"] <= 0)


def expire(r) -> bool:
    """Проверка таймера: вызывается при каждом опросе состояния и при ходах."""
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
    roles: str
    timer: int = 0
    lives: int = 3

class JoinIn(Code):
    create: bool = False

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
        r = blank(code)
        cleanup()
    if u["id"] not in [p["id"] for p in r["players"]]:
        if len(r["players"]) >= 2:
            raise HTTPException(409, "В комнате уже двое")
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
    if r["phase"] == "finished":  # реванш: те же игроки и настройки, новая партия сразу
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


def yt_one(q, kind):
    return [dict(id=x.get("videoId") or x.get("browseId") or "", title=x.get("title", ""),
                 artist=", ".join(a["name"] for a in x.get("artists") or []),
                 thumb=(x.get("thumbnails") or [{}])[-1].get("url", ""), kind=kind)
            for x in yt.search(q, filter=kind, limit=20)]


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
    sources = [("YT", lambda: yt_one(q, kind)), ("DZ", lambda: deezer_one(q, kind))] + [(c, (lambda c=c: itunes_one(q, kind, c))) for c in ("US", "RU", "DE", "GB")]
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
    out.sort(key=lambda x: -score(x, toks))  # устойчивая сортировка: при равенстве YT выше, затем магазины по порядку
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
    c = r["clue"]
    if not c or r["phase"] not in ("guess", "reveal"):
        raise HTTPException(400, "Трек ещё не выбран")
    key = (c.get("kind"), c.get("id"))
    hit = PV.get(key)
    if not hit or time.time() - hit[0] > 600:
        if len(PV) > 200:
            PV.clear()
        hit = PV[key] = (time.time(), find_previews(c))
    return hit[1]


app.mount("/", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static"), html=True))
