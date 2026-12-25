#!/usr/bin/env python3
"""Супер горящие туры из Петербурга и Москвы на двоих. Источник: открытые страницы sletat.ru/hot-tour/.

Запуск: python tours.py             обычный проход (не чаще раза в tours.every_h часов)
        python tours.py --force     пройти сейчас
        python tours.py --selftest  офлайн-проверка на выдуманных данных
Тур считается горящим, если он сильно дешевле нормы (медиана дневных минимумов по стране и классу из нашей истории)
или дешевле жесткого потолка за двоих. «Старой цене» Sletat не верим: она бывает завышена втрое.
"""
import json
import re
import statistics
import sys
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import msg
import watch

ROOT = Path(__file__).parent
BASE = "https://sletat.ru/hot-tour/"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36"
PAGES = {"": "all", "hotel_4/": "4*", "hotel_5/": "5*"}


def fetch(path):
    req = urllib.request.Request(BASE + path, headers={"User-Agent": UA})
    s = urllib.request.urlopen(req, timeout=50).read().decode("utf-8")
    m = re.search(r'__NEXT_DATA__"[^>]*>(.*?)</script>', s, re.S)
    if not m:
        raise RuntimeError("на странице нет данных")
    return json.loads(m.group(1))["props"]["hydrationData"]


def countries(d, c):
    """Доступные страны, кроме тех, где нужна виза в посольстве. Визу смотрим по отметкам самого Sletat."""
    f = d["searchFormStore"]
    alias = {x["id"]: x["alias"] for x in f["availableCountries"] if x.get("isAvailable")}
    return [(alias[x["countryId"]], x["countryName"],
             "🛂 Нужна электронная виза" if x.get("proVisa") else
             "🛂 Виза по прилету, может быть платной" if x.get("isAirportVisa") else "🛂 Виза: не нужна") for x in f["countriesStatistic"]
            if x["countryId"] in alias and alias[x["countryId"]] not in c["skip_countries"]
            and not (x.get("isVisa") or x.get("isShengen"))]


def good(t, c):
    """Полный тур на двоих с перелетом, местами и итоговой ценой, нормальный отель, не пропущенный курорт."""
    stars = re.match(r"([3-5])\*", t.get("categoryName") or "")
    return (t.get("newPrice") and t.get("adultsCount") == 2 and not t.get("kidsAges") and t.get("ticketsIsIncluded")
            and not t.get("hotelsIsInStop") and t.get("fullPriceSuccessCalculate")
            and (stars or (t.get("commonRate") or 0) >= c["min_rate"])
            and not (0 < (t.get("commonRate") or 0) < c["bad_rate"])
            and t["nights"] >= c["min_nights"]
            and not any(r in (t.get("resortName") or "").lower() for r in c["skip_resorts"]))


def run(cfg, data_dir, fetcher=fetch, notify=watch.tg_send, force=False):
    c = cfg["tours"]
    now = watch.now()
    today = now.strftime("%Y-%m-%d")
    path = data_dir / "tours_state.json"
    st = watch.load_json(path, {})
    hist, sent = st.setdefault("hist", {}), st.setdefault("sent", {})
    if not force and st.get("last") and now.timestamp() - st["last"] < c["every_h"] * 3600 - 600:
        print("Туры: еще рано, проверяем раз в", c["every_h"], "ч")
        return []
    jobs, errors, rows = [], [], []
    for alias, name in c["cities"].items():
        try:
            jobs += [(alias, name, *k, p) for k in countries(fetcher(alias + "/"), c) for p in PAGES]
        except Exception as e:
            errors.append(f"{alias}: {type(e).__name__} {str(e)[:80]}")

    def one(j):
        try:
            return j, fetcher(f"{j[0]}/{j[2]}/{j[5]}")["searchStore"]["tours"], None
        except Exception as e:
            return j, [], f"{j[0]}/{j[2]}/{j[5]}: {type(e).__name__} {str(e)[:80]}"

    seen = 0
    with ThreadPoolExecutor(3) as ex:
        for j, tours, err in ex.map(one, jobs):
            if err:
                errors.append(err)
            seen += len(tours)
            for t in tours:
                if good(t, c):
                    # короткие туры дешевле сами по себе, поэтому сравниваем отдельно
                    key = f"{j[0]}|{j[2]}|{PAGES[j[5]]}|{'short' if t['nights'] <= 4 else 'long'}"
                    rows.append((key, j, t))
    low = {}
    for key, j, t in rows:
        low[key] = min(low.get(key, 10 ** 9), t["newPrice"])
    found = {}
    for key, j, t in rows:
        p, cap = t["newPrice"], c["abs_short" if t["nights"] <= 4 else "abs_long"]
        past = [v for d, v in hist.get(key, {}).items() if d != today and d >= c["hist_from"]]
        norm = statistics.median(past) if len(past) >= c["min_days"] else None
        # когда норма известна, потолок без заметной скидки не считается: иначе дешевая страна шлет каждый день
        if not (norm and p <= norm * c["ratio"]) and not (p <= cap and j[2] not in c["norm_only"] and (not norm or p <= norm * c["abs_ratio"])):
            continue
        if p > c["max_price"] and not (norm and p <= norm * c["over_max_ratio"]):
            continue  # дороже потолка за двоих показываем только при исключительной скидке
        ref = norm
        k = f"{j[0]}|{j[2]}|{t['categoryName']}"  # по звездам тура, а не страницы: иначе один тур придет дважды
        prev = sent.get(k)
        if prev and p >= prev["p"] * 0.97:
            continue
        # один и тот же отель попадает и в общий список, и в список по звездам
        uid = (j[0], t["hotelId"], t["departFrom"], t["nights"])
        score = p / (norm or cap)
        if uid not in found or score < found[uid][0]:
            found[uid] = (score, k, j, t, ref)
    best, used = [], set()
    for f in sorted(found.values(), key=lambda x: x[0]):
        if (f[2][0], f[2][2]) not in used:  # одна страна из одного города - один лучший тур
            used.add((f[2][0], f[2][2]))
            best.append(f)
    best = best[: c["max_alerts"]]
    if best and (notify(text(best), html=True) or watch.DRY):
        for _, k, _, t, _ in best:
            sent[k] = {"p": t["newPrice"], "d": today}
    for key, v in low.items():
        h = hist.setdefault(key, {})
        h[today] = min(h.get(today, v), v)
    cut = (now.date() - timedelta(days=c["history_days"])).isoformat()
    st["hist"] = {k: v2 for k, v in hist.items() if (v2 := {d: x for d, x in v.items() if d >= cut})}
    cut = (now.date() - timedelta(days=14)).isoformat()
    st["sent"] = {k: v for k, v in sent.items() if v["d"] >= cut}
    # сбой источника: одно сообщение после суток без данных
    st["fail"] = 0 if seen else st.get("fail", 0) + 1
    if st["fail"] == max(1, 24 // c["every_h"]):
        notify(msg.notice("⚠️", "Туры Sletat не отвечают", "Уже сутки. Пример ошибки: " + (errors[0] if errors else "пустая выдача")), html=True)
    st["last"] = now.timestamp()
    watch.save_json(path, st)
    for e in errors[:5]:
        print("Ошибка туров:", e)
    print(f"Туры: страниц {len(jobs)}, ошибок {len(errors)}, туров {seen}, подходящих {len(rows)}, супер горящих {len(best)}")
    for k in sorted(low, key=low.get)[:6]:
        print("  минимум", k, low[k])
    return best


def text(best):
    out = ["🏝🔥🏝 <b>СУПЕР ГОРЯЩИЙ ТУР</b> 🏝🔥🏝"]
    for ratio, _, j, t, ref in best:
        rate = f" · оценка {t['commonRate']:.1f}" if t.get("commonRate") else ""
        lines = [f"<b>{msg.esc(j[1])} → {msg.esc(j[3])}, {msg.esc(t['resortName'])}</b>",
                 f"📅 {msg.date_short(t['departFrom'])} → {msg.date_short(t['departTo'])}, ночей: {t['nights']}",
                 f"💰 <b>{msg.money(t['newPrice'])}</b> за двоих, с перелетом",
                 f"Обычно от {msg.money(ref)} · скидка {round((1 - ratio) * 100)}%" if ref else "Очень низкая цена для тура на двоих",
                 f"🏨 {msg.esc(t['hotelName'])}, {msg.esc(t['categoryName'])}{rate}",
                 f"🍽 {msg.esc(t.get('mealName') or 'питание не указано')}",
                 j[4],
                 f"🔎 {msg.a(t['hotelSitePath'], 'отель')} · {msg.a(BASE + j[0] + '/' + j[2] + '/' + j[5], 'все горящие туры сюда')}"]
        out.append("\n".join(lines))
    out.append("<i>Горящие туры разбирают быстро: проверьте цену и визу перед оплатой</i>")
    return "\n\n".join(out)


def selftest():
    watch.DRY = True
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    d = Path(tempfile.mkdtemp())
    price = {"v": 100000}
    day = watch.now().date()
    base = dict(adultsCount=2, kidsAges=None, ticketsIsIncluded=True, hotelsIsInStop=False, fullPriceSuccessCalculate=True,
                categoryName="4*", commonRate=8.1, nights=7, hotelId=1, hotelName="Test", mealName="Завтрак",
                departFrom=day.isoformat(), departTo=(day + timedelta(days=7)).isoformat(), hotelSitePath="https://sletat.ru/x/")

    def fake(p):
        if p.count("/") == 1:
            f = lambda i, n, **k: dict(countryId=i, countryName=n, **k)
            return {"searchFormStore": {
                "availableCountries": [dict(id=1, alias="egypt", isAvailable=True), dict(id=2, alias="italy", isAvailable=True)],
                "countriesStatistic": [f(1, "Египет", isAirportVisa=True), f(2, "Италия", isShengen=True)]}}
        assert "italy" not in p, "визовая страна не должна запрашиваться"
        return {"searchStore": {"tours": [
            dict(base, newPrice=price["v"], oldPrice=900000, resortName="Дахаб"),
            dict(base, newPrice=10, oldPrice=1000, resortName="Санкт-Петербург", hotelId=2),
            dict(base, newPrice=10, oldPrice=1000, resortName="Каир", hotelId=3, fullPriceSuccessCalculate=False)]}}

    go = lambda: len(run(cfg, d, fake, force=True))
    assert go() == 0, "большая «старая цена» сама по себе не повод"
    price["v"] = 36000
    assert go() == 2, "ниже потолка: по одному на город"
    assert go() == 0, "повтора нет"
    price["v"] = 33000
    assert go() == 2, "стало дешевле: шлем снова"
    # норма по истории
    s = watch.load_json(d / "tours_state.json", {})
    cfg["tours"]["hist_from"] = "2000-01-01"
    s["sent"] = {}
    s["hist"] = {k: {(day - timedelta(days=i)).isoformat(): 100000 for i in range(1, 9)} for k in s["hist"]}
    watch.save_json(d / "tours_state.json", s)
    price["v"] = 80000
    assert go() == 0, "минус 20% к норме: молчим"
    price["v"] = 60000
    assert go() == 2, "минус 40% к норме: шлем"
    for pr, want in ((120000, 0), (105000, 2)):  # норма 220 000: минус 45% дороже 100к молчим, минус 52% шлем
        s = watch.load_json(d / "tours_state.json", {})
        s["sent"], s["hist"] = {}, {k: {(day - timedelta(days=i)).isoformat(): 220000 for i in range(1, 9)} for k in s["hist"]}
        watch.save_json(d / "tours_state.json", s)
        price["v"] = pr
        assert go() == want, f"тур за {pr}"
    assert run(cfg, d, fake) == [], "чаще интервала не ходим"
    print("selftest ok")


def main():
    if "--selftest" in sys.argv:
        return selftest()
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    try:
        run(cfg, watch.DATA, force="--force" in sys.argv)
    except Exception as e:  # туры не должны ронять остальной бот
        print("Сбой tours:", type(e).__name__, str(e)[:200])


if __name__ == "__main__":
    main()
