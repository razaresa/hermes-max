# Hermes MAX установлен

1. Перезапустите gateway: `hermes gateway restart`.
2. Найдите бота в MAX по его username и отправьте сообщение.
3. Подтвердите полученный код: `hermes pairing approve max КОД`.
4. Проверьте подключение: `hermes plugins list --plain --no-bundled`.

Токен хранится в `~/.hermes/.env`, а состояние — в `~/.hermes/plugin-data/max`. Обновление Hermes не удаляет плагин.
