#!/usr/bin/env python3
"""Собирает вакансии по аналитике, обновляет site/jobs.json и шлёт новые в Telegram."""
import concurrent.futures as cf
import datetime as dt
import hashlib
import html
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CFG = json.loads((ROOT / "config.json").read_text("utf-8"))
STORE = ROOT / "site" / "jobs.json"
UTC = dt.timezone.utc
NOW = dt.datetime.now(UTC)

ANALYST = re.compile(
    r"аналитик|analyst|analytics"
    # BI без слова «аналитик» берём только вместе с ролью, иначе лезут «BI Group» и продажи
    r"|(?=.*(\bBI\b|tableau|datalens|qlik|visiology))(?=.*(разработчик|developer|engineer|инженер|lead|лид\b|руководител|head|специалист по анализу))"
    , re.I)
BI_TOOLS = re.compile(r"\bBI\b|tableau|datalens|superset|qlik|finebi|visiology", re.I)
EXCLUDE = re.compile(CFG["exclude_title"], re.I)
FOREIGN_OK = re.compile(CFG["foreign_locations_ok"], re.I)
AD = re.compile(r"курс|вебинар|урок|подборк|дайджест|митап|конференц|\?|^как |^топ|статья|ищу работу|резюме", re.I)
JUNIOR = re.compile(r"junior\+?|джун\w*", re.I)
REMOTE = re.compile(r"удал[её]н|remote|дистанцион", re.I)
RELOC = re.compile(r"релокац|relocat|visa support|visa sponsor", re.I)
HYBRID = re.compile(r"гибрид|hybrid", re.I)

CATEGORIES = [
    ("Системный", r"системн\w* .{0,20}аналитик|system\w* analyst"),
    ("Бизнес", r"бизнес.{0,3}аналитик|business.{0,3}(system.{0,3})?analy|\bBA\b"),
    ("Продуктовый", r"продуктов|product|продукта"),
    ("BI", r"\bBI\b|tableau|datalens|qlik|visiology|business intelligence"),
    ("Маркетинг", r"маркет|marketing|growth|\bcrm\b"),
    ("Данные", r"данны|\bdata\b|\bdwh\b|\bsql\b|analytics engineer|дата.?аналитик"),
]


def ssl_context():
    ctx = ssl.create_default_context()
    if not ctx.cert_store_stats()["x509_ca"] and os.path.exists("/etc/ssl/cert.pem"):
        ctx.load_verify_locations("/etc/ssl/cert.pem")
    return ctx


CTX = ssl_context()


def fetch(url, params=None):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; job-digest/1.0)"})
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=20, context=CTX) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if attempt == 2 or e.code < 500 and e.code != 429:
                raise
        except (OSError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(2)


def clean(s):
    s = re.sub(r"<br\s*/?>|</p>|</li>|</div>|</h\d>", "\n", s or "")
    s = html.unescape(re.sub(r"<[^>]+>", "", s)).replace("\xa0", " ").replace("\u200d", "")
    return re.sub(r"\n\s*\n+", "\n", re.sub(r"[ \t]+", " ", s)).strip()


def iso(value):
    """Дата из строки или unix-времени в UTC ISO. Непонятная дата — ошибка, а не «сегодня»."""
    if isinstance(value, (int, float)) or str(value).isdigit():
        d = dt.datetime.fromtimestamp(int(value), UTC)
    else:
        try:
            d = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            d = parsedate_to_datetime(str(value))
    return (d if d.tzinfo else d.replace(tzinfo=UTC)).astimezone(UTC).isoformat(timespec="seconds")


def roles(title, text=""):
    """Все подходящие роли: «Бизнес-аналитик / BI» должен находиться и в «Бизнес», и в «BI»."""
    found = [name for name, rx in CATEGORIES if re.search(rx, title, re.I)]
    if "Данные" in found and "BI" not in found and BI_TOOLS.search(text):
        found.append("BI")
    return found or ["Другая"]


def level(title, hint=""):
    for s in (title, hint):
        if re.search(r"senior|старший|ведущий|lead|head|руководител|главный|principal|director|директор|начальник|сеньор|\bлид\b|тимлид|6\+", s, re.I):
            return "Senior+"
        if re.search(r"middle|мидл|mid-level|midweight", s, re.I):
            return "Middle"
    return ""


def job(source, title, url, date, company="", location="", salary="", text="", hint="", **extra):
    title = re.sub(r"\s+", " ", clean(title)).strip(" .·—-")
    # «Junior / Middle / Senior» подходит: отсекаем только чисто джуновские
    checked = JUNIOR.sub("", title) if re.search(r"middle|senior|мидл|сеньор", title, re.I) else title
    if not ANALYST.search(title) or EXCLUDE.search(checked) or not url.startswith(("https://", "http://")):
        return None
    where = f"{title} {location} {text}"
    return {
        "id": hashlib.sha1(url.encode()).hexdigest()[:14], "title": title[:160], "company": clean(company)[:80],
        "location": clean(location)[:90], "salary": clean(salary)[:60], "url": url, "date": iso(date),
        "source": source, "roles": roles(title, clean(text)), "level": level(title, hint),
        "remote": bool(REMOTE.search(where)), "hybrid": bool(HYBRID.search(where)),
        "relocation": bool(RELOC.search(where)), "text": clean(text)[:320], "small": False, **extra,
    }


# --- источники: каждый возвращает список вакансий ---

def parse_hh(xml, exp, remote):
    out = []
    for it in ET.fromstring(xml).iter("item"):
        desc = clean(it.findtext("description"))
        get = lambda rx: (re.search(rx + r": (.+)", desc) or ["", ""])[1].strip()
        salary = get("месячного дохода")
        j = job("hh.ru", it.findtext("title"), it.findtext("link"), it.findtext("pubDate"),
                get("Вакансия компании"), get("Регион"), "" if "не указан" in salary else salary,
                hint={"between3And6": "middle", "moreThan6": "6+"}.get(exp, ""))
        if j:
            j["exp"] = {"between1And3": "1–3 года", "between3And6": "3–6 лет", "moreThan6": "от 6 лет"}[exp]
            j["remote"] |= remote
            out.append(j)
    return out


def hh(text, exp, remote):
    p = {"text": text, "search_field": "name", "order_by": "publication_time", "experience": exp}
    if remote:
        p["schedule"] = "remote"
    return parse_hh(fetch("https://hh.ru/search/vacancy/rss", p), exp, remote)


def habr(q):
    out = []
    for it in ET.fromstring(fetch("https://career.habr.com/vacancies/rss", {"q": q, "type": "all"})).iter("item"):
        raw, desc = it.findtext("title") or "", clean(it.findtext("description"))
        m = re.search(r"«(.+)»", raw)
        brackets = re.findall(r"\(([^()]*)\)", raw.rpartition("»")[2])
        if re.search(r"#(junior|intern)\b", desc, re.I):
            continue
        city = next((b.split(", от ")[0].split(", до ")[0] for b in brackets if not re.match(r"от |до ", b)), "")
        sal = re.search(r"((?:от|до) [\d ]+.{0,25}?[₽$€])", raw + " " + desc)
        out.append(job("Хабр Карьера", m[1] if m else raw, it.findtext("link"), it.findtext("pubDate"),
                       it.findtext("author") or "", city, sal[1] if sal else "", desc, hint=desc))
    return out


def trudvsem(_):
    since = (NOW - dt.timedelta(days=5)).strftime("%Y-%m-%dT00:00:00Z")
    d = json.loads(fetch("http://opendata.trudvsem.ru/api/v1/vacancies",
                         {"text": "аналитик", "limit": 100, "modifiedFrom": since}))
    out = []
    for v in (d.get("results") or {}).get("vacancies", []):
        v = v["vacancy"]
        exp = (v.get("requirement") or {}).get("experience") or 0
        if int(exp) >= 2:
            out.append(job("Работа России", v["job-name"], v["vac_url"], v.get("date_modify") or v["creation-date"],
                           v["company"].get("name", ""), v["region"].get("name", ""), v.get("salary") or "",
                           f"{v.get('schedule', '')}. {v.get('duty', '')}"))
    return out


def foreign(source, title, url, date, company, loc, salary="", text="", hint=""):
    """Зарубежная удалёнка: берём, если нет жёсткой привязки к неподходящей стране."""
    if loc.strip() and loc.strip().lower() != "remote" and not FOREIGN_OK.search(loc):
        return None
    j = job(source, title, url, date, company, loc or "Весь мир", salary, text, hint)
    if j:
        j["remote"] = True
    return j


def money(lo, hi, cur=""):
    return f"{int(lo):,}–{int(hi):,} {cur}".replace(",", " ").strip() if lo and hi else ""


def himalayas(where, page):
    """where: "worldwide" или код страны, жителей которой берут."""
    p = {"q": "analyst", "page": page, **({"worldwide": "true"} if where == "worldwide" else {"country": where})}
    out = []
    for x in json.loads(fetch("https://himalayas.app/jobs/api/search", p))["jobs"]:
        places = x.get("locationRestrictions") or []
        loc = "Весь мир" if not places else ", ".join(places) if len(places) < 4 else f"{len(places)} стран, включая {where}"
        j = job("Himalayas", x["title"], x["guid"], x["pubDate"], x["companyName"], loc,
                money(x.get("minSalary"), x.get("maxSalary"), x.get("currency") or ""),
                x.get("excerpt", ""), " ".join(x.get("seniority") or []))
        if j:
            j["remote"] = True
            out.append(j)
    return out


def nomads(_):
    d = json.loads(fetch("https://www.workingnomads.com/api/exposed_jobs/"))
    return [foreign("Working Nomads", x["title"], x["url"], x["pub_date"], x["company_name"],
                    x.get("location") or "", text=x.get("description") or "") for x in d]


def arbeitnow(_):
    """Европейские вакансии, обычно с офисом: удалёнку и релокацию определяем только по тексту."""
    d = json.loads(fetch("https://www.arbeitnow.com/api/job-board-api", {"visa_sponsorship": "true"}))
    out = []
    for x in d["data"]:
        j = job("Arbeitnow", x["title"], x["url"], x["created_at"], x["company_name"], x.get("location") or "Европа",
                hint=" ".join(x.get("job_types") or []))
        if j:
            j["remote"] = bool(x.get("remote"))
            j["relocation"] = bool(RELOC.search(clean(x["description"])))
            out.append(j)
    return out


def remotive(_):
    d = json.loads(fetch("https://remotive.com/api/remote-jobs"))
    return [foreign("Remotive", x["title"], x["url"], x["publication_date"], x["company_name"],
                    x.get("candidate_required_location", ""), x.get("salary", ""), x["description"]) for x in d["jobs"]]


def remoteok(_):
    d = json.loads(fetch("https://remoteok.com/api", {"tag": "analyst"}))
    return [foreign("Remote OK", x["position"], x["url"], x["date"], x["company"], x.get("location", ""),
                    money(x.get("salary_min"), x.get("salary_max"), "USD"), x["description"]) for x in d if "position" in x]


def jobicy(_):
    d = json.loads(fetch("https://jobicy.com/api/v2/remote-jobs", {"count": 50, "tag": "analyst"}))
    return [foreign("Jobicy", x["jobTitle"], x["url"], x["pubDate"], x["companyName"], x.get("jobGeo", ""),
                    "", x.get("jobExcerpt", ""), x.get("jobLevel") or "") for x in d.get("jobs", [])]


def wwr(_):
    out = []
    for it in ET.fromstring(fetch("https://weworkremotely.com/remote-jobs.rss")).iter("item"):
        company, _, title = (it.findtext("title") or "").partition(": ")
        out.append(foreign("We Work Remotely", title, it.findtext("link"), it.findtext("pubDate"), company,
                           it.findtext("region") or "", text=it.findtext("description") or ""))
    return out


def number(s):
    m = re.match(r"([\d.]+)\s*([KM]?)", s or "")
    return int(float(m[1]) * {"": 1, "K": 1e3, "M": 1e6}[m[2]]) if m else 0


def split_company(title, lines):
    """«Аналитик в Nekki», «Analyst / OLX», «в X5 — ...», «Компания: Nekki», «Xsolla ищет»."""
    m = re.match(r"(.+?)(?: / | в | at | @ )([A-ZА-ЯЁ0-9«\"].{1,50}|[a-z][A-Za-z]{2,20})$", title)
    if m:
        return m[1], m[2]
    for ln in lines[1:7]:
        m = (re.match(r"Компания: (.+)", ln) or re.match(r"в ([A-ZА-ЯЁ0-9].+?)(?: [—–-] |[.,]|$)", ln)
             or re.match(r"([A-ZА-ЯЁ][\w.&\- ]{1,30}?) ищет ", ln))
        if m and m[1] not in ("Компания", "Команда"):
            return title, m[1][:50]
    return title, ""


def parse_tg(page, channel):
    if 'class="tgme_widget_message_wrap' not in page:
        raise ValueError("канал закрыт или пуст")
    subs = number((re.search(r'counter_value">([^<]*)</span> <span class="counter_type">subscriber', page) or ["", ""])[1])
    out = []
    for block in page.split('<div class="tgme_widget_message_wrap')[1:]:
        post = re.search(r'data-post="([\w/]+)"', block)
        body = re.search(r'<div class="tgme_widget_message_text[^>]*>(.*?)</div>', block, re.S)
        when = re.findall(r'<time datetime="([^"]+)"', block)
        if not (post and body and when):
            continue
        text, url = clean(body[1]), "https://t.me/" + post[1]
        lines = [re.sub(r"^[^\w«#]+", "", x).strip() for x in text.split("\n")]
        lines = [x for x in lines if x]
        if not lines:
            continue
        extra = {"small": 0 < subs <= CFG["small_channel_max_subscribers"]}
        if "дайджест" in text[:60].lower():
            found = [(x, lines[i:i + 2]) for i, x in enumerate(lines) if " / " in x and len(x) < 130]
        else:
            title = next((x for i, x in enumerate(lines[:3])
                          if ANALYST.search(x) and not x.startswith("#")
                          and len(x) < (140 if i == 0 else 80) and not (i and x.endswith("."))), None)
            found = [(title, lines)] if title and not AD.search(title) and ". " not in title else []
        for n, (title, ctx) in enumerate(found):
            title = re.sub(r"https?://\S+|#\w+", "", title).strip(" :|")
            quoted = re.match(r"Требуется «(.+?)»", title)
            title = quoted[1] if quoted else re.sub(r"^(В команду ищем|Ищем|Требуется|Вакансия:?|Позиция:) ", "", title)
            name, company = split_company(title, ctx)
            body_text = "\n".join(ctx[1:])
            if re.search(r"#(junior|intern|стажировка)\b", text, re.I) and len(found) == 1:
                continue
            sal = re.search(r"(?:Зарплата|ЗП|Вилка|Salary)\s*:\s*([^\n]{3,50})|((?:от|до) ?\d[\d  ]*(?:к|000) ?[₽$€])", body_text, re.I)
            loc = re.search(r"(?:Формат|Локация|Location|Город)\s*:\s*([^\n]{3,70})", body_text)
            j = job("@" + channel, name, url + (f"?single&n={n}" if len(found) > 1 else ""), when[-1], company,
                    loc[1] if loc else "", (sal[1] or sal[2]) if sal else "", body_text, hint=text[-120:], **extra)
            if j:
                out.append(j)
    return out


def telegram(channel):
    return parse_tg(fetch("https://t.me/s/" + channel), channel)


def tasks():
    exps = ("between1And3", "between3And6", "moreThan6")
    t = [("hh.ru", hh, (q, e, r)) for q in CFG["hh_queries"] for e in exps for r in (False, True)]
    t += [("Хабр Карьера", habr, (q,)) for q in CFG["habr_queries"]]
    t += [("Himalayas", himalayas, (w, n)) for w in CFG["himalayas_countries"] for n in (1, 2)]
    t += [("Работа России", trudvsem, (0,)), ("Remotive", remotive, (0,)), ("Remote OK", remoteok, (0,)),
          ("Jobicy", jobicy, (0,)), ("We Work Remotely", wwr, (0,)),
          ("Working Nomads", nomads, (0,)), ("Arbeitnow", arbeitnow, (0,))]
    return t + [("@" + c, telegram, (c,)) for c in CFG["telegram_channels"]]


def norm(s):
    return re.sub(r"[\W_]+", "", re.sub(r"\((?:удал|remote|middle|senior)[^)]*\)|\b(ооо|ао|пао|inc|ltd)\b", "", s.lower()))


def merge(old, found):
    """Добавляет новые вакансии к старым, убирая повторы по ссылке и по паре «название + компания»."""
    jobs = {j["id"]: j for j in old}
    pairs = {(norm(j["title"]), norm(j["company"] or j["source"])): j["id"] for j in old}
    limit = (NOW - dt.timedelta(days=CFG["max_age_days_telegram"])).isoformat()
    limit_sites = (NOW - dt.timedelta(days=CFG["max_age_days_sites"])).isoformat()
    fresh = []
    for j in found:
        # сайты показывают только открытые вакансии, а посты в Telegram никто не закрывает
        if j["date"] < (limit if j["source"][0] == "@" else limit_sites):
            continue
        key = (norm(j["title"]), norm(j["company"] or j["source"]))
        same = jobs.get(j["id"]) or jobs.get(pairs.get(key))
        if same:
            same["remote"] |= j["remote"]
            continue
        j["found"] = NOW.isoformat(timespec="seconds")
        # в телефон идут middle/senior, зарубежка и Telegram; «1–3 года» и прочее остаётся на сайте
        j["sent"] = not (j["level"] or j["small"] or j["source"] not in ("hh.ru", "Работа России"))
        jobs[j["id"]] = j
        pairs[key] = j["id"]
        fresh.append(j)
    kept = [j for j in jobs.values() if j["found"] >= limit_sites]
    return sorted(kept, key=lambda j: j["date"], reverse=True), fresh


def collect():
    status, found = {}, []

    def run(t):
        name, fn, args = t
        try:
            return name, [j for j in fn(*args) if j], None
        except Exception as e:  # один сломанный источник не должен ронять остальные
            return name, [], f"{type(e).__name__}: {e}"[:120]

    ts = tasks()
    # hh отдельно и в 3 потока, чтобы не долбить сайт
    with cf.ThreadPoolExecutor(3) as a, cf.ThreadPoolExecutor(10) as b:
        futures = [(a if t[0] == "hh.ru" else b).submit(run, t) for t in ts]
        for f in futures:
            name, jobs, err = f.result()
            s = status.setdefault(name, {"count": 0, "errors": 0, "requests": 0, "error": ""})
            s["requests"] += 1
            s["count"] += len(jobs)
            if err:
                s["errors"] += 1
                s["error"] = err
            found += jobs
    return found, status


# --- уведомления ---

def line(j):
    e = lambda s: html.escape(s, quote=True)
    form = " · ".join(x for x in (
        "удалёнка" if j["remote"] else "гибрид" if j["hybrid"] else "",
        "релокация" if j["relocation"] else "", j["level"] or j.get("exp", ""),
        "" if j["remote"] and REMOTE.search(j["location"]) else j["location"]) if x)
    rows = [f'<b><a href="{e(j["url"])}">{e(j["title"])}</a></b>',
            e(" · ".join(x for x in (j["company"], j["salary"]) if x)), e(form),
            e(j["source"]) + (" · 🤫 небольшой канал" if j["small"] else "")]
    return "\n".join(r for r in rows if r)


def send(token, chat, text):
    data = json.dumps({"chat_id": chat, "text": text, "parse_mode": "HTML",
                       "link_preview_options": {"is_disabled": True}}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data,
                                 {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20, context=CTX):
            return True
    except urllib.error.HTTPError as e:
        print("Telegram отказал:", e.code, e.read().decode("utf-8", "replace")[:200])
    except OSError as e:
        print("Telegram недоступен:", type(e).__name__)
    return False


def notify(jobs, first_run):
    token, chat = os.environ.get("TG_BOT_TOKEN"), os.environ.get("TG_CHAT_ID")
    site = os.environ.get("SITE_URL", "")
    link = f'\n\n<a href="{html.escape(site)}">Открыть сайт</a>' if site else ""
    todo = [j for j in jobs if not j["sent"]]
    if not todo:
        return
    if not token or not chat:
        print(f"Telegram не настроен, ждут отправки: {len(todo)}")
        return
    if first_run or len(todo) > 60:  # не засыпать телефон сотней сообщений
        if send(token, chat, f"Собрал {len(todo)} вакансий по аналитике. Дальше буду присылать только новые.{link}"):
            for j in todo:
                j["sent"] = True
        return
    todo.sort(key=lambda j: (not j["small"], not j["remote"]))
    for i in range(0, len(todo), 8):
        part = todo[i:i + 8]
        head = f"🔔 Новых вакансий: {len(todo)}\n\n" if i == 0 else ""
        if not send(token, chat, head + "\n\n".join(map(line, part)) + link):
            return  # неотправленные уйдут в следующий запуск
        for j in part:
            j["sent"] = True
        time.sleep(1)


def main():
    store = json.loads(STORE.read_text("utf-8")) if STORE.exists() else {"jobs": []}
    found, status = collect()
    jobs, fresh = merge(store["jobs"], found)
    for name, s in status.items():
        print(f"{name:26} вакансий {s['count']:4}  ошибок {s['errors']}/{s['requests']}  {s['error']}")
    print(f"Новых: {len(fresh)}, всего на сайте: {len(jobs)}")
    if status and all(s["errors"] == s["requests"] for s in status.values()):
        sys.exit("Ни один источник не ответил")
    notify(jobs, first_run=not store.get("started"))
    started = store.get("started") or bool(os.environ.get("TG_BOT_TOKEN") and not any(not j["sent"] for j in jobs))
    STORE.write_text(json.dumps({"updated": NOW.isoformat(timespec="seconds"), "started": started, "sources": status, "jobs": jobs},
                                ensure_ascii=False, indent=0), "utf-8")


if __name__ == "__main__":
    main()
