from decimal import Decimal, InvalidOperation
import logging
import os
from pathlib import Path
import secrets
import unicodedata

from babel import Locale
from babel.numbers import get_currency_precision, get_territory_currencies
from dotenv import load_dotenv
from telebot import TeleBot
from telebot.types import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup

from current_api import CurrencyAPI, CurrencyError
from database import Database


ROOT = Path(__file__).resolve().parent
PAGE_SIZE = 8
MENU = [
    ("Создать новое путешествие", "newtrip"),
    ("Мои путешествия", "switch"),
    ("Баланс", "balance"),
    ("История расходов", "history"),
    ("Изменить курс", "setrate"),
]


def keyboard(*buttons):
    result = InlineKeyboardMarkup(row_width=1)
    result.add(*(InlineKeyboardButton(title, callback_data=value) for title, value in buttons))
    return result


def normalize(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().replace("ё", "е").split())


RUSSIAN = Locale("ru")
ALIASES = {
    normalize(name): code
    for language in (RUSSIAN, Locale("en"))
    for code, name in language.territories.items()
    if len(code) == 2 and name
}
ALIASES.update({"сша": "US", "турция": "TR", "южная корея": "KR",
                "великобритания": "GB", "оаэ": "AE", "еврозона": "EU"})


def country(text):
    code = ALIASES.get(normalize(text), text.strip().upper())
    currencies = ["EUR"] if code == "EU" else get_territory_currencies(code)
    if not currencies:
        raise ValueError("Укажите название страны или её двухбуквенный код, например Китай или CN.")
    return RUSSIAN.territories.get(code, code), currencies[0]


def positive(text, maximum):
    try:
        value = Decimal(text.strip().replace(" ", "").replace("\xa0", "").replace(",", "."))
        if value.is_finite() and Decimal("0.000000000001") <= value <= maximum:
            return value
    except InvalidOperation:
        pass
    raise ValueError("Введите положительное число, например 100,50.")


def minor_units(code):
    return Decimal(1).scaleb(-get_currency_precision(code))


def money(amount, code):
    value = amount.quantize(minor_units(code))
    return f"{value:,f}".replace(",", " ").replace(".", ",") + f" {code}"


def rate_text(rate, home, local):
    rounded = rate.quantize(Decimal("0.000000000001")).normalize()
    shown = rate if rounded == 0 else rounded
    return f"1 {home} = {shown:f} {local}".replace(".", ",")


class TravelBot:
    def __init__(self, token, api, db):
        self.bot = TeleBot(token, threaded=False)
        self.api = api
        self.db = db
        self.dialogs = {}
        self.actions = {
            "start": self.start,
            "newtrip": self.newtrip,
            "switch": self.trips,
            "balance": self.balance,
            "history": self.history,
            "setrate": self.setrate,
            "cancel": self.start,
        }
        self.bot.register_message_handler(
            self.command, commands=list(self.actions), chat_types=["private"]
        )
        self.bot.register_message_handler(
            self.message, content_types=["text"], chat_types=["private"]
        )
        self.bot.register_callback_query_handler(self.callback, func=lambda _: True)

    def send(self, user, text, buttons=None):
        self.bot.send_message(user, text, reply_markup=buttons)

    def command(self, message):
        name = message.text.split()[0][1:].split("@")[0].lower()
        self.actions.get(name, self.start)(message.from_user.id)

    def start(self, user):
        self.dialogs.pop(user, None)
        self.send(user, "Привет! Это кошелёк для путешествий. Создайте поездку, "
                  "а затем присылайте суммы расходов в валюте назначения. "
                  "В меню можно посмотреть баланс и историю.", keyboard(*MENU))

    def newtrip(self, user):
        self.dialogs[user] = {"step": "origin"}
        self.send(user, "Из какой страны вы выезжаете? Например, Россия. /cancel — отменить.")

    def active(self, user):
        trip = self.db.active(user)
        if trip is None:
            self.send(user, "Сначала создайте путешествие.", keyboard(MENU[0]))
        return trip

    def balance(self, user):
        self.dialogs.pop(user, None)
        if (trip := self.active(user)) is not None:
            self.show_balance(user, trip)

    def show_balance(self, user, trip):
        local_amount = Decimal(trip["balance"])
        home_amount = local_amount / Decimal(trip["rate"])
        self.send(user, f'{trip["origin"]} → {trip["destination"]}\n'
                  f'Остаток: {money(local_amount, trip["local"])} ≈ '
                  f'{money(home_amount, trip["home"])}', keyboard(*MENU))

    def trips(self, user, page=0):
        self.dialogs.pop(user, None)
        rows = self.db.trips(user, page * PAGE_SIZE, PAGE_SIZE + 1)
        if not rows:
            self.send(user, "У вас пока нет путешествий.", keyboard(MENU[0]))
            return
        current = self.db.active(user)
        buttons = []
        for trip in rows[:PAGE_SIZE]:
            mark = "✓ " if current and current["id"] == trip["id"] else ""
            buttons.append((f'{mark}#{trip["id"]} {trip["origin"]} → {trip["destination"]}',
                            f'pick:{trip["id"]}'))
        buttons.extend(self.pages("trips", page, len(rows)))
        self.send(user, "Выберите активное путешествие.", keyboard(*buttons))

    def history(self, user, page=0):
        self.dialogs.pop(user, None)
        trip = self.active(user)
        if trip is None:
            return
        rows = self.db.history(user, trip["id"], page * PAGE_SIZE, PAGE_SIZE + 1)
        title = f'Расходы · {trip["origin"]} → {trip["destination"]}'
        lines = [
            f'{row["created_at"][:16]} UTC · {row["category"]}\n'
            f'{money(Decimal(row["amount"]), trip["local"])} ≈ '
            f'{money(Decimal(row["home_amount"]), trip["home"])}'
            for row in rows[:PAGE_SIZE]
        ]
        text = "\n\n".join([title, *(lines or ["Записей пока нет."])])
        self.send(user, text, keyboard(*self.pages("history", page, len(rows))))

    @staticmethod
    def pages(section, page, size):
        buttons = []
        if page:
            buttons.append(("← Назад", f"{section}:{page - 1}"))
        if size > PAGE_SIZE:
            buttons.append(("Далее →", f"{section}:{page + 1}"))
        return [*buttons, ("Главное меню", "start")]

    def setrate(self, user):
        self.dialogs.pop(user, None)
        trip = self.active(user)
        if trip is not None:
            self.dialogs[user] = {"step": "rate_update", "trip": trip}
            self.send(user, f'Сколько {trip["local"]} дают за 1 {trip["home"]}? '
                      'Введите число или слово «API», чтобы обновить курс.')

    def message(self, message):
        user = message.from_user.id
        text = message.text.strip()
        if text.startswith("/"):
            self.send(user, "Откройте меню командой /start.")
            return
        try:
            state = self.dialogs.get(user)
            if state:
                self.advance(user, state, text)
            else:
                amount_text, _, category = text.partition(" ")
                # Сумму можно отправить отдельно или добавить категорию после пробела.
                try:
                    amount = positive(text, Decimal("1e12"))
                    category = ""
                except ValueError:
                    amount = positive(amount_text, Decimal("1e12"))
                self.offer_expense(user, message.message_id, amount, category)
        except (ValueError, CurrencyError) as error:
            self.send(user, str(error))

    def advance(self, user, state, text):
        step = state["step"]
        if step == "origin":
            origin, home = country(text)
            state.update(step="destination", origin=origin, home=home)
            self.send(user, "В какую страну вы едете? Например, Китай.")
        elif step == "destination":
            destination, local = country(text)
            rate = self.api.rate(state["home"], local)
            nonce = secrets.token_hex(5)
            state.update(step="confirm_rate", destination=destination, local=local,
                         rate=rate, nonce=nonce)
            self.send(user, f'Курс API: {rate_text(rate, state["home"], local)}. Подходит?',
                      keyboard(("Да", f"rate:{nonce}:yes"), ("Нет, введу свой", f"rate:{nonce}:no")))
        elif step == "confirm_rate":
            self.send(user, "Подтвердите курс кнопками под сообщением.")
        elif step == "manual_rate":
            state["rate"] = positive(text, Decimal("1e12"))
            self.ask_budget(user, state)
        elif step == "budget":
            amount = positive(text, Decimal("1e12"))
            if amount != amount.quantize(minor_units(state["home"])):
                raise ValueError("Укажите сумму с точностью до разменной единицы домашней валюты.")
            balance = (amount * state["rate"]).quantize(minor_units(state["local"]))
            if balance == 0:
                raise ValueError("После обмена сумма меньше разменной единицы. Увеличьте бюджет.")
            self.db.create_trip(user, state["origin"], state["destination"], state["home"],
                                state["local"], state["rate"], balance)
            self.dialogs.pop(user)
            self.send(user, "Путешествие создано. Теперь можно присылать суммы расходов.")
            self.show_balance(user, self.db.active(user))
        elif step == "rate_update":
            trip = state["trip"]
            if normalize(text) in {"api", "апи"}:
                rate = self.api.rate(trip["home"], trip["local"])
            else:
                rate = positive(text, Decimal("1e12"))
            self.db.change_rate(user, trip["id"], rate)
            self.dialogs.pop(user)
            self.send(user, "Курс обновлён. " + rate_text(rate, trip["home"], trip["local"]))
            self.show_balance(user, self.db.active(user))
        elif step == "expense":
            self.send(user, "Подтвердите расход кнопками или нажмите /cancel.")

    def ask_budget(self, user, state):
        state["step"] = "budget"
        self.send(user, f'Введите начальный бюджет в {state["home"]}.')

    def offer_expense(self, user, message_id, amount, category):
        trip = self.active(user)
        if trip is None:
            return
        if amount != amount.quantize(minor_units(trip["local"])):
            raise ValueError("Укажите сумму с точностью до разменной единицы местной валюты.")
        home_amount = amount / Decimal(trip["rate"])
        nonce = secrets.token_hex(5)
        self.dialogs[user] = {
            "step": "expense", "nonce": nonce, "trip": trip["id"],
            "event": f"{user}:{message_id}", "amount": amount, "home_amount": home_amount,
            "category": category.strip()[:80] or "Без категории",
        }
        self.send(user, f'{money(amount, trip["local"])} ≈ {money(home_amount, trip["home"])}\n'
                  "Учесть как расход?", keyboard(("Да", f"expense:{nonce}:yes"),
                                                 ("Нет", f"expense:{nonce}:no")))

    def callback(self, call):
        user = call.from_user.id
        if call.message is None or call.message.chat.type != "private" or call.message.chat.id != user:
            self.bot.answer_callback_query(call.id)
            return
        action, *args = (call.data or "").split(":")
        self.bot.answer_callback_query(call.id)
        if action in self.actions:
            self.actions[action](user)
        elif action in {"trips", "history", "pick"} and len(args) == 1 and args[0].isdigit():
            value = int(args[0])
            if action == "trips":
                self.trips(user, value)
            elif action == "history":
                self.history(user, value)
            elif self.db.switch(user, value):
                self.balance(user)
            else:
                self.send(user, "Путешествие не найдено.")
        elif action in {"rate", "expense"} and len(args) == 2:
            self.confirm(user, action, *args)

    def confirm(self, user, action, nonce, decision):
        state = self.dialogs.get(user, {})
        expected = "confirm_rate" if action == "rate" else "expense"
        if state.get("step") != expected or state.get("nonce") != nonce:
            self.send(user, "Эта кнопка устарела. Откройте меню командой /start.")
            return
        if decision not in {"yes", "no"}:
            return
        if action == "rate":
            if decision == "yes":
                self.ask_budget(user, state)
            else:
                state["step"] = "manual_rate"
                self.send(user, f'Сколько {state["local"]} дают за 1 {state["home"]}?')
            return
        if decision == "yes":
            recorded = self.db.expense(user, state["trip"], state["event"], state["amount"],
                                       state["home_amount"], state["category"])
            self.send(user, "Расход записан." if recorded else "Расход уже обработан.")
        else:
            self.send(user, "Расход отменён.")
        self.balance(user)


def main():
    load_dotenv(ROOT / ".env")
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    key = os.getenv("CURRENCY_API_KEY")
    if not token or not key:
        raise SystemExit("Заполните TELEGRAM_BOT_TOKEN и CURRENCY_API_KEY в файле .env.")
    logging.basicConfig(level=logging.INFO)
    app = TravelBot(token, CurrencyAPI(key), Database(ROOT / "travel.sqlite3"))
    commands = [("start", "Главное меню"), *[(action, label) for label, action in MENU],
                ("cancel", "Отменить текущий шаг")]
    app.bot.set_my_commands([BotCommand(name, label) for name, label in commands])
    logging.info("Бот запущен")
    app.bot.infinity_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
