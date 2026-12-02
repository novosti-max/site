"""Публикация в Telegram-каналы (02.12.2026, план «MAX → TG»).

С сервера REG.RU до api.telegram.org не достучаться (проверка 02.12: таймаут), поэтому запросы идут через мост —
nginx на зарубежном сервере Никиты (config.yaml: telegram.api, например https://tg.mtgbots.ru), он передаёт их
в api.telegram.org как есть. Токен бота лежит только в /etc/radar-bot/secrets.json (tg_token), вводится на странице
настройки. В журнал токен не пишется: адрес запроса с токеном вырезается из текста ошибок.

Отправка идёт в отдельном потоке по очереди: публикация во ВК и приём MAX из-за Telegram не задерживаются,
порядок постов в канале сохраняется.
"""
import html, json, logging, queue, re, threading, time

import requests

log = logging.getLogger("radar")

CAPTION_MAX = 1024    # подпись к фото в Telegram
TEXT_MAX = 4096       # обычное сообщение


def split_text(text, limit=TEXT_MAX):
    """Длинный текст — на части по абзацам/строкам, не длиннее limit."""
    text = text.strip()
    parts = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        parts.append(text)
    return parts


class TG:
    def __init__(self, token, api="https://api.telegram.org", timeout=30):
        self.token = token or ""
        self.api = (api or "https://api.telegram.org").rstrip("/")
        self.timeout = timeout
        self.s = requests.Session()

    def hide(self, s):
        s = str(s)
        return s.replace(self.token, "<токен>") if self.token else s

    def call(self, method, data=None, files=None, tries=3):
        last = ""
        for attempt in range(tries):
            try:
                r = self.s.post(f"{self.api}/bot{self.token}/{method}", data=data, files=files, timeout=self.timeout)
                j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            except Exception as e:
                last = self.hide(f"сеть: {type(e).__name__}: {e}")
                time.sleep(2 + attempt * 3)
                continue
            if j.get("ok"):
                return j.get("result")
            code = j.get("error_code") or r.status_code
            desc = j.get("description") or r.text[:120]
            if code == 429:                       # слишком часто — Telegram говорит, сколько ждать
                wait = int(((j.get("parameters") or {}).get("retry_after")) or 5)
                last = f"429 подождать {wait} с"
                time.sleep(min(wait, 60) + 1)
                continue
            if code >= 500:
                last = f"{code} {desc}"
                time.sleep(2 + attempt * 3)
                continue
            raise RuntimeError(self.hide(f"Telegram {method}: {code} {desc}"))
        raise RuntimeError(self.hide(f"Telegram {method}: не получилось после повторов, последний ответ: {last}"))

    def me(self):
        return self.call("getMe", tries=1)

    def chat(self, chat):
        return self.call("getChat", {"chat_id": chat}, tries=1)

    def send(self, chat, text, photos=(), sign=""):
        """Пост: текст и до 4 фото (байты). sign — автоподпись канала в HTML («❗️Радар по всей России - <a href=…>
        Подписаться</a>»), ставится последней строкой. Текст поста экранируется (HTML). Возвращает номер последнего сообщения."""
        photos = [p for p in photos if p][:4]
        text = (text or "").strip()
        sign = (sign or "").strip()
        sign_len = len(re.sub(r"<[^>]+>", "", sign)) + 2 if sign else 0
        tail = ("\n\n" + sign) if sign else ""
        mid = None
        if photos:
            caption = html.escape(text, quote=False) + tail if len(text) + sign_len <= CAPTION_MAX else ""
            base = {"chat_id": chat, "parse_mode": "HTML"}
            if len(photos) == 1:
                res = self.call("sendPhoto", dict(base, caption=caption),
                                files={"photo": ("photo.jpg", photos[0], "image/jpeg")})
                mid = res.get("message_id")
            else:
                media = [{"type": "photo", "media": f"attach://p{i}"} for i in range(len(photos))]
                if caption:
                    media[0]["caption"] = caption
                    media[0]["parse_mode"] = "HTML"
                res = self.call("sendMediaGroup", {"chat_id": chat, "media": json.dumps(media, ensure_ascii=False)},
                                files={f"p{i}": (f"p{i}.jpg", b, "image/jpeg") for i, b in enumerate(photos)})
                mid = (res or [{}])[0].get("message_id")
            if caption or not text:
                return mid
        parts = split_text(text, TEXT_MAX - sign_len - 50)
        for i, part in enumerate(parts):
            body = html.escape(part, quote=False) + (tail if i == len(parts) - 1 else "")
            res = self.call("sendMessage", {"chat_id": chat, "text": body, "parse_mode": "HTML",
                                            "disable_web_page_preview": "true"})
            mid = res.get("message_id")
        return mid


class Sender:
    """Очередь отправки в Telegram в отдельном потоке. put() возвращается сразу."""

    def __init__(self, tg, dry, fetch=None, on_sent=None):
        self.tg, self.dry, self.fetch, self.on_sent = tg, dry, fetch, on_sent
        self.q = queue.Queue(maxsize=200)
        threading.Thread(target=self._loop, name="tg-sender", daemon=True).start()

    def put(self, name, chat, text, photo_urls=(), sign=""):
        if self.dry:
            log.info("[ПРОБНО TG] %s <- %s%s%s", name, text.replace("\n", " / ")[:120],
                     f"  +{len(photo_urls)} фото" if photo_urls else "", "  +подпись" if sign else "")
            return
        try:
            self.q.put_nowait((name, chat, text, list(photo_urls or []), sign))
        except queue.Full:
            log.error("TG: очередь переполнена, пост в %s не отправлен: %s", name, text[:60].replace("\n", " "))

    def _loop(self):
        while True:
            name, chat, text, urls, sign = self.q.get()
            photos = []
            for u in urls[:4]:
                try:
                    photos.append(self.fetch(u) if self.fetch else requests.get(u, timeout=30).content)
                except Exception as e:
                    log.warning("TG: фото для %s не скачалось из MAX: %s", name, e)
            try:
                try:
                    mid = self.tg.send(chat, text, photos, sign)
                except Exception as e:
                    if not photos:
                        raise
                    log.warning("TG: пост с фото в %s не прошёл (%s) — отправляю текстом", name, e)
                    mid = self.tg.send(chat, text, sign=sign)
                log.info("опубликовано в TG %s (сообщение %s)%s: %s", name, mid, f" с фото ({len(photos)})" if photos else "",
                         text.replace("\n", " / ")[:90])
                if self.on_sent:
                    self.on_sent(name, mid, text)
            except Exception as e:
                log.error("ошибка публикации в TG %s: %s", name, self.tg.hide(e))
