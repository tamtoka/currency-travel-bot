from decimal import Decimal, InvalidOperation

import requests


class CurrencyError(Exception):
    pass


class CurrencyAPI:
    BASE_URL = "https://api.exchangerate.host"

    def __init__(self, key):
        self.key = key
        self.use_live = False

    def _get(self, endpoint, **params):
        try:
            response = requests.get(
                f"{self.BASE_URL}/{endpoint}",
                params={"access_key": self.key, **params},
                timeout=10,
            )
            data = response.json(parse_float=Decimal)
            if not isinstance(data, dict):
                raise ValueError
            if data.get("success") is False:
                return data
            response.raise_for_status()
            return data
        except (requests.RequestException, ValueError):
            raise CurrencyError("Сервис курсов недоступен. Попробуйте позже.") from None

    @staticmethod
    def _check(data):
        if data.get("success") is True:
            return
        error = data.get("error", {})
        code = error.get("code") if isinstance(error, dict) else None
        messages = {
            101: "Проверьте ключ сервиса курсов в .env.",
            104: "Лимит запросов к сервису курсов исчерпан.",
            201: "Сервис не поддерживает исходную валюту.",
            202: "Сервис не поддерживает одну из валют.",
        }
        raise CurrencyError(messages.get(code, "Сервис курсов не смог выполнить запрос."))

    def rate(self, source, target):
        if not self.use_live and source != target:
            data = self._get("convert", **{"from": source, "to": target, "amount": 1})
            error = data.get("error")
            if isinstance(error, dict) and (
                str(error.get("code")) == "105" or error.get("type") == "access_restricted"
            ):
                self.use_live = True
            else:
                self._check(data)
                try:
                    return self._positive(data["result"])
                except (KeyError, InvalidOperation, ValueError):
                    raise CurrencyError("Сервис вернул некорректный курс.") from None

        currencies = sorted({source, target} - {"USD"})
        data = self._get("live", **({"currencies": ",".join(currencies)} if currencies else {}))
        self._check(data)
        try:
            base = data.get("source") or data.get("base", "USD")
            if "quotes" in data:
                quotes = {pair[len(base):]: quote for pair, quote in data["quotes"].items()
                          if pair.startswith(base)}
            else:
                quotes = data["rates"]
            source_quote = Decimal(1) if source == base else self._positive(quotes[source])
            target_quote = Decimal(1) if target == base else self._positive(quotes[target])
            return target_quote / source_quote
        except (AttributeError, KeyError, TypeError, InvalidOperation, ValueError):
            raise CurrencyError(f"Курс {source} → {target} отсутствует в ответе сервиса.") from None

    @staticmethod
    def _positive(value):
        number = Decimal(str(value))
        if not number.is_finite() or number <= 0:
            raise ValueError
        return number
