# Hermes MAX

Внешний плагин мессенджера [MAX](https://max.ru/) для [Hermes Agent](https://github.com/NousResearch/hermes-agent).

Плагин подключает MAX как полноценный канал связи параллельно с Telegram и другими платформами Hermes. Устанавливается в `~/.hermes/plugins/max-platform`, поэтому не удаляется при обновлении самого агента.

## Возможности

- личные и групповые чаты, ответы и упоминания;
- Markdown, изображения, аудио, видео и документы;
- polling по умолчанию или HTTPS webhook;
- allowlist и штатный pairing Hermes;
- доставка уведомлений и cron-задач в MAX;
- нативные кнопки подтверждения опасных действий;
- кнопки slash-confirm и выбора варианта ответа;
- защита от повторной обработки событий;
- встроенная цепочка Russian Trusted CA для MAX API.

## Требования

- Hermes Agent `0.18+`;
- Python `3.11+` из окружения Hermes;
- Git;
- бот, созданный в кабинете платформы MAX, и его токен.

## Быстрая установка

Запустите от пользователя, под которым работает Hermes:

```bash
hermes plugins install razaresa/hermes-max --enable
hermes gateway restart
```

Во время установки Hermes запросит `MAX_BOT_TOKEN`, скроет ввод и сохранит значение в `~/.hermes/.env`.

Проверка:

```bash
hermes plugins list --plain --no-bundled
```

В списке должен появиться `max-platform enabled`.

## Подключение пользователя

1. Найдите бота в MAX по username, указанному в кабинете платформы MAX.
2. Откройте чат и отправьте любое сообщение.
3. Бот пришлёт pairing-код.
4. На сервере подтвердите его:

```bash
hermes pairing approve max КОД
```

После подтверждения доступ получит только этот пользователь. Не включайте `MAX_ALLOW_ALL_USERS=true` для публичного бота.

Альтернатива pairing — заранее указать разрешённые MAX user ID:

```dotenv
MAX_ALLOWED_USERS=123456789,987654321
MAX_ALLOW_ALL_USERS=false
```

После изменения `~/.hermes/.env` перезапустите gateway:

```bash
hermes gateway restart
```

## Кнопки подтверждения

Для новых запросов Hermes отправляет в MAX кнопки:

- `✅ Один раз`;
- `🧩 На сессию`;
- `♾️ Всегда`;
- `❌ Отказать`.

Нажатие проверяется тем же allowlist/pairing-механизмом. Кнопки относятся к ожидающему действию в памяти процесса, поэтому после перезапуска gateway старый запрос считается устаревшим.

## Cron и уведомления

Чтобы Hermes мог сам отправлять сообщения в MAX, задайте домашний чат:

```dotenv
MAX_HOME_CHANNEL=1234567890
MAX_HOME_CHANNEL_NAME=MAX
```

`MAX_HOME_CHANNEL` — это `chat_id` диалога или группы, а не токен бота. Для доставки одной cron-задачи одновременно в Telegram и MAX у задачи должны быть настроены оба канала назначения.

## Настройки

| Переменная | Назначение | Значение по умолчанию |
| --- | --- | --- |
| `MAX_BOT_TOKEN` | Токен бота MAX | обязательно |
| `MAX_ALLOWED_USERS` | Разрешённые MAX user ID через запятую | пусто |
| `MAX_ALLOW_ALL_USERS` | Разрешить доступ всем | `false` |
| `MAX_HOME_CHANNEL` | Домашний `chat_id` для cron и уведомлений | пусто |
| `MAX_HOME_CHANNEL_NAME` | Название домашнего чата | `MAX` |
| `MAX_TRANSPORT` | `polling` или `webhook` | `polling` |
| `MAX_REQUIRE_MENTION` | Требовать упоминание бота в группе | `true` |
| `MAX_BACKLOG_MODE` | Обработать или пропустить старые события: `process`/`skip` | `process` |
| `MAX_API_BASE_URL` | Базовый URL MAX API | `https://platform-api2.max.ru` |
| `MAX_INBOUND_MAX_MB` | Лимит входящего файла | `25` |

## Ручная настройка токена

Если токен не был введён при установке:

```bash
~/.hermes/plugins/max-platform/scripts/configure-token.sh
hermes gateway restart
```

Скрипт не принимает токен аргументом командной строки и сохраняет `~/.hermes/.env` с правами `0600`.

## Webhook

Polling не требует открытого порта. Для webhook нужен публичный HTTPS reverse proxy:

```dotenv
MAX_TRANSPORT=webhook
MAX_WEBHOOK_URL=https://example.org/max/webhook
MAX_WEBHOOK_SECRET=letters-digits-and-hyphens
MAX_WEBHOOK_HOST=127.0.0.1
MAX_WEBHOOK_PORT=8650
```

Секрет должен содержать 5–256 латинских букв, цифр или дефисов.

## Обновление

```bash
hermes plugins update max-platform
hermes gateway restart
```

Токен и пользовательские данные остаются в `~/.hermes/.env` и `~/.hermes/plugin-data/max`, а не в Git-репозитории плагина.

## Диагностика

Запускайте проверки Python из окружения Hermes:

```bash
cd ~/.hermes/plugins/max-platform
python selfcheck.py
python selfcheck.py --live
python -m unittest discover -s tests -v
```

Для systemd-установки:

```bash
journalctl -u hermes-gateway -n 100 --no-pager
```

## Разработка

Основные файлы:

- `adapter.py` — MAX API, polling/webhook и адаптер Hermes;
- `plugin.yaml` — manifest и переменные окружения;
- `tests/test_adapter.py` — тесты нормализации, отправки и callback-кнопок;
- `selfcheck.py` — офлайн- и live-проверка совместимости.

Перед публикацией изменения должны проходить:

```bash
python selfcheck.py
python -m unittest discover -s tests -v
```

## Лицензия

[MIT](LICENSE)
