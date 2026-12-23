import datetime as dt
import unittest
from unittest import mock

import collect as c

DAY = c.NOW.isoformat()


def tg(text, subs="3.7K"):
    return (f'<span class="counter_value">{subs}</span> <span class="counter_type">subscribers</span>'
            '<div class="tgme_widget_message_wrap x"><div data-post="chan/5">'
            f'<div class="tgme_widget_message_text js">{text}</div><time datetime="{DAY}"></time></div></div>')


def make(title="Бизнес-аналитик", url="https://a.ru/1", company="Ромашка", source="hh.ru", date=DAY, hint="middle"):
    return c.job(source, title, url, date, company, hint=hint)


class Tests(unittest.TestCase):
    def test_title_filter(self):
        for bad in ("Junior Data Analyst", "Стажёр-аналитик", "Менеджер продаж", "Химик-аналитик", "SOC Analyst"):
            self.assertIsNone(make(bad), bad)
        self.assertEqual(make("Ведущий системный аналитик")["level"], "Senior+")
        self.assertEqual(make("Ведущий системный аналитик")["roles"], ["Системный"])

    def test_mixed_levels_and_news(self):
        self.assertTrue(make("Junior / Middle / Senior Product Analyst"))
        self.assertEqual(c.parse_tg(tg("Рынок растёт. Такой прогноз дают аналитики"), "chan"), [])
        two = [make(company="", url=f"https://a.ru/{i}", source="@x") for i in (1, 2)]
        self.assertEqual(len(c.merge([], two)[0]), 1)

    def test_bi(self):
        self.assertEqual(make("Бизнес-аналитик / BI-аналитик")["roles"], ["Бизнес", "BI"])
        for good in ("BI-разработчик", "Разработчик Power BI", "BI Developer", "Team Lead BI"):
            self.assertEqual(make(good)["roles"], ["BI"], good)
        for bad in ("Агент по недвижимости (партнёры BI Group)", "Специалист технической поддержки, Power BI",
                    "Ведущий менеджер по продажам (BI, DWH)"):
            self.assertIsNone(make(bad), bad)
        self.assertIn("BI", c.job("@x", "Data Analyst", "https://a.ru", DAY, text="Нужен Power BI")["roles"])

    def test_bad_url(self):
        self.assertIsNone(make(url="javascript:alert(1)"))

    def test_telegram_post(self):
        j, = c.parse_tg(tg("Middle Product Analyst в Nekki<br/>Формат: удалённо<br/>SQL"), "chan")
        self.assertEqual((j["title"], j["company"], j["level"], j["remote"], j["small"], j["url"]),
                         ("Middle Product Analyst", "Nekki", "Middle", True, True, "https://t.me/chan/5"))

    def test_telegram_ads_and_big_channel(self):
        self.assertEqual(c.parse_tg(tg("Курс: аналитик данных с нуля"), "chan"), [])
        self.assertFalse(c.parse_tg(tg("Системный аналитик", "70K"), "chan")[0]["small"])

    def test_telegram_closed(self):
        with self.assertRaises(ValueError):
            c.parse_tg("<html></html>", "chan")

    def test_foreign_location(self):
        f = lambda loc: c.foreign("X", "Data Analyst", "https://x.io/1", DAY, "Co", loc)
        self.assertIsNone(f("United States"))
        self.assertTrue(f("Europe") and f(""))

    def test_dedupe_and_age(self):
        old = (c.NOW - dt.timedelta(days=45)).isoformat()
        jobs, fresh = c.merge([], [make(), make(url="https://b.ru/2"), make("BI-аналитик", "https://c.ru", date=old)])
        self.assertEqual((len(jobs), len(fresh)), (1, 1))
        self.assertEqual(c.merge(jobs, [make()])[1], [])

    def test_failed_send_is_retried(self):
        jobs, _ = c.merge([], [make()])
        env = {"TG_BOT_TOKEN": "t", "TG_CHAT_ID": "1"}
        with mock.patch.dict(c.os.environ, env), mock.patch.object(c, "send", return_value=False):
            c.notify(jobs, False)
        self.assertFalse(jobs[0]["sent"])
        with mock.patch.dict(c.os.environ, env), mock.patch.object(c, "send", return_value=True) as s, \
                mock.patch.object(c.time, "sleep"):
            c.notify(jobs, False)
            c.notify(jobs, False)
        self.assertEqual(s.call_count, 1)

    def test_message_is_escaped_and_fits(self):
        j = make("Аналитик <b>&", company="A<script>")
        self.assertNotIn("<script>", c.line(j))
        big = make("Аналитик " + "&" * 200, company="&" * 200)
        plain = c.html.unescape(c.re.sub("<[^>]+>", "", c.line(big)))
        self.assertLess(len(plain) * 8, 4096)


if __name__ == "__main__":
    unittest.main()
