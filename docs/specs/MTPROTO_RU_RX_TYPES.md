# Gate #696 · типы диалога RX

Приёмка фиксирует отдельный результат для RU → RX, RX → RU и чтения. Колонка «проверка» описывает ожидаемое доказательство. До живого прогона его статус не установлен.

| Telegram | Тип Work | Чтение / файл | RU → RX (MTProto) | RX → RU (Bot API) | Проверка |
| --- | --- | --- | --- | --- | --- |
| Message | text | Текст, направление, reply, entities, состояние предпросмотра | sendMessage | sendMessage | Unicode, четыре вида оформления, ссылка, спойлер, ответ |
| MessageMediaPhoto | photo | Вариант изображения из Telegram | sendMedia + uploaded photo | sendPhoto | С подписью и без, скачивание |
| MessageMediaDocument + Video | video / video_note | MP4, длительность, round_message | sendMedia + атрибут Video | sendVideo / sendVideoNote | Отличить обычное и круглое |
| MessageMediaDocument + Audio | voice / audio | Кодек и длительность, название файла | sendMedia + атрибут Audio | sendVoice / sendAudio | OGG/Opus, MP3 и хеш |
| MessageMediaDocument | document | Название, MIME и оригинал | sendMedia + force_file | sendDocument | PDF/TXT и неизвестный MIME, хеш |
| MessageMediaDocument + Animated | animation | Оригинал GIF/MP4 | sendMedia + Animated | sendAnimation | Нативный тип, оригинал |
| MessageMediaDocument + Sticker | sticker | WEBP, TGS, WEBM | sendMedia + Sticker либо существующий документ | sendSticker, ограничения по источнику для TGS/WEBM | Три вида, файл и метаданные |
| grouped_id | album | Идентификатор группы, порядок, выбор по ID | sendMultiMedia | sendMediaGroup | Смешанные фото/видео, набор аудио или документов |
| MessageMediaGeo / GeoLive | location / live_location | Координаты, для live ещё период | sendMedia | sendLocation | Вымышленные координаты |
| MessageMediaVenue / Contact | venue / contact | Поля места и карточки контакта | sendMedia | sendVenue / sendContact | Синтетическое место и контакт |
| MessageMediaPoll | poll / quiz | Вопрос, ответы и видимые результаты | sendMedia + InputMediaPoll, ограничение частного бота проверяется по RPC | sendPoll | Опрос и викторина, результат по обоим направлениям |
| MessageMediaDice | dice | Эмодзи и выпавшее значение | sendMedia + InputMediaDice | sendDice | Значение именно из ответа Telegram |
| ReplyInlineMarkup / ReplyKeyboardMarkup | buttons | Подпись, расположение, тип, для URL — ссылка | getBotCallbackAnswer для callback, sendMessage для текстовой кнопки | reply_markup при отправке | «Каталог», два пункта, URL, текстовая кнопка |
| MessageFwdHeader / edit_date | forward / edit | Источник по доступным данным, защита и время правки | Чтение в этом спринте | Чтение в этом спринте | Синтетическая запись |
| MessageService / незнакомый конструктор | service / unsupported_type | Безопасное имя типа, доступные метаданные | Отдельный API для специальных действий | Отдельный API для специальных действий | Явный статус |
| Live photo, poll media, и новые конструкторы | Явный тип, если доступен библиотеке | По возможностям закреплённого слоя | Уточнить поддержку текущего слоя | Проверить современный Bot API | Отдельные строки покрытия при подтверждении |

Предел открытия оригинала в карточке Work — 100 МиБ. Защищённые записи доступны только в пределах разрешённых метаданных. Спецификации [MTProto](https://core.telegram.org/method/messages.sendMedia), [Bot API](https://core.telegram.org/bots/api), [файлы Work](https://developers.openai.com/plugins/reference#working-with-files).

## Установка и диагностика

Рабочий RU-исполнитель использует настроенный `GATE_PERSONAL_PRODUCT_RX_BOT_ID`. Точное значение подтверждает `getMe` в существующем Rich и повторная проверка MTProto типа `User` с признаком bot. Пустое значение блокирует маршрут. Существующая RU-сессия и OAuth-клиент используются через Gate M.

Входные файлы передаются полем `files` через Apps SDK. Без настройки Gate принимает подписанные ссылки HTTPS на `files.oaiusercontent.com`. В `GATE_PERSONAL_PRODUCT_RX_FILE_HOST` можно указать один точный хост или перечислить несколько точных хостов через запятую. Подготовка с другим поддерживаемым хостом возвращает его имя для диагностики и отклоняет загрузку. Подписанная ссылка, параметры и путь файла остаются закрыты. Повторное получение исходника для подтверждения должно дать тот же хеш. Предел суммы входных файлов — 18 МиБ.

Для самостоятельного поручения RX нужны `GATE_PERSONAL_PRODUCT_RX_OPERATOR_URL` и `GATE_PERSONAL_PRODUCT_RX_OPERATOR_TOKEN` на текущем RU-исполнителе. URL указывает на HTTPS-домен существующего Rich tracker-bot. Одноразово настроенный случайный секрет хранится в защищённых переменных двух сервисов. В запросе Rich сверяет оба числовых идентификатора с собственной конфигурацией. ID Bot API и ID из RU-истории фиксируются отдельно.

Порядок установки — подготовить конфигурацию Rich, выпустить существующий tracker-bot, сверить его идентичность, настроить и выпустить RU-исполнитель, затем выпустить основной Gate по #751. После установки обновить каталог существующего Gate M. Отключение приёмки — команда `/rx_acceptance_stop` плюс снятие флага Rich. В случае сбоя блокируются новые исходящие. Рабочая база для отката — Gate/RU `4ddc2956e90f`, Rich `0c2c40fb4d8e`.
