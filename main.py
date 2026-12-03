import asyncio
import email
import email.header
import email.utils
import html
import imaplib
import json
import logging
import os
import random
import re
import struct
import sys
import time
import traceback
from datetime import date, datetime, timedelta
from urllib.parse import unquote

import httpx

CONFIG = json.load(open(sys.argv[1]))
STATE = os.environ.get("STATE_DIRECTORY", ".") + "/state.json"
LINKS = os.environ.get("LINKS", "http://127.0.0.1:8891/links")
PULSE = "https://pulse.mirea.ru"
ENTRY = PULSE + "/api/auth/login"
REMEMBER = {"redirectUri": PULSE, "rememberMe": "True"}
LINK = re.compile(r"https://pulse\.mirea\.ru/lessons/visiting-logs/selfapprove\?token=([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})")
AGENT = "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{}.0.0.0 Mobile Safari/537.36"
CHROME = [153, 156, 157, 158]
GRPC = {
    "Content-Type": "application/grpc-web+proto",
    "x-grpc-web": "1",
    "x-requested-with": "XMLHttpRequest",
    "pulse-app-type": "pulse-app",
    "pulse-app-version": "1.10.0+11135",
}
SERVICES = [
    "https://pulse.mirea.ru/api/auth/login?redirectUri=/",
    "https://sso.mirea.ru/realms/mirea/.well-known/openid-configuration",
    "https://lk.mirea.ru/",
    "https://online-edu.mirea.ru/",
]
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
ATTEND = {1: "✗", 2: "✓", 3: "~"}
MARKS = {"Удовлетворительно": "3", "Хорошо": "4", "Отлично": "5"}
REASONS = {
    1: "неверный или протухший токен",
    2: "ожидание подтверждения",
    3: "не записан на занятие",
    4: "журнал в архиве",
    5: "не прошёл турникет",
    6: "уважительное отсутствие",
    7: "нарушение распорядка",
}

logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("pulsar")

users = CONFIG["users"].split()
admin = users[0]
mailboxes = CONFIG.get("imap", {})
state = {"sessions": {}, "creds": {}, "agents": {}, "marks": {}, "last": "", "updated": 0, "build": "", "pin": {"chat": None, "thread": None, "message": None}}
if os.path.exists(STATE):
    state |= json.load(open(STATE))
locks = {user: asyncio.Lock() for user in users}
waiting = {}
resume = {}
notified = {}
reminded = {}
reported = {}
changed = asyncio.Event()
tg = httpx.AsyncClient(base_url=f"https://api.telegram.org/bot{CONFIG['token']}", timeout=70)


class Expired(Exception):
    pass


class Down(Exception):
    pass


class Failed(Exception):
    pass


class Unexpected(Exception):
    pass


def save():
    with open(STATE, "w") as f:
        json.dump(state, f)


def text_of(message):
    return (message.get("text") or "").strip()


def explain(error):
    if isinstance(error, Expired):
        return "✗ обновите сессию", ""
    if isinstance(error, Down):
        return "✗ сервисы мирэа недоступны", str(error)
    if isinstance(error, (Failed, Unexpected)):
        return "✗ ошибка", str(error)
    return "✗ ошибка", "".join(traceback.format_exception(error))


def keyboard(user):
    marks = "отметки: вкл" if state["marks"].get(user) else "отметки: выкл"
    return {"keyboard": [["расписание", "проходы", "брс"], [marks, "статус", "логин"]], "resize_keyboard": True, "is_persistent": True}


async def telegram(method, **params):
    for pause in (1, 3, 10, 30, 0):
        try:
            res = await tg.post("/" + method, json=params)
        except httpx.TransportError as error:
            problem = repr(error)
        else:
            if res.status_code != 429 and res.status_code < 500:
                body = res.json()
                if not body["ok"]:
                    raise Failed(f"telegram {method}: {body['description']}")
                return body["result"]
            problem = f"http {res.status_code}"
        log.warning("telegram %s: %s", method, problem)
        await asyncio.sleep(pause)
    raise Failed(f"telegram {method}: {problem}")


async def send(user, text, detail="", markup=None):
    body = html.escape(text)
    if detail:
        body += "\n<blockquote expandable>" + html.escape(detail[-3000:]) + "</blockquote>"
    try:
        await telegram("sendMessage", chat_id=user, text=body, parse_mode="HTML", reply_markup=markup or keyboard(user))
    except Exception as error:
        log.warning("send %s: %r", user, error)


async def report(what, user, error):
    if isinstance(error, (Expired, Down, Failed)):
        return
    text = f"✗ {what}: {type(error).__name__}"
    if time.time() - reported.get(text, 0) > 3600:
        reported[text] = time.time()
        await send(admin, text, f"{user}\n{explain(error)[1]}")


async def ask(user, prompt):
    await send(user, prompt, markup={"remove_keyboard": True})
    waiting[user] = asyncio.get_running_loop().create_future()
    try:
        return await asyncio.wait_for(waiting[user], 300)
    except TimeoutError:
        raise Failed("нет ответа за 5 минут")
    finally:
        waiting.pop(user, None)


async def updates():
    offset = 0
    while True:
        try:
            for update in await telegram("getUpdates", offset=offset, timeout=50):
                offset = update["update_id"] + 1
                yield update
        except Exception as error:
            log.warning("getUpdates: %r", error)
            await asyncio.sleep(5)


def varint(n):
    out = bytearray()
    while True:
        out.append(n & 0x7F | (0x80 if n > 0x7F else 0))
        n >>= 7
        if not n:
            return bytes(out)


def enc(number, value):
    if isinstance(value, int):
        return varint(number << 3) + varint(value)
    if isinstance(value, str):
        value = value.encode()
    return varint(number << 3 | 2) + varint(len(value)) + value


def read_varint(data, pos):
    result = shift = 0
    while True:
        byte = data[pos]
        result |= (byte & 0x7F) << shift
        pos += 1
        shift += 7
        if not byte & 0x80:
            return result, pos


def decode(data):
    fields = []
    pos = 0
    while pos < len(data):
        key, pos = read_varint(data, pos)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, pos = read_varint(data, pos)
        elif wire == 2:
            length, pos = read_varint(data, pos)
            value, pos = data[pos:pos + length], pos + length
        else:
            size = {1: 8, 5: 4}[wire]
            value, pos = data[pos:pos + size], pos + size
        fields.append((number, value))
    return fields


def get(message, number):
    return [value for n, value in decode(message) if n == number]


def first(message, number, default=None):
    values = get(message, number)
    return values[0] if values else default


def text(message, number):
    return first(message, number, b"").decode()


def double(message, number):
    return struct.unpack("<d", first(message, number, bytes(8)))[0]


def seconds(message, number):
    return first(first(message, number, b""), 1, 0)


def agent(user):
    if user not in state["agents"]:
        state["agents"][user] = AGENT.format(random.choice(CHROME))
        save()
    return state["agents"][user]


def client(user, cookies):
    jar = httpx.Cookies()
    for cookie, value, domain, path in cookies:
        jar.set(cookie, value, domain=domain, path=path)
    return httpx.AsyncClient(headers={"User-Agent": agent(user)}, cookies=jar, timeout=30, follow_redirects=True)


def cookies_of(http):
    kept = []
    for cookie in http.cookies.jar:
        if not cookie.name.startswith(("AUTH_SESSION_ID", "KC_")):
            kept.append([cookie.name, cookie.value, cookie.domain, cookie.path])
    return kept


def field(page, key):
    found = re.search(r'"%s"\s*:\s*"((?:[^"\\]|\\.)*)"' % key, page)
    if found is None:
        return None
    return json.loads('"' + found.group(1) + '"')


def flag(page, key):
    return re.search(r'"%s"\s*:\s*true' % key, page) is not None


def describe(res):
    lines = [f"{res.request.method} {res.url.host}{res.url.path} {res.status_code}"]
    kind = field(res.text, "pageId")
    if kind is None:
        lines.append(res.text[:1000])
    else:
        lines.append("страница sso: " + kind)
        lines += re.findall(r'"summary"\s*:\s*"[^"]*"', res.text)
        lines += dict.fromkeys(re.findall(r"if\(fieldName === '\w+'\)\{ return '[^']+'; \}", res.text))
    return "\n".join(lines)


async def request(http, method, url, **options):
    try:
        res = await http.request(method, url, **options)
    except httpx.TransportError as error:
        raise Down(f"{method} {httpx.URL(url).host}\n{error!r}")
    if res.status_code >= 500:
        raise Down(describe(res))
    return res


async def rpc(http, service, method, payload=b""):
    frame = b"\x00" + len(payload).to_bytes(4, "big") + payload
    res = await request(http, "POST", f"{PULSE}/rtu_tc.{service}/{method}", content=frame, headers=GRPC)
    if res.status_code == 401 or res.url.host != "pulse.mirea.ru":
        raise Expired()
    if res.status_code != 200 or "grpc" not in res.headers.get("content-type", ""):
        raise Unexpected(describe(res))
    status = res.headers.get("grpc-status")
    message = res.headers.get("grpc-message", "")
    body = b""
    pos = 0
    while pos + 5 <= len(res.content):
        length = int.from_bytes(res.content[pos + 1:pos + 5], "big")
        chunk = res.content[pos + 5:pos + 5 + length]
        if res.content[pos] & 0x80:
            for line in chunk.decode().splitlines():
                key, _, value = line.partition(":")
                if key.strip() == "grpc-status":
                    status = value.strip()
                if key.strip() == "grpc-message":
                    message = value.strip()
        else:
            body += chunk
        pos += 5 + length
    if status == "16":
        raise Expired()
    if status not in (None, "0"):
        raise Unexpected(f"{method}\ngrpc-status: {status}\ngrpc-message: {unquote(message)}")
    return body


async def me(http):
    reply = await rpc(http, "rtu_attend.app.UserService", "GetMeInfo", enc(1, PULSE) + enc(3, 1))
    account = first(reply, 1)
    if account is None:
        raise Expired()
    user = first(account, 1, b"")
    return f"{text(user, 3)} {text(user, 2)}"


async def callback(http, page):
    form = re.search(r'(?i)<form[^>]+action="([^"]+)"', page.text)
    if form is None:
        return None
    action = html.unescape(form.group(1))
    if httpx.URL(action).host != "pulse.mirea.ru":
        return None
    data = {}
    for key, value in re.findall(r'(?i)<input[^>]+name="([^"]+)"[^>]+value="([^"]*)"', page.text):
        data[key] = html.unescape(value)
    return await request(http, "POST", action, data=data)


async def renew(http):
    page = await request(http, "GET", ENTRY, params=REMEMBER)
    if page.url.host == "pulse.mirea.ru":
        return
    if field(page.text, "pageId") is not None:
        raise Expired()
    if await callback(http, page) is None:
        raise Expired()


async def renewing(http, action):
    try:
        return await action(http)
    except Expired:
        await renew(http)
        return await action(http)


async def with_session(user, action):
    async with locks[user]:
        if user not in state["sessions"]:
            raise Expired()
        async with client(user, state["sessions"][user]) as http:
            try:
                return await renewing(http, action)
            except Expired:
                del state["sessions"][user]
                log.info("session %s: expired", user)
                raise
            finally:
                if user in state["sessions"]:
                    state["sessions"][user] = cookies_of(http)
                save()


async def credentials(user):
    mail = await ask(user, "отправьте почту")
    password = await ask(user, "отправьте пароль")
    await tg.post("/deleteMessage", json={"chat_id": user, "message_id": password["message_id"]})
    state["creds"][user] = {"login": text_of(mail), "password": text_of(password)}
    save()


def mailbox_search(imap, since, tag):
    box = imaplib.IMAP4_SSL(imap["host"])
    box.login(imap["user"], imap["password"])
    try:
        for folder in imap["folders"]:
            box.select(folder)
            for number in box.search(None, "UNSEEN", "FROM", "mirea")[1][0].split():
                headers = box.fetch(number, "(BODY.PEEK[HEADER.FIELDS (SUBJECT DATE)])")[1][0][1]
                message = email.message_from_bytes(headers)
                subject = str(email.header.make_header(email.header.decode_header(message["Subject"] or "")))
                sent = email.utils.parsedate_to_datetime(message["Date"]).timestamp()
                found = re.search(r"\b(\d{6})\b.*#(\w+)", subject)
                if found and found.group(2) == tag and sent >= since - 60:
                    box.store(number, "+FLAGS", "\\Seen")
                    return found.group(1)
    finally:
        box.logout()


async def mailbox_code(imap, tag):
    since = time.time()
    for _ in range(36):
        code = await asyncio.to_thread(mailbox_search, imap, since, tag)
        if code:
            return code
        await asyncio.sleep(5)
    raise Failed(f"код #{tag} не пришёл на почту за 3 минуты")


async def email_code(user, tag):
    if user in mailboxes:
        return await mailbox_code(mailboxes[user], tag)
    return text_of(await ask(user, f"код из письма (#{tag})"))


async def submit(http, page, data):
    action = field(page.text, "loginAction")
    if action is None or httpx.URL(action).host != "sso.mirea.ru":
        raise Unexpected("у страницы sso нет адреса формы\n" + describe(page))
    return await request(http, "POST", action, data=data, headers={"Referer": str(page.url)})


async def answer(user, http, page, done):
    kind = field(page.text, "pageId")
    if kind is None:
        after = await callback(http, page)
        if after is None:
            raise Unexpected("неизвестная страница\n" + describe(page))
        return after
    if kind == "qr-login":
        kind = "login"
    if kind in done:
        if kind == "login":
            del state["creds"][user]
            save()
        raise Failed("sso не принял ответ\n" + describe(page))
    if kind == "login":
        done.add(kind)
        creds = state["creds"][user]
        return await submit(http, page, {"username": creds["login"], "password": creds["password"], "credentialId": "", "rememberMe": "on"})
    if kind == "email-code-form":
        done.add(kind)
        code = await email_code(user, field(page.text, "codeId"))
        return await submit(http, page, {"emailCode": code, "login": "true"})
    if kind == "login-max-otp" and flag(page.text, "deliveryPending"):
        await asyncio.sleep(2)
        return await submit(http, page, {"deliveryPoll": "true"})
    if kind == "login-max-otp" and flag(page.text, "showSkip"):
        return await submit(http, page, {"skip": "true"})
    if kind == "login-max-otp":
        done.add(kind)
        code = text_of(await ask(user, "код из max"))
        return await submit(http, page, {"code": code, "login": "true"})
    raise Unexpected("неизвестная страница sso\n" + describe(page))


async def authorize(user, http):
    page = await request(http, "GET", ENTRY, params=REMEMBER)
    done = set()
    for _ in range(20):
        if page.url.host == "pulse.mirea.ru":
            return
        page = await answer(user, http, page, done)
    raise Unexpected("вход не завершился за 20 шагов\n" + describe(page))


async def login(user):
    async with locks[user]:
        if user not in state["creds"]:
            await credentials(user)
        async with client(user, []) as http:
            await authorize(user, http)
            try:
                await me(http)
            except Expired:
                raise Unexpected("pulse не признал сессию после входа")
            state["sessions"][user] = cookies_of(http)
            save()
    reminded.pop(user, None)
    log.info("session %s: started", user)
    return "✓ успешно\nдля обновления сессии повторно используйте 'логин'"


async def student(http):
    reply = await rpc(http, "attendance.api.VisitingLogService", "GetAvailableVisitingLogsOfStudent")
    logs = get(reply, 2)
    if not logs:
        raise Failed("у студента нет журналов посещаемости")
    membership = first(logs[-1], 1, b"")
    return text(membership, 2), text(first(membership, 1, b""), 1)


def lesson_start(entry):
    return seconds(first(entry, 3, b""), 2)


def lesson_line(entry):
    lesson = first(entry, 3, b"")
    start = datetime.fromtimestamp(seconds(lesson, 2))
    parts = [f"{start:%H:%M}"]
    if start < datetime.now():
        attendance = next((number for number, _ in decode(first(entry, 4, b""))), 0)
        parts.append(ATTEND.get(attendance, ""))
    parts.append(text(first(lesson, 5, b""), 2))
    parts.append(text(first(lesson, 4, b""), 2))
    parts.append(", ".join(text(room, 2) for room in get(lesson, 6)))
    return " ".join(part for part in parts if part)


async def schedule(http):
    lines = []
    for offset in range(7):
        day = date.today() + timedelta(days=offset)
        payload = enc(2, enc(1, day.year) + enc(2, day.month) + enc(3, day.day))
        reply = await rpc(http, "attendance.api.LessonService", "GetAvailableLessonsOfVisitingLogs", payload)
        entries = sorted(get(reply, 2), key=lesson_start)
        if entries:
            lines.append(f"\n{WEEKDAYS[day.weekday()]} {day:%d.%m}")
        for entry in entries:
            lines.append(lesson_line(entry))
    return "\n".join(lines).strip() or "пар нет"


async def passes(http):
    _, human = await student(http)
    start = int(datetime.combine(date.today(), datetime.min.time()).timestamp())
    period = enc(1, enc(1, start)) + enc(2, enc(1, start + 86400))
    payload = enc(1, human) + enc(2, period) + enc(3, 1) + enc(5, 2)
    reply = await rpc(http, "rtu_attend.humanpass.HumanPassService", "GetHumanAcsEvents", payload)
    lines = []
    for event in sorted(get(reply, 1), key=lambda event: seconds(event, 2)):
        moment = datetime.fromtimestamp(seconds(event, 2))
        source = text(first(event, 4, b""), 2)
        target = text(first(event, 3, b""), 2)
        lines.append(f"{moment:%H:%M} {source} -> {target}")
    return "\n".join(lines) or "проходов сегодня нет"


def grade_line(title, part):
    rating = first(part, 4, b"")
    if not rating:
        attendance = first(first(part, 2, b""), 2, b"")
        return f"{title}: посещения {first(attendance, 2, 0)} из {first(attendance, 4, 0)}"
    score = double(first(rating, 4, b""), 2)
    borders = []
    for border in get(rating, 3):
        name = text(border, 3)
        borders.append((first(border, 2, 0), MARKS.get(name, name.lower())))
    borders.sort()
    ahead = [(needed, mark) for needed, mark in borders if needed > score]
    if ahead:
        goal = f"до «{ahead[0][1]}» ещё {ahead[0][0] - score:g}"
    else:
        goal = borders[-1][1]
    return f"{title}: {score:g} из {first(rating, 5, 0)}, {goal}, +{double(rating, 7):g} за посещение"


async def grades(http):
    student_id, _ = await student(http)
    reply = await rpc(http, "student.api.StudentService", "GetStudentTermPlansWithDisciplines", enc(1, student_id))
    disciplines = {}
    for plan in get(reply, 1):
        for entry in get(plan, 2) + get(plan, 3):
            disciplines[text(first(entry, 1, b""), 1)] = True
    payload = b"".join(enc(1, discipline) for discipline in disciplines) + enc(2, student_id)
    reply = await rpc(http, "attendance.api.LearnRatingScoreService", "GetAttendancesAndLRSByDisciplinesIds", payload)
    lines = []
    for report in get(reply, 1):
        parts = get(report, 3)
        if parts:
            lines.append(grade_line(text(report, 2), parts[-1]))
    return "\n".join(sorted(lines)) or "дисциплин нет"


REPORTS = {"расписание": schedule, "проходы": passes, "брс": grades}


async def service_line(http, url):
    host = httpx.URL(url).host
    try:
        res = await http.get(url)
    except httpx.HTTPError as error:
        return f"✗ {host} {type(error).__name__}"
    if res.status_code >= 500:
        return f"✗ {host} {res.status_code}"
    return f"✓ {host}"


async def status(user):
    async with httpx.AsyncClient(headers={"User-Agent": agent(user)}, timeout=10) as http:
        lines = await asyncio.gather(*(service_line(http, url) for url in SERVICES))
    try:
        lines.append("✓ сессия: " + await with_session(user, me))
    except Exception as error:
        lines.append(explain(error)[0])
    return "\n".join(lines)


def toggle(user):
    state["marks"][user] = not state["marks"].get(user)
    save()
    return "отметки включены" if state["marks"][user] else "отметки выключены"


async def run(user, command):
    if command == "логин":
        return await login(user)
    if command == "статус":
        return await status(user)
    if command.startswith("отметки"):
        return toggle(user)
    if command in REPORTS:
        return await with_session(user, REPORTS[command])
    if command.startswith("setup") and user == admin:
        return await setup(*map(int, command.split()[1:]))
    return "кнопки снизу"


async def handle(user, message):
    question = waiting.pop(user, None)
    if question is not None and not question.done():
        question.set_result(message)
        return
    command = text_of(message).lower().lstrip("/")
    detail = ""
    try:
        reply = await run(user, command)
    except Exception as error:
        reply, detail = explain(error)
        log.warning("%s %s: %s", user, command.split()[0], f"{reply}\n{detail}".strip())
        if user != admin:
            await report(command.split()[0], user, error)
    await send(user, reply, detail)


async def approve(http, token):
    reply = await rpc(http, "attendance.api.AttendanceService", "SelfApproveAttendanceThroughQRCode", enc(1, token))
    if first(reply, 2) is not None:
        return None, reply
    return first(first(reply, 1, b""), 1, 0), reply


async def mark(user, token):
    if time.time() < resume.get(user, 0):
        return
    resume[user] = time.time() + 60
    pause = 0
    detail = ""
    try:
        reason, reply = await with_session(user, lambda http: approve(http, token))
        if reason is None:
            result = "✓ успешная отметка"
            pause = 120
        elif reason in REASONS:
            result = "✗ неуспешная отметка\n" + REASONS[reason]
            pause = 15 if reason == 5 else 0
        else:
            result = "✗ неуспешная отметка\nнеизвестная причина"
            detail = f"reason: {reason}\nreply: {reply.hex()}"
            await report("отметка", user, Unexpected(detail))
    except Exception as error:
        headline, detail = explain(error)
        result = "✗ неуспешная отметка\n" + headline.removeprefix("✗ ")
        await report("отметка", user, error)
    resume[user] = time.time() + pause
    log.info("mark %s: %s", user, f"{result}\n{detail}".strip())
    last, moment = notified.get(user, ("", 0))
    if result != last or time.time() - moment > 600:
        notified[user] = (result, time.time())
        await send(user, result, detail)


async def links(group):
    while True:
        try:
            async with httpx.AsyncClient(timeout=None) as http, http.stream("GET", LINKS) as res:
                async for line in res.aiter_lines():
                    found = LINK.fullmatch(line.removeprefix("data: "))
                    if not found or found.group() == state["last"]:
                        continue
                    state["last"] = found.group()
                    state["updated"] = int(time.time())
                    save()
                    changed.set()
                    for user in users:
                        if state["marks"].get(user):
                            group.create_task(mark(user, found.group(1)))
        except httpx.HTTPError as error:
            log.warning("links: %r", error)
        await asyncio.sleep(1)


def render():
    text = "кода нет"
    if state["last"]:
        stamp = f'<tg-time unix="{state["updated"]}" format="r">только что</tg-time>'
        text = f'<a href="{state["last"]}">отметиться</a>\n\nобновлено {stamp}'
    return {"text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}


async def publish():
    while True:
        await changed.wait()
        changed.clear()
        if not state["pin"]["message"]:
            continue
        try:
            res = await tg.post("/editMessageText", json={"chat_id": state["pin"]["chat"], "message_id": state["pin"]["message"]} | render())
        except httpx.HTTPError as error:
            log.warning("publish: %r", error)
            continue
        if res.status_code == 429:
            await asyncio.sleep(res.json()["parameters"]["retry_after"])
            changed.set()
        elif not res.is_success:
            log.warning("publish: %s", res.text)


async def setup(chat, thread=None):
    params = {"chat_id": chat} | render()
    if thread:
        params["message_thread_id"] = thread
    sent = await telegram("sendMessage", **params)
    state["pin"] = {"chat": chat, "thread": thread, "message": sent["message_id"]}
    save()
    await telegram("pinChatMessage", chat_id=chat, message_id=sent["message_id"], disable_notification=True)
    return "закрепил"


async def canary():
    async with client(admin, []) as http:
        page = await request(http, "GET", PULSE)
    found = re.search(r'/assets/index-[^"]+\.js', page.text)
    if found is None:
        raise Unexpected("на странице pulse нет index-*.js\n" + describe(page))
    if found.group() == state["build"] or admin not in state["sessions"]:
        return
    lines = ["новая сборка pulse"]
    details = []
    for name, action in REPORTS.items():
        try:
            details.append(await with_session(admin, action))
            lines.append("✓ " + name)
        except Down:
            raise
        except Exception as error:
            headline, detail = explain(error)
            lines.append(f"✗ {name}: " + headline.removeprefix("✗ "))
            details.append(detail)
    state["build"] = found.group()
    save()
    await send(admin, "\n".join(lines), "\n\n".join(details))


async def tick():
    for user in list(state["sessions"]):
        try:
            await with_session(user, me)
        except Exception as error:
            log.info("probe %s: %s", user, type(error).__name__)
            await report("проба", user, error)
    try:
        await canary()
    except Exception as error:
        log.info("canary: %s", type(error).__name__)
        await report("канарейка", admin, error)
    now = datetime.now()
    if not 8 <= now.hour < 22:
        return
    for user in users:
        if state["marks"].get(user) and user not in state["sessions"] and reminded.get(user) != now.date():
            reminded[user] = now.date()
            await send(user, "✗ обновите сессию")


async def watch():
    while True:
        await asyncio.sleep(1800)
        await tick()


async def main():
    async with asyncio.TaskGroup() as group:
        group.create_task(links(group))
        group.create_task(publish())
        group.create_task(watch())
        async for update in updates():
            message = update.get("message") or {}
            user = str(message.get("chat", {}).get("id"))
            if user in users:
                group.create_task(handle(user, message))


if __name__ == "__main__":
    asyncio.run(main())
